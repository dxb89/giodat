"""Ask your documents: retrieval-augmented answers with citations.

Retrieval reuses search (hybrid + Postgres access check + current version
only), so an answer can only ever draw on chunks the asker is allowed to see.
Document text is untrusted input: it's fenced in <source> blocks, the model
is told to treat it as data, and citations it returns are validated against
the sources actually sent.
"""
from __future__ import annotations

import re
import threading
import time
from typing import TYPE_CHECKING, Optional, Sequence

from . import metrics
from .config import Settings
from .domain import User, ValidationError
from .ports import LLM, LLMUnavailable
from .prompting import NO_ANSWER
from .search import SearchFilters, SearchService, snippet

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService

ASK_REQUESTS = metrics.Counter("searchsvc_ask_requests_total", "Ask requests by outcome", ["outcome"])
LLM_LATENCY = metrics.Histogram("searchsvc_llm_duration_seconds", "LLM call latency", ["backend"])
LLM_TOKENS = metrics.Counter("searchsvc_llm_tokens_total", "LLM tokens used", ["backend", "kind"])

MAX_QUESTION_CHARS = 1000
_CITE = re.compile(r"\[(\d{1,3})\]")



class AskService:
    def __init__(self, settings: Settings, search: SearchService, llm: LLM, audit: Optional[AuditService] = None):
        self.s = settings
        self.search = search
        self.llm = llm
        self.audit = audit
        # per process: a busy instance refuses fast instead of queueing (the client retries)
        self._llm_slots = threading.BoundedSemaphore(settings.llm_slots)

    def _select(self, fused: Sequence[tuple[str, float, dict]]) -> list[dict]:
        """Best chunks first, at most 3 per file, within the context budget."""
        sources, per_file, chars = [], {}, 0
        for _id, _score, src in fused:
            fid = src["file_id"]
            text = src.get("text", "")
            if per_file.get(fid, 0) >= 3 or chars + len(text) > self.s.ask_max_context_chars:
                continue
            per_file[fid] = per_file.get(fid, 0) + 1
            chars += len(text)
            sources.append({"n": len(sources) + 1, "file_id": fid, "filename": src.get("filename", ""),
                            "page": src.get("page"), "version": src.get("version"),
                            "chunk_no": src.get("chunk_no"), "text": text,
                            "highlight": src.get("highlight")})
            if len(sources) >= self.s.ask_max_chunks:
                break
        return sources

    def ask(self, user: User, question: str, filters: Optional[SearchFilters] = None) -> dict:
        question = (question or "").strip()
        if not question:
            raise ValidationError("question must not be empty")
        if len(question) > MAX_QUESTION_CHARS:
            raise ValidationError(f"question must be at most {MAX_QUESTION_CHARS} characters")

        fused = self.search.retrieve(user, question[:512], depth=40, mode="hybrid", filters=filters)
        sources = self._select(fused)
        if not sources:
            ASK_REQUESTS.inc(outcome="no_sources")
            self._audit(user, question, 0, False)
            return {"question": question, "answer": NO_ANSWER, "citations": [], "grounded": False,
                    "model": None}

        if not self._llm_slots.acquire(blocking=False):
            ASK_REQUESTS.inc(outcome="busy")
            raise LLMUnavailable("the answer service is busy, try again")
        start = time.monotonic()
        try:
            result = self.llm.answer(question, sources)
        except LLMUnavailable:
            ASK_REQUESTS.inc(outcome="llm_error")
            raise
        finally:
            self._llm_slots.release()
        LLM_LATENCY.observe(time.monotonic() - start, backend=self.llm.name)
        LLM_TOKENS.inc(result.input_tokens, backend=self.llm.name, kind="input")
        LLM_TOKENS.inc(result.output_tokens, backend=self.llm.name, kind="output")

        answer, cited = self._validate_citations(result.text, len(sources))
        by_n = {s["n"]: s for s in sources}
        citations = [{"n": n, "file_id": by_n[n]["file_id"], "filename": by_n[n]["filename"],
                      "page": by_n[n]["page"], "version": by_n[n]["version"],
                      "snippet": snippet({"text": by_n[n]["text"], "highlight": by_n[n]["highlight"]})}
                     for n in cited]
        grounded = bool(citations)
        ASK_REQUESTS.inc(outcome="answered" if grounded else "ungrounded")
        self._audit(user, question, len(sources), grounded, result.input_tokens + result.output_tokens)
        # `answer` is plain text: clients must render it as text, never HTML
        return {"question": question, "answer": answer, "citations": citations,
                "grounded": grounded, "model": result.model}

    @staticmethod
    def _validate_citations(text: str, n_sources: int) -> tuple[str, list[int]]:
        """Drop citation markers that don't point at a source we sent."""
        cited: list[int] = []

        def keep(m: re.Match) -> str:
            n = int(m.group(1))
            if 1 <= n <= n_sources:
                if n not in cited:
                    cited.append(n)
                return m.group(0)
            return ""
        cleaned = _CITE.sub(keep, text)
        return re.sub(r"[ \t]{2,}", " ", cleaned).strip(), cited

    def _audit(self, user: User, question: str, sources: int, grounded: bool, tokens: int = 0) -> None:
        if self.audit is not None:
            # tokens feed per-tenant usage (tenant_usage_daily.llm_tokens)
            self.audit.record(user, "ask", question=question[:200], sources=sources, grounded=grounded,
                              tokens=tokens)
