FROM python:3.14-slim
WORKDIR /app
# generated from requirements.in with exact versions + hashes (`make lock`); wheels only:
# the slim image has no compiler, so a version without a wheel fails here, clearly
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY filer.proto adapter.py ./
RUN python -m grpc_tools.protoc -I. --python_out=. filer.proto
# never root: it reads the filer's event stream and writes Kafka, nothing on disk
RUN useradd --system --uid 10001 --no-create-home adapter
USER 10001
CMD ["python", "-u", "adapter.py"]
