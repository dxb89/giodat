"""Entry point executed inside the extraction sandbox process.

stdin:  a JSON request line + b"\\n" + file bytes. Requests:
        {"op": "extract", "mime": ...} -> {"pages": [...], "metadata": {...}}
        {"op": "ocr", "mime": ..., "pages": [0, 3]} -> {"0": "text", "3": "text"}
stdout: JSON {"result": ...} or {"error": "..."}
"""
import json
import sys


def main() -> None:
    raw = sys.stdin.buffer.read()
    header, _, data = raw.partition(b"\n")
    try:
        from searchsvc.adapters.extractors import LocalExtractor, TesseractOcr
        from searchsvc.domain import PermanentError

        req = json.loads(header)
        try:
            if req["op"] == "extract":
                result = LocalExtractor().extract(data, req["mime"], req.get("max_pages"))
                out: dict = {"result": {"pages": result.pages, "metadata": result.metadata,
                                        "page_count": result.page_count}}
            elif req["op"] == "ocr":
                out = {"result": TesseractOcr().ocr(data, req["mime"], req["pages"])}
            else:
                out = {"error": f"unknown op {req['op']!r}"}
        except PermanentError as exc:
            out = {"error": str(exc)}
        except Exception as exc:  # e.g. poppler refusing a malformed PDF: a bad file, not a worker fault
            out = {"error": f"{req['op']} failed: {type(exc).__name__}: {exc}"}
    except MemoryError:
        out = {"error": "extractor ran out of memory"}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
