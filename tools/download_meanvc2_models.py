from __future__ import annotations

import argparse
import hashlib
import os
import shutil
from pathlib import Path

from huggingface_hub import hf_hub_download


MEANVC2_REVISION = "39cdd19522fe896c227da691314d9a0e3b995486"
SPEAKER_REVISION = "370343fa7c9a98052494944b585b16a9414fcb33"
CONFIG_REVISION = "065817b9d0eef406fbddd7915d16a62740bc014f"
SPEAKER_SHA256 = "51f07e3b94d9e0262a6a675ef5a087be3dd09e8c62e9d886827f44f82fe7f94b"
CONFIG_SHA256 = "d8c312a42f3a73e969894b59ae918312811d5e6f34744c0e970455af6fefcd38"


def _copy_hf_file(
    repo: str,
    revision: str,
    filename: str,
    target: Path,
    *,
    sha256: str | None = None,
    expected_size: int | None = None,
) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and expected_size and target.stat().st_size == expected_size:
        if not sha256:
            print(f"Verified existing {target.name} size", flush=True)
            return
    if target.is_file() and sha256:
        with target.open("rb") as stream:
            existing_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if existing_digest == sha256:
            print(f"Verified existing {target.name}", flush=True)
            return
    source = hf_hub_download(repo_id=repo, filename=filename, revision=revision)
    shutil.copy2(source, target)
    if sha256:
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != sha256:
            target.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 verification failed for {filename}: {digest}")
    if expected_size and target.stat().st_size != expected_size:
        actual_size = target.stat().st_size
        target.unlink(missing_ok=True)
        raise RuntimeError(f"Size verification failed for {filename}: {actual_size} bytes")
    print(f"Installed {target.relative_to(target.parents[3])} ({target.stat().st_size:,} bytes)", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Download pinned MeanVC2 checkpoints for Faceless DJ Studio.")
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"
    root = args.root.resolve()
    _copy_hf_file("ASLP-lab/MeanVC2", MEANVC2_REVISION, "fastu2pp_80ms.pt", root / "preprocess/ckpts/fastu2pp_80ms.pt", expected_size=246_292_087)
    _copy_hf_file("ASLP-lab/MeanVC2", MEANVC2_REVISION, "meanvc2_40ms_40ms.safetensors", root / "ckpts/pretrained_models/meanvc2_40ms_40ms.safetensors", expected_size=70_839_448)
    _copy_hf_file("ASLP-lab/MeanVC2", MEANVC2_REVISION, "vocos.pt", root / "ckpts/vocos/vocos.pt", expected_size=33_223_674)
    _copy_hf_file("hidoba/wavlm_large_finetune", SPEAKER_REVISION, "wavlm_large_finetune.pth", root / "preprocess/ckpts/wavlm_large_finetune.pth", sha256=SPEAKER_SHA256, expected_size=1_301_926_579)
    _copy_hf_file("theoracleguy/MeanVC2-OpenVox-Quality", CONFIG_REVISION, "preprocess/ckpts/wavlm_large_cfg.pt", root / "preprocess/ckpts/wavlm_large_cfg.pt", sha256=CONFIG_SHA256, expected_size=2_333)


if __name__ == "__main__":
    main()
