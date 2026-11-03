"""Search: facet counts match what the user can see (the index lags behind
Postgres), and the slow steps of one search run in parallel."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from helpers import drain, upload
from test_audit_facets_ask import ALICE, BOB, corpus

from searchsvc.adapters.memory import MemorySearchIndex
from searchsvc.domain import User
from searchsvc.obs import current_trace_id, trace
from searchsvc.search import SearchFilters, SearchService


def facet_counts(res):
    return ({f["value"]: f["count"] for f in res["facets"]["type"]},
            {f["value"]: f["count"] for f in res["facets"]["owner"]})


# ------------------------------------------------------------------ facets vs the access check
def test_revoked_share_disappears_from_facets_before_the_index_catches_up(c):
    ids = corpus(c)
    c.sharing.unshare(BOB, ids["b_docx"], "alice")  # ACL update queued, index not updated yet
    res = c.search.search(ALICE, "kraken", facets=True)
    assert "plan.docx" not in [r["filename"] for r in res["results"]]
    types, owners = facet_counts(res)
    assert types == {"pdf": 1, "text": 1}  # docx would have been counted from the stale index
    assert owners == {"alice": 2}  # and bob with it

    drain(c)  # once the index catches up, nothing changes
    assert facet_counts(c.search.search(ALICE, "kraken", facets=True)) == (types, owners)


def test_deleted_file_disappears_from_facets_immediately(c):
    ids = corpus(c)
    c.uploads.delete(ALICE, ids["a_txt"])  # chunks still in the index until the deleter runs
    types, owners = facet_counts(c.search.search(ALICE, "kraken", facets=True))
    assert types == {"pdf": 1, "docx": 1} and owners == {"alice": 1, "bob": 1}


def test_big_buckets_are_scaled_from_a_sample_and_marked_approximate(c):
    alice = User("alice", "acme")
    ids = [upload(c, alice, f"n{i}.txt", f"walrus note number {i}".encode())["file_id"] for i in range(6)]
    drain(c)
    for fid in sorted(ids)[:2]:  # the memory index samples ids in sorted order
        c.uploads.delete(alice, fid)  # 4 of 6 still visible
    svc = SearchService(c.index, c.embedder, directory=c.repo, facet_files_per_bucket=3)
    [text] = svc.search(alice, "walrus", facets=True)["facets"]["type"]
    # the index returned 3 of 6 ids (2 deleted, 1 visible): 6 * 1/3 = 2
    assert text == {"value": "text", "count": 2, "approximate": True}

    exact = SearchService(c.index, c.embedder, directory=c.repo, facet_files_per_bucket=10)
    [text] = exact.search(alice, "walrus", facets=True)["facets"]["type"]
    assert text == {"value": "text", "count": 4}  # every id seen: exact, no flag


def test_facets_still_ignore_their_own_selection(c):
    corpus(c)
    res = c.search.search(ALICE, "kraken", filters=SearchFilters.parse(types="pdf"), facets=True)
    types, _ = facet_counts(res)
    assert types == {"pdf": 1, "text": 1, "docx": 1}


# ------------------------------------------------------------------ parallel fan-out
class SlowIndex(MemorySearchIndex):
    """Every query takes `delay` seconds; records the threads and trace ids it ran with."""

    def __init__(self, inner, delay):
        super().__init__()
        self.docs = inner.docs
        self.delay = delay
        self.seen = []

    def _slow(self):
        self.seen.append((threading.current_thread().name, current_trace_id()))
        time.sleep(self.delay)

    def lexical(self, *a, **kw):
        self._slow()
        return super().lexical(*a, **kw)

    def knn(self, *a, **kw):
        self._slow()
        return super().knn(*a, **kw)

    def facets(self, *a, **kw):
        self._slow()
        return super().facets(*a, **kw)


class SlowEmbedder:
    def __init__(self, inner, delay):
        self.inner, self.delay, self.dims, self.model = inner, delay, inner.dims, inner.model

    def embed(self, texts, kind="document"):
        time.sleep(self.delay)
        return self.inner.embed(texts, kind)


def test_search_runs_its_slow_steps_in_parallel(c):
    corpus(c)
    d = 0.2  # critical path is embed + knn = 2d; sequential is 5d
    index, embedder = SlowIndex(c.index, d), SlowEmbedder(c.embedder, d)
    sequential = SearchService(index, embedder, directory=c.repo)
    parallel = SearchService(index, embedder, directory=c.repo, pool=ThreadPoolExecutor(8))

    t0 = time.monotonic()
    expected = sequential.search(ALICE, "kraken", facets=True)
    slow = time.monotonic() - t0  # lexical + embed + knn + 2 facet queries, one after another
    t0 = time.monotonic()
    with trace("req-fanout-0001"):
        got = parallel.search(ALICE, "kraken", facets=True)
    fast = time.monotonic() - t0

    assert got == expected  # same answer
    assert slow >= 5 * d
    assert fast < 3 * d, f"parallel took {fast:.2f}s, sequential {slow:.2f}s"  # critical path: embed + knn
    pool_calls = index.seen[-4:]
    assert all(name.startswith("ThreadPoolExecutor") for name, _ in pool_calls)
    assert {tid for _, tid in pool_calls} == {"req-fanout-0001"}  # logs from pool threads keep the trace


def test_a_failing_branch_fails_the_search(c):
    corpus(c)

    class Broken(MemorySearchIndex):
        def knn(self, *a, **kw):
            raise TimeoutError("es knn timed out")
    svc = SearchService(Broken(), c.embedder, directory=c.repo, pool=ThreadPoolExecutor(2))
    try:
        svc.search(ALICE, "kraken")
    except TimeoutError as exc:
        assert "knn" in str(exc)
    else:
        raise AssertionError("expected the knn timeout to surface")
