"""deploy/kafka_setup.py: compose's Kafka access from kafka/access.json."""
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("kafka_setup", ROOT / "deploy/kafka_setup.py")
assert spec and spec.loader
kafka_setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kafka_setup)
ACCESS = json.loads((ROOT / "kafka/access.json").read_text())


def test_every_right_in_the_file_becomes_one_acl_binding():
    rights = sum(len(a["operations"]) for acls in [ACCESS["anonymous"], *ACCESS["users"].values()] for a in acls)
    got = kafka_setup.bindings(ACCESS)
    assert len(got) == rights == len(set(got))
    assert ("User:ANONYMOUS", "TOPIC", "seaweedfs_filer", "LITERAL", "WRITE") in got
    assert ("User:giodat-scan", "GROUP", "giodat-scan", "LITERAL", "READ") in got
    assert ("User:giodat-scan", "TOPIC", "files.retry.", "PREFIXED", "WRITE") in got
    assert {b[0] for b in got if b[2] == "files.uploaded" and b[4] == "READ"} == {"User:giodat-scan"}


def test_each_user_has_its_own_password_variable():
    names = [kafka_setup.password_env(u) for u in ACCESS["users"]]
    assert kafka_setup.password_env("giodat-api-internal") == "KAFKA_PW_API_INTERNAL"
    assert len(set(names)) == len(names)
