FROM python:3.12-slim
WORKDIR /app
# generated from requirements.in with exact versions + hashes (`make lock`)
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY filer.proto adapter.py ./
RUN python -m grpc_tools.protoc -I. --python_out=. filer.proto
CMD ["python", "-u", "adapter.py"]
