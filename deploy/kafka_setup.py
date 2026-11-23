"""Compose's Kafka access, from kafka/access.json (the one definition; the kind lab's Strimzi reads it too):
the topics, a SCRAM user per service, their ACLs and the anonymous user's (SeaweedFS). Run as compose's
`kafka-setup` service, as the admin on the broker's internal listener; idempotent (every `up` runs it).

    python deploy/kafka_setup.py kafka/access.json    (env: KAFKA_ADMIN_BOOTSTRAP, KAFKA_ADMIN_PASSWORD,
                                                       KAFKA_PW_<USER> per user, e.g. KAFKA_PW_API_INTERNAL)
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

RESOURCES = {"topic": "TOPIC", "group": "GROUP", "cluster": "BROKER"}   # confluent_kafka's ResourceType names
PATTERNS = {"literal": "LITERAL", "prefix": "PREFIXED"}


def bindings(access: dict) -> list[tuple[str, str, str, str, str]]:
    """(principal, resource type, name, pattern type, operation) for every right in the file: pure, tested."""
    out = []
    grants = [("User:ANONYMOUS", acls) for acls in [access.get("anonymous", [])]]
    grants += [(f"User:{user}", acls) for user, acls in access["users"].items()]
    for principal, acls in grants:
        for a in acls:
            for op in a["operations"]:
                out.append((principal, RESOURCES[a["type"]], a["name"], PATTERNS[a["patternType"]], op.upper()))
    return out


def partitions_to_raise(access: dict, current: dict[str, int]) -> dict[str, int]:
    """The topics with fewer partitions than the file says, and the count they get (Kafka only adds partitions)."""
    want = access["partitions"]
    # 0: a topic just created whose partitions the metadata doesn't show yet (it was made with `want`)
    return {t: want for t in access["topics"] if 0 < current.get(t, want) < want}


def password_env(user: str) -> str:
    """giodat-api-internal -> KAFKA_PW_API_INTERNAL"""
    return "KAFKA_PW_" + user.removeprefix("giodat-").upper().replace("-", "_")


def main(path: str) -> None:  # pragma: no cover - I/O against a broker; bindings() and password_env() are tested
    from confluent_kafka import KafkaError, KafkaException
    from confluent_kafka.admin import (
        AclBinding,
        AclOperation,
        AclPermissionType,
        AdminClient,
        NewPartitions,
        NewTopic,
        ResourcePatternType,
        ResourceType,
        ScramCredentialInfo,
        ScramMechanism,
        UserScramCredentialAlteration,
        UserScramCredentialUpsertion,
    )

    access = json.loads(Path(path).read_text())
    admin = AdminClient({"bootstrap.servers": os.environ["KAFKA_ADMIN_BOOTSTRAP"],
                         "security.protocol": "SASL_PLAINTEXT", "sasl.mechanisms": "PLAIN",
                         "sasl.username": "admin", "sasl.password": os.environ["KAFKA_ADMIN_PASSWORD"]})

    def settle(futures: dict[Any, Any], what: str, ignore: tuple[int, ...] = ()) -> None:
        for key, f in futures.items():
            try:
                f.result()
            except KafkaException as exc:  # reported per item; an existing topic is fine
                if exc.args[0].code() not in ignore:
                    raise SystemExit(f"{what} {key}: {exc}") from None

    settle(admin.create_topics([NewTopic(t, num_partitions=access["partitions"], replication_factor=1)
                                for t in access["topics"]]), "topic", ignore=(KafkaError.TOPIC_ALREADY_EXISTS,))
    # existing topics made with fewer: raised (keys move to other partitions; the consumers take any order)
    current = {t: len(m.partitions) for t, m in admin.list_topics(timeout=30).topics.items()}
    if raise_to := partitions_to_raise(access, current):
        settle(admin.create_partitions([NewPartitions(t, n) for t, n in raise_to.items()]), "partitions")
    info = ScramCredentialInfo(ScramMechanism.SCRAM_SHA_512, 4096)
    upserts: list[UserScramCredentialAlteration] = [
        UserScramCredentialUpsertion(user, info, os.environ[password_env(user)].encode())
        for user in access["users"]]
    settle(admin.alter_user_scram_credentials(upserts), "user")
    acls = [AclBinding(getattr(ResourceType, r), n, getattr(ResourcePatternType, p), principal, "*",
                       getattr(AclOperation, op), AclPermissionType.ALLOW)
            for principal, r, n, p, op in bindings(access)]
    settle(admin.create_acls(acls), "acl")
    # shortcut: only adds; a right removed from access.json stays until removed by hand (or `make down`): fine for dev
    print(f"kafka access ok: {len(access['topics'])} topics, {len(access['users'])} users, {len(acls)} ACLs")


if __name__ == "__main__":
    main(sys.argv[1])
