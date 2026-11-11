"""The pipeline's event contract: what each outbox message carries.

Producers (the services) build messages only here, so a payload is defined once for
both its producers and its consumers (the stage handlers, the deleter, the acl worker).
Pure: no I/O; the outbox relay publishes them.
"""
from __future__ import annotations

from typing import Iterable, Optional

from .domain import FileRecord, User
from .ports import OutboxMessage


def finalize_request(topic: str, file_id: str, version: int) -> OutboxMessage:
    """Verify an upload (the s3-events topic also carries storage notifications)."""
    return OutboxMessage(topic=topic, key=file_id, payload={"finalize": file_id, "version": version})


def uploaded_payload(rec: FileRecord) -> dict:
    return {
        "file_id": rec.file_id, "version": rec.version, "tenant_id": rec.tenant_id,
        "owner_id": rec.owner_id, "key": rec.object_key, "sha256": rec.sha256,
        "mime": rec.mime, "size": rec.size,
    }


def uploaded_message(topic: str, rec: FileRecord) -> OutboxMessage:
    return OutboxMessage(topic=topic, key=rec.file_id, payload=uploaded_payload(rec))


def stage_message(topic: str, file_id: str, version: int) -> OutboxMessage:
    """Hand a version to the next stage (scanned, extracted): it re-reads the record."""
    return OutboxMessage(topic=topic, key=file_id, payload={"file_id": file_id, "version": version})


def deletion_message(topic: str, file_id: str, versions: Iterable[FileRecord], scope: str) -> OutboxMessage:
    """Tell the deleter what to purge: the whole file, or specific versions."""
    return OutboxMessage(topic=topic, key=file_id, payload={
        "file_id": file_id, "scope": scope,
        "versions": [{"version": v.version, "key": v.object_key, "upload_id": v.upload_id} for v in versions],
    })


def acl_message(topic: str, file_id: str) -> OutboxMessage:
    # carries no ACL: the consumer reads the current one, so out-of-order
    # events can't resurrect a revoked share (latest state always wins)
    return OutboxMessage(topic=topic, key=file_id, payload={"file_id": file_id})


def purge_message(topic: str, user_id: str, tenant_id: str, actor: Optional[User],
                  files_deleted: int = 0, shares_revoked: int = 0) -> OutboxMessage:
    """Purge a user: a job for the deleter (on its topic, a kind of its own), one batch per message, the counts so far
    carried along for the audit entry at the end."""
    return OutboxMessage(topic=topic, key=user_id, payload={
        "purge_user": user_id, "tenant_id": tenant_id,
        "actor": [actor.user_id, actor.tenant_id] if actor else None,
        "files_deleted": files_deleted, "shares_revoked": shares_revoked,
    })


def is_purge(payload: dict) -> bool:
    """A purge job, not a file deletion (both arrive on the deleter's topic)."""
    return "purge_user" in payload
