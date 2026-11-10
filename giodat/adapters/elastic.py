"""Elasticsearch SearchIndex over the REST API (requests)."""
from __future__ import annotations

import json
from typing import Any, Optional, Sequence

from ..domain import PermanentError
from ..ports import FacetBucket, Hit


def security_filter(filters: dict) -> list[dict]:
    """Tenant isolation + owner/ACL visibility. Always applied server-side."""
    p = filters["principal"]
    return [
        {"term": {"tenant_id": filters["tenant_id"]}},
        {"bool": {"should": [{"term": {"owner_id": p}}, {"term": {"acl": p}}],
                  "minimum_should_match": 1}},
    ]


def query_filters(filters: dict) -> list[dict]:
    """Security filter + optional user filters (type, owner, scope, dates)."""
    out = security_filter(filters)
    if filters.get("mime"):
        out.append({"terms": {"mime": list(filters["mime"])}})
    if filters.get("owner_id"):
        out.append({"term": {"owner_id": filters["owner_id"]}})
    if filters.get("not_owner_id"):
        out.append({"bool": {"must_not": [{"term": {"owner_id": filters["not_owner_id"]}}]}})
    rng = {k: v for k, v in (("gte", filters.get("created_from")), ("lt", filters.get("created_to"))) if v}
    if rng:
        out.append({"range": {"created_at": rng}})
    return out


class ElasticIndex:
    def __init__(self, url: str, alias: str, session: Any = None, refresh: str = "false",
                 timeout: float = 30, search_timeout: float = 5, route_by_tenant: bool = False,
                 auth: Optional[tuple[str, str]] = None, ca_cert: Optional[str] = None):
        if session is None:
            import requests
            session = requests.Session()
        if auth:
            session.auth = auth   # basic auth on every request: this service's own user
        if ca_cert:
            session.verify = ca_cert   # TLS checked against this CA (never switched off)
        self.url = url.rstrip("/")
        self.alias = alias
        self.http = session
        self.refresh = refresh
        self.timeout = timeout                # bulk / delete (workers)
        self.search_timeout = search_timeout  # user-facing queries (API threads)
        # Writes carry routing=tenant_id, searches only ask that tenant's shards.
        # set_acl/delete_file go by file_id and still fan out to every shard.
        self.route_by_tenant = route_by_tenant

    def ping(self, timeout: float) -> None:
        """Readiness: the search alias answers and isn't red (shards missing)."""
        resp = self.http.get(f"{self.url}/_cluster/health/{self.alias}",
                             params={"timeout": f"{max(1, int(timeout * 1000))}ms"}, timeout=timeout)
        resp.raise_for_status()
        if resp.json().get("status") == "red":
            raise RuntimeError("index is red")

    def embedding_model(self) -> str:
        resp = self.http.get(f"{self.url}/{self.alias}/_mapping", timeout=self.search_timeout)
        resp.raise_for_status()
        models = {(m.get("mappings", {}).get("_meta") or {}).get("embedding_model", "hashing")
                  for m in resp.json().values()}
        return models.pop() if len(models) == 1 else f"mixed: {', '.join(sorted(models))}"

    # ------------------------------------------------------------ index lifecycle (reindex)
    def create_index(self, name: str, body: dict) -> bool:
        resp = self.http.put(f"{self.url}/{name}", data=json.dumps(body),
                             headers={"Content-Type": "application/json"}, timeout=self.timeout)
        if resp.status_code == 400 and "resource_already_exists_exception" in resp.text:
            return False
        resp.raise_for_status()
        return True

    def alias_indices(self) -> list[str]:
        resp = self.http.get(f"{self.url}/_alias/{self.alias}", timeout=self.timeout)
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        return sorted(resp.json())

    def move_alias(self, to_index: str) -> list[str]:
        old = [i for i in self.alias_indices() if i != to_index]
        actions = [{"remove": {"index": i, "alias": self.alias}} for i in old]
        self._post("_aliases", {"actions": [*actions, {"add": {"index": to_index, "alias": self.alias}}]})
        return old

    def count(self, index: str) -> int:
        self.http.post(f"{self.url}/{index}/_refresh", timeout=self.timeout).raise_for_status()
        resp = self.http.get(f"{self.url}/{index}/_count", timeout=self.timeout)
        resp.raise_for_status()
        return int(resp.json()["count"])

    def _post(self, path: str, body: dict | str, params: Optional[dict] = None, ndjson: bool = False,
              timeout: Optional[float] = None) -> dict:
        headers = {"Content-Type": "application/x-ndjson" if ndjson else "application/json"}
        data = body if ndjson else json.dumps(body)
        resp = self.http.post(f"{self.url}/{path}", data=data, headers=headers,
                              params=params or {}, timeout=timeout or self.timeout)
        resp.raise_for_status()
        return resp.json()

    BULK_BATCH = 500  # keeps each _bulk request to a few MB even with 384-float vectors

    def bulk_index(self, docs: Sequence[dict]) -> None:
        for i in range(0, len(docs), self.BULK_BATCH):
            self._bulk(docs[i:i + self.BULK_BATCH])

    def _bulk(self, docs: Sequence[dict]) -> None:
        if not docs:
            return
        lines = []
        for d in docs:
            d = dict(d)
            action = {"_index": self.alias, "_id": d.pop("_id")}
            if self.route_by_tenant:
                action["routing"] = d["tenant_id"]
            lines.append(json.dumps({"index": action}))
            lines.append(json.dumps(d))
        result = self._post("_bulk", "\n".join(lines) + "\n", {"refresh": self.refresh}, ndjson=True)
        if result.get("errors"):
            failures = [i["index"] for i in result["items"] if "error" in i.get("index", {})]
            first = failures[0]
            # 4xx item errors (mapping/parse) will never succeed on retry
            if 400 <= first.get("status", 500) < 500 and first.get("status") != 429:
                raise PermanentError(f"bulk index rejected: {first['error']}")
            raise RuntimeError(f"bulk index failed for {len(failures)} docs: {first['error']}")

    def _by_query(self, op: str, body: dict) -> None:
        """_update_by_query / _delete_by_query that can't silently miss chunks.

        They only see *refreshed* documents: chunks bulk-indexed a moment ago (refresh=false)
        are skipped without an error, so a share made right after indexing never reached them.
        Refresh first. A version conflict (a chunk rewritten meanwhile) is skipped too: raise,
        so the stage retries; the handler re-reads the current state, so a retry is safe."""
        resp = self.http.post(f"{self.url}/{self.alias}/_refresh", timeout=self.timeout)  # no body allowed
        resp.raise_for_status()
        result = self._post(f"{self.alias}/_{op}_by_query", body, {"conflicts": "proceed", "refresh": "true"})
        if result.get("version_conflicts"):
            raise RuntimeError(f"{op}_by_query skipped {result['version_conflicts']} chunk(s) on version conflicts")

    def set_acl(self, file_id: str, acl: Sequence[str]) -> None:
        """Rewrite the ACL on every chunk of a file (shares changed)."""
        self._by_query("update", {
            "query": {"bool": {"filter": [{"term": {"file_id": file_id}}]}},
            "script": {"source": "ctx._source.acl = params.acl", "lang": "painless",
                       "params": {"acl": list(acl)}},
        })

    def delete_file(self, file_id: str, below_version: Optional[int] = None, version: Optional[int] = None) -> None:
        filt = [{"term": {"file_id": file_id}}]
        if below_version is not None:
            filt.append({"range": {"version": {"lt": below_version}}})
        if version is not None:
            filt.append({"term": {"version": version}})
        self._by_query("delete", {"query": {"bool": {"filter": filt}}})

    def _hits(self, result: dict) -> list[Hit]:
        out = []
        for h in result["hits"]["hits"]:
            src = dict(h.get("_source", {}))
            frags = h.get("highlight", {}).get("text")
            if frags:
                src["highlight"] = frags[0]
            out.append(Hit(id=h["_id"], score=float(h.get("_score") or 0.0), source=src))
        return out

    def lexical(self, query: str, filters: dict, size: int) -> list[Hit]:
        body = {
            "size": size,
            "_source": {"excludes": ["embedding"]},
            "query": {"bool": {
                "must": [{"multi_match": {"query": query, "fields": ["text", "filename^2"]}}],
                "filter": query_filters(filters),
            }},
            # best chunk per file server-side, so one long file can't fill the page
            "collapse": {"field": "file_id"},
            "highlight": {"fields": {"text": {"fragment_size": 200, "number_of_fragments": 1}},
                          "pre_tags": ["<em>"], "post_tags": ["</em>"],
                          # a chunk can be one huge "word" (a 2 MB file without whitespace); past the
                          # index limit ES fails the whole search (400) unless told to stop analysing here
                          "max_analyzed_offset": 1_000_000},
        }
        return self._hits(self._search(body, filters))

    def _search(self, body: dict, filters: dict) -> dict:
        # ask ES to stop work server-side too, slightly before the client gives up
        body = {**body, "timeout": f"{max(1, int(self.search_timeout * 1000) - 500)}ms"}
        params = {"routing": filters["tenant_id"]} if self.route_by_tenant else None
        return self._post(f"{self.alias}/_search", body, params, timeout=self.search_timeout)

    def facets(self, query: str, filters: dict, size: int = 10,
               files_per_bucket: int = 200) -> dict[str, list[FacetBucket]]:
        def agg(field: str) -> dict:
            # count distinct *files* per bucket, not chunks, and return their ids
            # (up to files_per_bucket) so the caller can drop files the user can
            # no longer see (the index lags behind Postgres)
            return {"terms": {"field": field, "size": size},
                    "aggs": {"files": {"cardinality": {"field": "file_id"}},
                             "ids": {"terms": {"field": "file_id", "size": files_per_bucket}}}}
        body = {
            "size": 0,
            "query": {"bool": {
                "must": [{"multi_match": {"query": query, "fields": ["text", "filename^2"]}}],
                "filter": query_filters(filters),
            }},
            "aggs": {"mime": agg("mime"), "owner_id": agg("owner_id")},
        }
        result = self._search(body, filters)
        return {name: [FacetBucket(b["key"], int(b["files"]["value"]),
                                   tuple(i["key"] for i in b.get("ids", {}).get("buckets", [])))
                       for b in result["aggregations"][name]["buckets"]]
                for name in ("mime", "owner_id")}

    def knn(self, vector: Sequence[float], filters: dict, k: int) -> list[Hit]:
        body = {
            "size": k,
            "_source": {"excludes": ["embedding"]},
            "knn": {
                "field": "embedding", "query_vector": list(vector), "k": k,
                "num_candidates": max(100, k * 10),
                "filter": {"bool": {"filter": query_filters(filters)}},  # pre-filter in HNSW
            },
        }
        return self._hits(self._search(body, filters))
