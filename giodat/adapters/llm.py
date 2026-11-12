"""LLM backends for ask (the LLM port): Claude over HTTPS, a local model through Ollama, and an extractive
fallback."""
from __future__ import annotations

import logging
import re
from typing import Any, Sequence

from ..ports import LLMResult, LLMUnavailable
from ..prompting import NO_ANSWER, SYSTEM_PROMPT, build_prompt, quotable

log = logging.getLogger(__name__)


class AnthropicLLM:
    """Claude via the Messages API (plain HTTPS, no SDK dependency)."""

    name = "anthropic"
    URL = "https://api.anthropic.com/v1/messages"

    def __init__(self, api_key: str, model: str, max_tokens: int = 800, timeout_s: float = 30,
                 session: Any = None):
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY is required for LLM_BACKEND=anthropic")
        if session is None:
            import requests
            session = requests.Session()
        self.api_key, self.model, self.max_tokens, self.timeout_s, self.http = \
            api_key, model, max_tokens, timeout_s, session

    def answer(self, question: str, sources: Sequence[dict]) -> LLMResult:
        try:
            resp = self.http.post(self.URL, timeout=self.timeout_s, headers={
                "x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json",
            }, json={
                "model": self.model, "max_tokens": self.max_tokens, "system": SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": build_prompt(question, sources)}],
            })
        except Exception as exc:  # network error / timeout
            raise LLMUnavailable("the answer service is unavailable, try again") from exc
        if resp.status_code in (429, 500, 502, 503, 504, 529):
            raise LLMUnavailable("the model is overloaded, try again")  # not "busy": that's a full slot (ask.py)
        if resp.status_code >= 400:
            # e.g. 401 (key revoked or mistyped), 400: retrying won't help; say so in the logs, and
            # answer like any LLM outage (503, counted as llm_error) instead of a bare 500
            log.error("LLM request refused: HTTP %s %s", resp.status_code, str(getattr(resp, "text", ""))[:500])
            raise LLMUnavailable("the answer service is unavailable")
        try:  # another process's reply: anything unexpected is an outage, never an unhandled 500
            body = resp.json()
            text = "".join(b.get("text", "") for b in body["content"] if b.get("type") == "text")   # required
            usage = body.get("usage", {})
            return LLMResult(text=text.strip(), model=str(body.get("model", self.model)),
                             input_tokens=int(usage.get("input_tokens", 0)),
                             output_tokens=int(usage.get("output_tokens", 0)))
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            log.warning("LLM reply unreadable: %s", type(exc).__name__)
            raise LLMUnavailable("the answer service is unavailable, try again") from exc


class OllamaLLM:
    """A local model through Ollama's chat API: a sibling container (compose, no key), or behind an API gateway with a
    bearer key and its own CA (kind: deploy/llm, reached like Claude's API).
    The same system prompt and fenced sources as Claude, so the citation checks hold whichever model answers."""

    name = "ollama"

    def __init__(self, url: str, model: str, max_tokens: int = 800, timeout_s: float = 30, session: Any = None,
                 api_key: str = "", ca_cert: str = ""):
        if not url.startswith(("http://", "https://")):
            raise ValueError("OLLAMA_URL must be the Ollama server's http(s) URL for LLM_BACKEND=ollama")
        if not model:
            raise ValueError("OLLAMA_MODEL is required for LLM_BACKEND=ollama")
        if session is None:
            import requests
            session = requests.Session()
        if ca_cert:   # behind a gateway with its own CA (deploy/llm): verify against it, never skip verification
            session.verify = ca_cert
        self.url, self.model, self.max_tokens, self.timeout_s, self.http = \
            url.rstrip("/") + "/api/chat", model, max_tokens, timeout_s, session
        self.headers = {"content-type": "application/json"}
        if api_key:
            self.headers["authorization"] = f"Bearer {api_key}"

    def answer(self, question: str, sources: Sequence[dict]) -> LLMResult:
        try:
            resp = self.http.post(self.url, timeout=self.timeout_s, headers=self.headers, json={
                "model": self.model, "stream": False, "options": {"num_predict": self.max_tokens},
                "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                             {"role": "user", "content": build_prompt(question, sources)}],
            })
        except Exception as exc:  # network error / over the time budget
            raise LLMUnavailable("the answer service is unavailable, try again") from exc
        if resp.status_code >= 500:
            raise LLMUnavailable("the model is overloaded, try again")  # not "busy": that's a full slot (ask.py)
        if resp.status_code >= 400:
            # e.g. 404: the model isn't pulled; retrying won't help: say so in the logs, answer like an outage
            log.error("local LLM refused: HTTP %s %s", resp.status_code, str(getattr(resp, "text", ""))[:500])
            raise LLMUnavailable("the answer service is unavailable")
        try:  # another process's reply: anything unexpected is an outage, never an unhandled 500
            body = resp.json()
            message = body["message"]
            return LLMResult(text=str(message["content"]).strip(), model=str(body.get("model", self.model)),
                             input_tokens=int(body.get("prompt_eval_count", 0)),
                             output_tokens=int(body.get("eval_count", 0)))
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            log.warning("local LLM reply unreadable: %s", type(exc).__name__)
            raise LLMUnavailable("the answer service is unavailable, try again") from exc


class ExtractiveLLM:
    """No-API fallback for dev/tests: quotes the source sentences that best
    match the question, with citations. Same contract as a real model."""

    name = "extractive"
    _WORD = re.compile(r"\w+", re.UNICODE)
    _STOP = {"the", "a", "an", "of", "to", "in", "is", "are", "what", "which", "who", "how", "for", "and",
             "or", "on", "with", "do", "does", "did", "was", "were", "be", "it", "this", "that", "our", "we"}

    def answer(self, question: str, sources: Sequence[dict]) -> LLMResult:
        terms = {w.lower() for w in self._WORD.findall(question)} - self._STOP
        scored = []
        for s in sources:
            for sentence in re.split(r"(?<=[.!?])\s+|\n+", s["text"]):
                words = {w.lower() for w in self._WORD.findall(sentence)}
                overlap = len(terms & words)
                if overlap:
                    scored.append((overlap, -s["n"], sentence.strip(), s["n"]))
        if not scored:
            return LLMResult(text=NO_ANSWER, model="extractive")
        scored.sort(reverse=True)
        picked, used = [], set()
        for _, _, sentence, n in scored:
            if sentence not in used:
                used.add(sentence)
                picked.append(f"{quotable(sentence)} [{n}]")
            if len(picked) == 2:
                break
        return LLMResult(text=" ".join(picked), model="extractive")
