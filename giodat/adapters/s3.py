"""S3-compatible object store (AWS S3, SeaweedFS, MinIO) via boto3."""
from __future__ import annotations

import base64
from typing import Any, Iterator, Optional

from ..ports import ObjectInfo

_MISSING = {"404", "NoSuchKey", "NotFound"}


def full_object_sha256(head_response: dict) -> Optional[str]:
    """Hex SHA-256 of the whole object if the store reports one.

    Multipart uploads report a COMPOSITE checksum ("<b64>-<parts>"), a hash of
    part hashes, which can't be compared with the file's digest: return None so
    the caller falls back to streaming.
    """
    value = head_response.get("ChecksumSHA256")
    if not value or "-" in value or head_response.get("ChecksumType") == "COMPOSITE":
        return None
    try:
        return base64.b64decode(value).hex()
    except ValueError:
        return None


class S3ObjectStore:
    def __init__(self, endpoint: str, public_endpoint: str, access_key: str,
                 secret_key: str, region: str, connect_timeout: int = 5, read_timeout: int = 30,
                 download_endpoint: Optional[str] = None):
        import boto3
        from botocore.config import Config

        opts = dict(signature_version="s3v4", s3={"addressing_style": "path"},
                    retries={"max_attempts": 5, "mode": "standard"},
                    connect_timeout=connect_timeout, read_timeout=read_timeout)
        try:
            # botocore >= 1.36 adds CRC checksums to every upload by default,
            # which several S3-compatible stores reject. Only send them when required.
            cfg = Config(request_checksum_calculation="when_required",
                         response_checksum_validation="when_required", **opts)
        except TypeError:  # older botocore without these options
            cfg = Config(**opts)
        common = dict(aws_access_key_id=access_key, aws_secret_access_key=secret_key,
                      region_name=region, config=cfg)
        # server-side calls go to the internal endpoint...
        self.client = boto3.client("s3", endpoint_url=endpoint, **common)
        # ...but presigned URLs sign the Host header, so they must be generated
        # for the hostname the *browser* will use (e.g. localhost:8333).
        self.presigner = boto3.client("s3", endpoint_url=public_endpoint, **common)
        # downloads are signed for a *separate origin* (ideally a separate
        # registrable domain, e.g. files.example-usercontent.com) so user
        # content never runs with your app's cookies or origin
        self.download_presigner = boto3.client(
            "s3", endpoint_url=download_endpoint or public_endpoint, **common)
        # pings run inside message handling (outage checks) and readiness: short limits, one try,
        # not the main client's 30 s x 5 retries (invariant 2: nothing slow in a handler)
        ping_cfg = cfg.merge(Config(connect_timeout=2, read_timeout=2,
                                    retries={"total_max_attempts": 1, "mode": "standard"}))
        self.ping_client = boto3.client("s3", endpoint_url=endpoint, **{**common, "config": ping_cfg})
        from botocore.exceptions import ClientError
        self._ClientError = ClientError

    def ping(self, timeout: float, bucket: str) -> None:
        """Does storage answer for `bucket`? At most a few seconds (its own client's limits)."""
        self.ping_client.head_bucket(Bucket=bucket)

    def _code(self, exc: Any) -> str:
        return str(exc.response.get("Error", {}).get("Code", ""))

    # ------------------------------------------------------------ presign
    def presign_put(self, bucket: str, key: str, content_type: str, expires_s: int,
                    sha256: Optional[str] = None) -> tuple[str, dict]:
        params = {"Bucket": bucket, "Key": key, "ContentType": content_type}
        headers = {"Content-Type": content_type}
        if sha256:
            # S3 verifies the bytes against this at upload time (BadDigest on
            # mismatch) and stores it, so the finalizer only needs a HEAD.
            b64 = base64.b64encode(bytes.fromhex(sha256)).decode()
            params["ChecksumSHA256"] = b64
            headers["x-amz-checksum-sha256"] = b64
        url = self.presigner.generate_presigned_url("put_object", Params=params, ExpiresIn=expires_s)
        return url, headers

    def presign_post(self, bucket: str, key: str, content_type: str, size: int, expires_s: int,
                     sha256: Optional[str] = None) -> dict:
        fields = {"Content-Type": content_type}
        conditions = [{"Content-Type": content_type}, ["content-length-range", size, size]]
        if sha256:
            b64 = base64.b64encode(bytes.fromhex(sha256)).decode()
            fields.update({"x-amz-checksum-algorithm": "SHA256", "x-amz-checksum-sha256": b64})
            conditions += [{"x-amz-checksum-algorithm": "SHA256"}, {"x-amz-checksum-sha256": b64}]
        post = self.presigner.generate_presigned_post(
            Bucket=bucket, Key=key, Fields=fields, Conditions=conditions, ExpiresIn=expires_s)
        return {"url": post["url"], "fields": post["fields"]}

    def presign_get(self, bucket: str, key: str, expires_s: int, filename: Optional[str] = None,
                    content_type: Optional[str] = None) -> str:
        from .http_headers import content_disposition

        params = {"Bucket": bucket, "Key": key}
        if filename:
            params["ResponseContentDisposition"] = content_disposition(filename)
        if content_type:
            params["ResponseContentType"] = content_type
        return self.download_presigner.generate_presigned_url("get_object", Params=params, ExpiresIn=expires_s)

    def presign_part(self, bucket: str, key: str, upload_id: str, part_no: int, expires_s: int) -> str:
        return self.presigner.generate_presigned_url(
            "upload_part",
            Params={"Bucket": bucket, "Key": key, "UploadId": upload_id, "PartNumber": part_no},
            ExpiresIn=expires_s)

    # ------------------------------------------------------------ multipart
    def create_multipart(self, bucket: str, key: str, content_type: str) -> str:
        resp = self.client.create_multipart_upload(Bucket=bucket, Key=key, ContentType=content_type)
        return resp["UploadId"]

    def list_parts(self, bucket: str, key: str, upload_id: str) -> list[dict]:
        parts, marker = [], 0
        while True:
            try:
                resp = self.client.list_parts(Bucket=bucket, Key=key, UploadId=upload_id,
                                              PartNumberMarker=marker)
            except self._ClientError as exc:
                if self._code(exc) == "NoSuchUpload":
                    return []
                raise
            parts += [{"n": p["PartNumber"], "etag": p["ETag"], "size": p["Size"]}
                      for p in resp.get("Parts", [])]
            if not resp.get("IsTruncated"):
                return parts
            marker = resp["NextPartNumberMarker"]

    def complete_multipart(self, bucket: str, key: str, upload_id: str, parts: list[dict]) -> None:
        self.client.complete_multipart_upload(
            Bucket=bucket, Key=key, UploadId=upload_id,
            MultipartUpload={"Parts": [{"PartNumber": p["n"], "ETag": p["etag"]}
                                       for p in sorted(parts, key=lambda p: p["n"])]})

    def list_multipart_uploads(self, bucket: str) -> Iterator[dict]:
        kw: dict = {"Bucket": bucket}
        while True:
            resp = self.client.list_multipart_uploads(**kw)
            for u in resp.get("Uploads", []):
                yield {"key": u["Key"], "upload_id": u["UploadId"], "initiated": u["Initiated"].timestamp()}
            if not resp.get("IsTruncated"):
                return
            kw.update(KeyMarker=resp["NextKeyMarker"], UploadIdMarker=resp["NextUploadIdMarker"])

    def list_objects(self, bucket: str) -> Iterator[dict]:
        kw: dict = {"Bucket": bucket}
        while True:
            resp = self.client.list_objects_v2(**kw)
            for o in resp.get("Contents", []):
                yield {"key": o["Key"], "size": o["Size"], "modified": o["LastModified"].timestamp()}
            if not resp.get("IsTruncated"):
                return
            kw["ContinuationToken"] = resp["NextContinuationToken"]

    def abort_multipart(self, bucket: str, key: str, upload_id: str) -> None:
        try:
            self.client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except self._ClientError as exc:
            if self._code(exc) != "NoSuchUpload":
                raise

    # ------------------------------------------------------------ objects
    def head(self, bucket: str, key: str) -> Optional[ObjectInfo]:
        try:
            resp = self.client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        except self._ClientError as exc:
            if self._code(exc) in _MISSING:
                return None
            raise
        return ObjectInfo(size=resp["ContentLength"], etag=resp.get("ETag", ""),
                          sha256=full_object_sha256(resp))

    def iter_bytes(self, bucket: str, key: str, chunk_size: int = 1 << 20) -> Iterator[bytes]:
        body = self.client.get_object(Bucket=bucket, Key=key)["Body"]
        try:
            yield from body.iter_chunks(chunk_size)
        finally:
            body.close()

    def get_bytes(self, bucket: str, key: str) -> bytes:
        return self.client.get_object(Bucket=bucket, Key=key)["Body"].read()

    def put_bytes(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)

    def copy(self, src_bucket: str, src_key: str, dst_bucket: str, dst_key: str) -> None:
        # single-request copy is fine up to 5 GB; our max file size is far below
        self.client.copy_object(Bucket=dst_bucket, Key=dst_key,
                                CopySource={"Bucket": src_bucket, "Key": src_key})

    def delete(self, bucket: str, key: str) -> None:
        try:
            self.client.delete_object(Bucket=bucket, Key=key)  # idempotent in S3
        except self._ClientError as exc:
            if self._code(exc) not in _MISSING:
                raise
