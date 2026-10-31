"""Entry point executed inside the extraction sandbox process.

stdin:  b"<mime>\\n" + file bytes
stdout: JSON {"pages": [...], "metadata": {...}} or {"error": "..."}
"""
import json
import sys


def main() -> None:
    raw = sys.stdin.buffer.read()
    mime, _, data = raw.partition(b"\n")
    try:
        from searchsvc.adapters.extractors import LocalExtractor
        from searchsvc.domain import PermanentError

        try:
            result = LocalExtractor().extract(data, mime.decode())
            out = {"pages": result.pages, "metadata": result.metadata}
        except PermanentError as exc:
            out = {"error": str(exc)}
    except MemoryError:
        out = {"error": "extractor ran out of memory"}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
