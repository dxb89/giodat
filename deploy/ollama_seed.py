"""Copy one model the host's Ollama has pulled into another Ollama store (`make ollama-seed`; DESIGN_LOG 30).

The container's Ollama has no internet, so its model comes from the host's store: the model's manifest and exactly the
blobs it lists, nothing else (the host may hold other models). Usage: ollama_seed.py SRC_MODELS DST_MODELS MODEL[:TAG]
"""
from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def manifest_path(model: str) -> Path:
    """`name`, `name:tag` or `namespace/name:tag` -> its manifest under the models directory (tag: latest)."""
    name, _, tag = model.partition(":")
    namespace, _, short = name.rpartition("/")
    if not short or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", short) or (tag and not re.fullmatch(r"[\w.-]+", tag)) \
            or (namespace and not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", namespace)):
        raise SystemExit(f"not a model name: {model!r}")
    return Path("manifests/registry.ollama.ai", namespace or "library", short, tag or "latest")


def blobs(manifest: dict) -> list[str]:
    """The blob files a manifest lists; a digest that isn't sha256 hex would be a path, not a blob: refused."""
    try:
        digests = [manifest["config"]["digest"]] + [layer["digest"] for layer in manifest["layers"]]
    except (KeyError, TypeError) as exc:
        raise SystemExit("not an Ollama manifest: it needs config.digest and layers[].digest") from exc
    bad = [d for d in digests if not (isinstance(d, str) and DIGEST.fullmatch(d))]
    if bad:
        raise SystemExit(f"unexpected digests in the manifest: {bad[:3]}")
    return [d.replace(":", "-") for d in digests]


def seed(src: Path, dst: Path, model: str) -> None:
    man = manifest_path(model)
    if not (src / man).is_file():
        raise SystemExit(f"{model} isn't in {src}: pull it on the host first (ollama pull {model})")
    files = blobs(json.loads((src / man).read_text()))
    (dst / man).parent.mkdir(parents=True, exist_ok=True)
    (dst / "blobs").mkdir(parents=True, exist_ok=True)
    for f in files:
        shutil.copy(src / "blobs" / f, dst / "blobs" / f)
    shutil.copy(src / man, dst / man)   # last: a manifest only once every blob it names is there
    print(f"seeded {model}: {len(files)} files")


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    seed(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
