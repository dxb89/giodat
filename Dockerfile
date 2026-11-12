FROM python:3.14.10-slim@sha256:9aaa474097d094040649f2162a627c0049b408f52138d980916788d80f04802f
# tesseract + poppler are only needed by the extract worker (OCR=tesseract)
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr poppler-utils \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# exact versions + hashes from uv.lock (run `make lock` if it's missing)
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /bin/uv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
ENV PATH="/app/.venv/bin:$PATH"
COPY giodat ./giodat
COPY migrations ./migrations
COPY es ./es
# /run/extract: the extractor's socket (a volume shared with the extract worker takes these permissions)
RUN useradd --create-home app && chown -R app /app && mkdir -p /run/extract && chown app /run/extract
USER app
ENV PYTHONUNBUFFERED=1
CMD ["python", "-m", "giodat", "api"]
