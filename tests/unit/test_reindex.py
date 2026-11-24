"""Rebuilding the search index from Postgres + artifacts (`reindex`)."""
import json
from pathlib import Path

import pytest
from helpers import drain, init_body, upload

from giodat.adapters.elastic import ElasticIndex
from giodat.adapters.memory import MemorySearchIndex
from giodat.domain import User
from giodat.reindex import Reindexer, ReindexError, index_body, rebuild

ALICE = User("alice", "acme", email="alice@acme.com")
BOB = User("bob", "beta", email="bob@beta.com")
TEMPLATE = json.loads((Path(__file__).resolve().parents[2] / "es/chunks-index.json").read_text())


def files(c):
    """Two tenants; a file with two versions, a deleted one, one still processing."""
    for u in (ALICE, BOB):
        c.identity.resolve(u)
    a = upload(c, ALICE, "a.txt", b"alpha walrus notes")["file_id"]
    b = upload(c, BOB, "b.txt", b"beta narwhal notes")["file_id"]
    gone = upload(c, ALICE, "gone.txt", b"deleted kraken notes")["file_id"]
    drain(c)
    resp = c.uploads.new_version(ALICE, a, init_body("a.txt", b"alpha walrus second draft"), None, None)
    c.store.upload_post(resp["upload"], b"alpha walrus second draft")
    c.uploads.complete(ALICE, a)
    drain(c)
    c.uploads.delete(ALICE, gone)
    drain(c)
    upload(c, ALICE, "pending.txt", b"not processed yet")  # no indexed version: nothing to rebuild
    return a, b, gone


def reindexer(c, target, page=200):
    return Reindexer(c.settings, c.repo, c.store, c.embedder, target, page=page)


def test_list_indexed_is_every_live_files_current_version_in_order(c):
    a, b, gone = files(c)
    recs = c.repo.list_indexed()
    assert sorted((r.file_id, r.version) for r in recs) == sorted([(a, 2), (b, 1)])
    assert [r.file_id for r in recs] == sorted(r.file_id for r in recs)
    first = c.repo.list_indexed(limit=1)
    assert len(first) == 1 and c.repo.list_indexed(after=first[0].file_id) == recs[1:]


def test_rebuild_reproduces_what_the_pipeline_indexed(c):
    files(c)
    target = MemorySearchIndex()
    result = reindexer(c, target, page=1).run()  # page=1: pagination covers every file
    assert result.files == 2 and not result.missing_artifacts
    assert target.docs == c.index.docs  # same ids, text, ACL, vectors: deleted + old versions absent
    assert result.chunks == len(target.docs)


def test_rebuild_reports_files_whose_artifact_is_gone(c):
    a, b, _ = files(c)
    for bucket in (c.settings.artifacts_bucket, c.settings.clean_bucket):   # gone from both (ADR 70's move)
        c.store.delete(bucket, c.repo.get(b).artifact_key)
    result = reindexer(c, MemorySearchIndex()).run()
    assert result.missing_artifacts == [b] and result.files == 1


class FakeAdmin:
    def __init__(self, live=("chunks-v1",), extra=0):
        self.live, self.extra, self.created = list(live), extra, []
        self.target = MemorySearchIndex()

    def create_index(self, name, body):
        self.created.append((name, body))
        return True

    def alias_indices(self):
        return list(self.live)

    def move_alias(self, to_index):
        old, self.live = self.live, [to_index]
        return old

    def count(self, index):
        return len(self.target.docs) + self.extra


def test_rebuild_checks_the_count_then_moves_the_alias(c):
    files(c)
    admin = FakeAdmin()
    report = rebuild(admin, reindexer(c, admin.target), "chunks-v2", {"b": 1}, swap=True)
    assert admin.created == [("chunks-v2", {"b": 1})] and admin.live == ["chunks-v2"]
    assert report["left"] == ["chunks-v1"] and report["count"] == report["chunks"] == len(c.index.docs)


@pytest.mark.parametrize("extra,match", [(-1, "expected"), (1, "leftovers")])
def test_rebuild_never_switches_to_an_index_with_the_wrong_count(c, extra, match):
    files(c)
    admin = FakeAdmin(extra=extra)
    with pytest.raises(ReindexError, match=match):
        rebuild(admin, reindexer(c, admin.target), "chunks-v2", {}, swap=True)
    assert admin.live == ["chunks-v1"]


def test_rebuild_refuses_the_live_index(c):
    with pytest.raises(ReindexError, match="live"):
        rebuild(FakeAdmin(), reindexer(c, MemorySearchIndex()), "chunks-v1", {}, swap=False)


def test_index_body_follows_the_embedder_shards_and_routing():
    body = index_body(TEMPLATE, "some/model", dims=768, shards=6, routed=True)
    assert body["mappings"]["properties"]["embedding"]["dims"] == 768
    assert body["mappings"]["_meta"] == {"embedding_model": "some/model", "embedding_dims": 768}
    assert body["settings"]["number_of_shards"] == 6 and body["mappings"]["_routing"] == {"required": True}
    plain = index_body(TEMPLATE, "hashing", dims=384)
    assert "_routing" not in plain["mappings"] and plain["settings"] == TEMPLATE["settings"]
    assert TEMPLATE["mappings"]["properties"]["embedding"]["dims"] == 384  # the template isn't modified


# ------------------------------------------------------------------ Elasticsearch side
class Resp:
    def __init__(self, status=200, body=None, text=""):
        self.status_code, self.body, self.text = status, body or {}, text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)

    def json(self):
        return self.body


class Session:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def _call(self, method, url, **kw):
        self.calls.append((method, url, json.loads(kw["data"]) if kw.get("data") else None))
        return self.replies.get((method, url.split("http://es/")[1]), Resp())

    def put(self, url, **kw):
        return self._call("PUT", url, **kw)

    def get(self, url, **kw):
        return self._call("GET", url, **kw)

    def post(self, url, **kw):
        return self._call("POST", url, **kw)


def test_es_index_lifecycle():
    s = Session({
        ("PUT", "chunks-v2"): Resp(400, text='{"error":{"type":"resource_already_exists_exception"}}'),
        ("GET", "_alias/chunks"): Resp(body={"chunks-v1": {}, "chunks-v0": {}}),
        ("GET", "chunks-v2/_count"): Resp(body={"count": 42}),
    })
    es = ElasticIndex("http://es", "chunks", session=s)
    assert es.create_index("chunks-v2", {"settings": {}}) is False  # continue into it
    assert es.alias_indices() == ["chunks-v0", "chunks-v1"]
    assert es.move_alias("chunks-v2") == ["chunks-v0", "chunks-v1"]
    assert s.calls[-1] == ("POST", "http://es/_aliases", {"actions": [
        {"remove": {"index": "chunks-v0", "alias": "chunks"}}, {"remove": {"index": "chunks-v1", "alias": "chunks"}},
        {"add": {"index": "chunks-v2", "alias": "chunks"}}]})  # one request: atomic
    assert es.count("chunks-v2") == 42 and ("POST", "http://es/chunks-v2/_refresh", None) in s.calls
    assert ElasticIndex("http://es", "none", session=Session({("GET", "_alias/none"): Resp(404)})).alias_indices() == []
