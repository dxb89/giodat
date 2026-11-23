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


def test_topics_made_with_fewer_partitions_are_raised_to_the_files_count_and_never_lowered():
    # more partitions: more files of a stage in flight at once, and one tenant's bulk upload spread over more queues
    # (design review 2026-11-19, item 2); compose's setup and kind's chart both take the count from the file
    access = {"topics": ["a", "b", "c"], "partitions": 12}
    assert kafka_setup.partitions_to_raise(access, {"a": 3, "b": 12, "c": 20}) == {"a": 12}
    assert kafka_setup.partitions_to_raise(access, {}) == {}   # not made yet: created with the count
    assert kafka_setup.partitions_to_raise(access, {"a": 0}) == {}   # just created, its metadata not there yet


def test_every_place_that_makes_topics_takes_their_list_and_count_from_the_file():
    # one owner (kafka/access.json): compose's setup reads it, kind's chart gets it through Terraform, and the base's
    # init-topics Job (other clusters) is a checked copy
    import re
    chart = (ROOT / "deploy/terraform/charts/kafka/templates/topics.yaml").read_text()
    setup = (ROOT / "deploy/kafka_setup.py").read_text()
    assert '{{ required "partitions: kafka/access.json\'s" $.Values.partitions }}' in chart
    assert 'num_partitions=access["partitions"]' in setup and ACCESS["partitions"] >= 12   # README and STATUS say 12
    job = (ROOT / "deploy/k8s/base/init-jobs.yaml").read_text().split("name: init-buckets")[0]
    loop = re.search(r"for t in (.*?); do", job, re.S)
    assert loop and loop.group(1).replace("\\", " ").split() == ACCESS["topics"]
    assert re.findall(r"--partitions (\d+)", job) == [str(ACCESS["partitions"])]
