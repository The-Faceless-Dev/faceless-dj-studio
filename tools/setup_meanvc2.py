from __future__ import annotations

import argparse
import os
import subprocess
import sys
import venv
from pathlib import Path


SOURCE_REPOSITORY = "https://github.com/ASLP-lab/MeanVC2.git"
SOURCE_REVISION = "13acf84c1bf135ea5edad9c245b345289b06b33e"


def run(command: list[str], *, env: dict[str, str] | None = None) -> None:
    print("+", subprocess.list2cmdline(command), flush=True)
    subprocess.run(command, check=True, env=env)


def runtime_python(venv_path: Path) -> Path:
    return venv_path / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def prepare_source(root: Path) -> None:
    if (root / ".git").is_dir():
        current = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        if current != SOURCE_REVISION:
            raise RuntimeError(f"MeanVC2 source at {root} is {current}; expected pinned revision {SOURCE_REVISION}.")
    elif any(root.iterdir()):
        raise RuntimeError(f"Runtime destination is not empty and is not the pinned MeanVC2 repository: {root}")
    else:
        root.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "clone", "--filter=blob:none", SOURCE_REPOSITORY, str(root)])
        run(["git", "-C", str(root), "checkout", "--detach", SOURCE_REVISION])


def main() -> None:
    parser = argparse.ArgumentParser(description="Install the isolated MeanVC2 runtime used by Faceless DJ Studio.")
    parser.add_argument("--root", type=Path, default=Path.home() / ".faceless-dj-studio" / "runtime" / "MeanVC2")
    parser.add_argument("--python", default=sys.executable, help="Python 3.11 executable used to create the isolated runtime.")
    parser.add_argument("--device", choices=("cuda", "cpu"), default="cuda", help="Select the PyTorch wheel channel.")
    parser.add_argument("--reuse-venv", action="store_true", help="Accepted for compatibility; existing environments are reused automatically.")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    prepare_source(root)

    venv_path = root / "venv"
    python_path = runtime_python(venv_path)
    if not python_path.exists():
        version = subprocess.check_output([args.python, "-c", "import sys;print(f'{sys.version_info.major}.{sys.version_info.minor}')"], text=True).strip()
        if version != "3.11":
            raise RuntimeError(f"MeanVC2 installation requires Python 3.11; selected interpreter is Python {version}.")
        venv.EnvBuilder(with_pip=True).create(venv_path)
    else:
        version = subprocess.check_output([str(python_path), "-c", "import sys;print(f'{sys.version_info.major}.{sys.version_info.minor}')"], text=True).strip()
        if version != "3.11":
            raise RuntimeError(f"Existing MeanVC2 environment at {venv_path} uses Python {version}; expected 3.11.")

    index = "https://download.pytorch.org/whl/cu121" if args.device == "cuda" else "https://download.pytorch.org/whl/cpu"
    run([str(python_path), "-m", "pip", "install", "torch==2.5.1", "torchaudio==2.5.1", "--index-url", index])
    run([
        str(python_path), "-m", "pip", "install", "numpy>=1.26,<2.1", "x-transformers==2.2.11",
        "s3prl==0.4.18", "safetensors>=0.4", "huggingface_hub>=0.27", "soundfile>=0.12",
    ])

    if not python_path.is_file():
        raise RuntimeError(f"MeanVC2 Python environment is missing at {python_path}.")
    download_script = Path(__file__).with_name("download_meanvc2_models.py")
    run([str(python_path), str(download_script), "--root", str(root)], env={
        **os.environ,
        "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
        "HF_XET_HIGH_PERFORMANCE": "1",
    })
    print("MeanVC2 runtime is installed. Set FACELESS_DJ_MEANVC2_ROOT to this path if it is not the Studio default.")


if __name__ == "__main__":
    main()
