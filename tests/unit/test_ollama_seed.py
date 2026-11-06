"""deploy/ollama_seed.py (`make ollama-seed`): copy exactly one model from the host's Ollama store, nothing else."""
import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/ollama_seed.py"
_spec = importlib.util.spec_from_file_location("ollama_seed", SCRIPT)
assert _spec and _spec.loader
seed_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(seed_mod)

D1, D2, D3 = ("sha256:" + c * 64 for c in "abc")


@pytest.mark.parametrize("model, path", [
    ("ministral-3:3b", "manifests/registry.ollama.ai/library/ministral-3/3b"),
    ("mistral", "manifests/registry.ollama.ai/library/mistral/latest"),
    ("someone/tiny-model:q4", "manifests/registry.ollama.ai/someone/tiny-model/q4"),
])
def test_a_model_name_maps_to_its_manifest(model, path):
    assert str(seed_mod.manifest_path(model)) == path


@pytest.mark.parametrize("model", ["", "../etc:passwd", "Mistral:7b", "a/b/c:1", "m:../x"])
def test_a_name_that_isnt_a_model_is_refused(model):
    with pytest.raises(SystemExit):
        seed_mod.manifest_path(model)


def test_a_digest_that_isnt_sha256_hex_is_refused():
    # a digest becomes a file name under blobs/: "../" in one would copy from outside the store
    with pytest.raises(SystemExit, match="digests"):
        seed_mod.blobs({"config": {"digest": D1}, "layers": [{"digest": "sha256:../../etc/passwd"}]})


def test_a_file_that_isnt_an_ollama_manifest_is_refused_with_a_message():
    with pytest.raises(SystemExit, match="not an Ollama manifest"):
        seed_mod.blobs({"config": {"digest": D1}})
    with pytest.raises(SystemExit, match="not an Ollama manifest"):
        seed_mod.blobs({"config": {"digest": D1}, "layers": ["not", "objects"]})
    with pytest.raises(SystemExit, match="unexpected digests"):   # not a string: refused, not a raw TypeError
        seed_mod.blobs({"config": {"digest": D1}, "layers": [{"digest": 42}]})


def test_seeding_copies_the_models_manifest_and_only_its_blobs(tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    man = src / "manifests/registry.ollama.ai/library/ministral-3/3b"
    man.parent.mkdir(parents=True)
    man.write_text(json.dumps({"config": {"digest": D1}, "layers": [{"digest": D2}]}))
    (src / "blobs").mkdir()
    for d in (D1, D2, D3):   # D3 belongs to another model on the host
        (src / "blobs" / d.replace(":", "-")).write_text(d)
    seed_mod.seed(src, dst, "ministral-3:3b")
    assert sorted(p.name for p in (dst / "blobs").iterdir()) == sorted(d.replace(":", "-") for d in (D1, D2))
    assert (dst / "manifests/registry.ollama.ai/library/ministral-3/3b").read_text() == man.read_text()


def test_a_model_the_host_hasnt_pulled_is_refused_with_how_to_pull_it(tmp_path):
    with pytest.raises(SystemExit, match="ollama pull"):
        seed_mod.seed(tmp_path, tmp_path / "dst", "ministral-3:3b")
