# 15. OCR inside the extraction sandbox

- Date: 2026-11-03
- Status: Accepted; its open items done by 16 and 17

- poppler (`pdftoppm`) and tesseract parse hostile PDFs and have long CVE histories; they ran
  in the extract worker, which holds the database, storage and JWT credentials. `SandboxedOcr`
  runs them in the same child as extraction (`extract_child`, one JSON request line + the bytes):
  clean environment, the same rlimits (inherited by the tools it starts), one page per call.
- Each page's timeout is capped to what's left of `OCR_BUDGET_S`, so OCR still fits inside
  `OCR_BUDGET_S + EXTRACT_TIMEOUT_S < STUCK_AFTER_S`. A page that crashes or times out is
  skipped (a `PermanentError` from the port), not the whole file: its text extraction succeeded.
- Still open (design review #1): no network in the sandbox, per-service credentials.
