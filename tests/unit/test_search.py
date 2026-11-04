import inspect
from typing import cast

import pytest

from searchsvc.adapters.embedder import HashingEmbedder
from searchsvc.adapters.memory import MemorySearchIndex
from searchsvc.domain import User, ValidationError
from searchsvc.ports import DirectoryRepo, Hit
from searchsvc.search import SearchService, rrf, snippet

ALICE = User("alice", "acme")


def doc(file_id, chunk, text, owner="alice", tenant="acme", acl=(), filename=None):
    emb = HashingEmbedder(64).embed([text])[0]
    return {"_id": f"{file_id}:1:{chunk}", "file_id": file_id, "version": 1, "chunk_no": chunk,
            "owner_id": owner, "tenant_id": tenant, "acl": list(acl), "filename": filename or f"{file_id}.txt",
            "page": 1, "text": text, "embedding": emb}


@pytest.fixture
def svc():
    idx = MemorySearchIndex()
    idx.bulk_index([
        doc("f1", 0, "kafka partitions keep per key ordering"),
        doc("f1", 1, "kafka consumer groups commit offsets"),
        doc("f2", 0, "elasticsearch shards and replicas"),
        doc("f3", 0, "kafka secrets for bob only", owner="bob"),
        doc("f4", 0, "kafka shared with alice", owner="bob", acl=["alice"]),
        doc("f5", 0, "kafka in another tenant", tenant="evilcorp"),
    ])
    return SearchService(idx, HashingEmbedder(64), directory=cast(DirectoryRepo, SeesEverything()))


class SeesEverything:
    """A directory that confirms every hit: these tests check the index's own security filter."""

    def visible_file_ids(self, tenant_id, user_id, file_ids):
        return {f: 1 for f in file_ids}

    def get_accounts(self, user_ids):
        return {}


def test_rrf_rewards_agreement():
    a = [Hit("x", 9, {}), Hit("y", 5, {})]
    b = [Hit("y", 0.9, {}), Hit("z", 0.8, {})]
    fused = [i for i, _, _ in rrf([a, b])]
    assert fused[0] == "y"  # in both lists
    assert set(fused) == {"x", "y", "z"}


def test_rrf_prefers_highlighted_source():
    fused = rrf([[Hit("x", 1, {"text": "t"})], [Hit("x", 1, {"text": "t", "highlight": "<em>t</em>"})]])
    assert fused[0][2]["highlight"] == "<em>t</em>"


def test_snippet():
    assert snippet({"highlight": "<em>a</em>"}) == "<em>a</em>"
    long = snippet({"text": "word " * 100}, max_chars=20)
    assert long.endswith("…") and len(long) <= 21


def test_security_filter_tenant_owner_acl(svc):
    lexical = {r["file_id"] for r in svc.search(ALICE, "kafka", k=10, mode="lexical")["results"]}
    assert lexical == {"f1", "f4"}  # own + shared; not bob's private, not other tenant
    # kNN always returns the nearest *visible* docs, so hybrid may add f2 (alice's),
    # but must never surface bob's private file or another tenant's
    for mode in ("hybrid", "vector"):
        ids = {r["file_id"] for r in svc.search(ALICE, "kafka", k=10, mode=mode)["results"]}
        assert ids <= {"f1", "f2", "f4"} and {"f1", "f4"} <= ids


def test_collapses_chunks_per_file(svc):
    results = svc.search(ALICE, "kafka", k=10, mode="lexical")["results"]
    assert [r["file_id"] for r in results].count("f1") == 1


@pytest.mark.parametrize("mode", ["hybrid", "lexical", "vector"])
def test_modes_find_relevant(svc, mode):
    results = svc.search(ALICE, "elasticsearch shards", k=3, mode=mode)["results"]
    assert results[0]["file_id"] == "f2"


def test_k_is_clamped(svc):
    assert len(svc.search(ALICE, "kafka", k=1)["results"]) == 1
    assert svc.search(ALICE, "kafka", k=1000)  # no error, clamped to MAX_K


@pytest.mark.parametrize("q,mode", [("", "hybrid"), ("   ", "hybrid"), ("x" * 600, "hybrid"), ("ok", "fuzzy")])
def test_invalid_queries(svc, q, mode):
    with pytest.raises(ValidationError):
        svc.search(ALICE, q, mode=mode)


def test_cursor_pages_through_every_file_once(svc):
    seen, cursor = [], None
    for _ in range(5):
        body = svc.search(ALICE, "kafka", k=1, mode="lexical", cursor=cursor)
        seen += [r["file_id"] for r in body["results"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert sorted(seen) == ["f1", "f4"] and len(seen) == len(set(seen))  # visible files only, no repeats
    assert cursor is None


def test_cursor_only_fits_its_own_search(svc):
    cursor = svc.search(ALICE, "kafka", k=1, mode="lexical")["next_cursor"]
    assert cursor
    from searchsvc.search import SearchFilters
    for kwargs in ({"query": "other"}, {"k": 2}, {"mode": "hybrid"}, {"filters": SearchFilters.parse(scope="mine")}):
        args = {"query": "kafka", "k": 1, "mode": "lexical", **kwargs}
        with pytest.raises(ValidationError):
            svc.search(ALICE, args.pop("query"), cursor=cursor, **args)
    for bad in ("garbage!", "e30", "W10", cursor[:-3]):  # junk, {}, [], truncated
        with pytest.raises(ValidationError):
            svc.search(ALICE, "kafka", k=1, mode="lexical", cursor=bad)


# ------------------------------------------------------------------ embedder: fallback + model check
class BrokenEmbedder(HashingEmbedder):
    def embed(self, texts, kind="document"):
        raise ConnectionError("embedding service down")


def test_a_failing_embedder_falls_back_to_keyword_search(svc):
    from searchsvc import metrics

    svc.embedder = BrokenEmbedder(64)
    before = metrics.SEARCH_VECTOR_SKIPPED.value(reason="embedder_error")
    ids = [r["file_id"] for r in svc.search(ALICE, "kafka")["results"]]
    assert set(ids) == {"f1", "f4"}  # the keyword half still answers, security filter intact
    assert metrics.SEARCH_VECTOR_SKIPPED.value(reason="embedder_error") == before + 1
    assert svc.search(ALICE, "kafka", mode="vector")["results"] == []


def test_the_query_is_embedded_as_a_query(svc):
    seen = []

    class Recording(HashingEmbedder):
        def embed(self, texts, kind="document"):
            seen.append(kind)
            return super().embed(texts, kind)

    svc.embedder = Recording(64)
    svc.search(ALICE, "kafka")
    assert seen == ["query"]  # asymmetric models (e5) prefix queries and passages differently


def test_vector_search_is_off_while_the_index_holds_another_models_vectors(svc):
    from searchsvc.embedding_check import EmbeddingCheck

    now = [0.0]
    svc.check = EmbeddingCheck(svc.index, svc.embedder, ttl_s=60, clock=lambda: now[0])
    assert svc.check.mismatch() is None  # both "hashing"
    svc.index.model = "intfloat/multilingual-e5-small"
    assert svc.check.mismatch() is None  # cached for ttl_s
    now[0] = 61
    assert "reindex" in (svc.check.mismatch() or "")
    assert svc.search(ALICE, "kafka", mode="vector")["results"] == []
    assert {r["file_id"] for r in svc.search(ALICE, "kafka")["results"]} == {"f1", "f4"}  # keyword-only

    def down():
        raise ConnectionError("es down")
    svc.index.embedding_model = down
    now[0] = 200
    assert svc.check.mismatch() is not None  # an outage keeps the last answer
    del svc.index.embedding_model
    svc.index.model = "hashing"  # swapped to a matching index
    now[0] = 400
    assert svc.check.mismatch() is None and svc.search(ALICE, "kafka", mode="vector")["results"]


def test_search_cannot_be_built_without_the_access_directory():
    # without it, retrieve() would skip the Postgres re-check (invariant 3): fail at construction instead
    directory = inspect.signature(SearchService).parameters["directory"]
    assert directory.default is inspect.Parameter.empty
