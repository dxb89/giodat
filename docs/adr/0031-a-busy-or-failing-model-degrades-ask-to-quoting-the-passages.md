# 31. A busy or failing model degrades ask to quoting the passages

- Date: 2026-11-07
- Status: Accepted

With the user ("degrade, don't fail"): a small local model answers one question at a time, so busy answers became
common; an error helps nobody when the passages are already retrieved. `AskService` gets a `fallback` (the
extractive quoting, injected by bootstrap; none when that is already the backend): a full answer slot or an
`LLMUnavailable` from the model answers with the most relevant passages and their citations, marked
`"degraded": "busy" | "unavailable"`, counted (`giodat_ask_requests_total{outcome="fallback_busy|fallback_unavailable"}`)
and logged as a warning; the web app says so. Citations are validated as for any answer. Without a fallback the old
503 (with Retry-After) stays. GLOSSARY "Answer" says what such an answer is (the user agreed the wording). The API
response gains an optional field (expand: older clients ignore it).
