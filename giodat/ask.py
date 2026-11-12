"""Ask your documents: retrieval-augmented answers with citations.

Retrieval reuses search (hybrid + Postgres access check + current version
only), so an answer can only ever draw on chunks the asker is allowed to see.
Document text is untrusted input: it's fenced in <source> blocks, the model
is told to treat it as data, and citations it returns are validated against
the sources actually sent.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import TYPE_CHECKING, Optional, Sequence

from . import metrics
from .config import Settings
from .domain import User, ValidationError
from .ports import LLM, LLMResult, LLMUnavailable
from .prompting import CITE, NO_ANSWER, plain_text, quote_top
from .search import SearchFilters, SearchService, snippet

if TYPE_CHECKING:  # for annotations only
    from .audit import AuditService

log = logging.getLogger(__name__)

ASK_REQUESTS = metrics.Counter("giodat_ask_requests_total", "Ask requests by outcome", ["outcome"])
LLM_LATENCY = metrics.Histogram("giodat_llm_duration_seconds", "LLM call latency", ["backend"])
LLM_TOKENS = metrics.Counter("giodat_llm_tokens_total", "LLM tokens used", ["backend", "kind"])

MAX_QUESTION_CHARS = 1000


class AskService:
    def __init__(self, settings: Settings, search: SearchService, llm: LLM, audit: Optional[AuditService] = None,
                 fallback: Optional[LLM] = None):
        self.s = settings
        self.search = search
        self.llm = llm
        self.audit = audit
        # degrade, don't fail: when the model is busy or down, quote the passages instead (GLOSSARY "Answer");
        # without one (tests, or the extractive backend itself), such a question is a 503
        self.fallback = fallback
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
                    "model": None, "degraded": None}

        degraded: Optional[str] = None
        fallback = self.fallback
        if not self._llm_slots.acquire(blocking=False):
            if fallback is None:
                ASK_REQUESTS.inc(outcome="busy")
                raise LLMUnavailable("the answer service is busy, try again")
            result, degraded = self._degrade(fallback, question, sources, "busy"), "busy"
        else:
            start = time.monotonic()
            try:
                result = self.llm.answer(question, sources)
            except LLMUnavailable:
                if fallback is None:
                    ASK_REQUESTS.inc(outcome="llm_error")
                    raise
                result, degraded = self._degrade(fallback, question, sources, "unavailable"), "unavailable"
            finally:
                self._llm_slots.release()
            if degraded is None:
                LLM_LATENCY.observe(time.monotonic() - start, backend=self.llm.name)
                LLM_TOKENS.inc(result.input_tokens, backend=self.llm.name, kind="input")
                LLM_TOKENS.inc(result.output_tokens, backend=self.llm.name, kind="output")

        # a model's Markdown goes; a degraded answer quotes the documents, whose text is never rewritten
        text = plain_text(result.text) if degraded is None else result.text
        answer, cited = self._validate_citations(text, len(sources))
        by_n = {s["n"]: s for s in sources}
        citations = [{"n": n, "file_id": by_n[n]["file_id"], "filename": by_n[n]["filename"],
                      "page": by_n[n]["page"], "version": by_n[n]["version"],
                      "snippet": snippet({"text": by_n[n]["text"], "highlight": by_n[n]["highlight"]})}
                     for n in cited]
        grounded = bool(citations)
        if degraded is None:   # one outcome per request: a degraded answer counted as fallback_* already
            ASK_REQUESTS.inc(outcome="answered" if grounded else "ungrounded")
        self._audit(user, question, len(sources), grounded, result)
        # `answer` is plain text: clients must render it as text, never HTML
        return {"question": question, "answer": answer, "citations": citations,
                "grounded": grounded, "model": result.model, "degraded": degraded}

    @staticmethod
    def _degrade(fallback: LLM, question: str, sources: Sequence[dict], why: str) -> LLMResult:
        """The model is busy or down: quote the most relevant passages instead (counted and logged: a fallback)."""
        result = fallback.answer(question, sources)
        quote = quote_top(sources) if result.text == NO_ANSWER else None
        if quote:
            # no word of the question in them, but retrieval ranked them most relevant: quote the top one
            # (GLOSSARY "Answer": quoted passages, never "not found" over passages we have)
            result = LLMResult(text=quote, model=result.model)
        ASK_REQUESTS.inc(outcome=f"fallback_{why}")   # counted once it answered: a failing fallback isn't one
        log.warning("ask answered by quoting the passages: the model is %s", why)
        return result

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
        cleaned = CITE.sub(keep, text)
        return re.sub(r"[ \t]{2,}", " ", cleaned).strip(), cited

    def _audit(self, user: User, question: str, sources: int, grounded: bool,
               result: Optional[LLMResult] = None) -> None:
        if self.audit is None:
            return
        # tokens feed per-tenant usage (tenant_usage_daily.llm_tokens) and, by model with input and output apart,
        # the AI meters billing reads (tenant_usage_tokens). A degraded answer used no model: no tokens, no model
        q = question[:200]
        if result is not None and (result.input_tokens or result.output_tokens):
            self.audit.record(user, "ask", question=q, sources=sources, grounded=grounded,
                              tokens=result.input_tokens + result.output_tokens, input_tokens=result.input_tokens,
                              output_tokens=result.output_tokens, model=result.model)
        else:
            self.audit.record(user, "ask", question=q, sources=sources, grounded=grounded, tokens=0)
