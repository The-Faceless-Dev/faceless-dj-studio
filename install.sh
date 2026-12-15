#!/usr/bin/env bash
set -euo pipefail

WITH_VOICE_CONVERSION=0
VOICE_DEVICE=cuda
for arg in "$@"; do
  case "$arg" in
    --with-voice-conversion) WITH_VOICE_CONVERSION=1 ;;
    --voice-device=cuda) VOICE_DEVICE=cuda ;;
    --voice-device=cpu) VOICE_DEVICE=cpu ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
PYTHON="${PYTHON:-python3.11}"
if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "Python 3.11 is required (including its venv module). Install python3.11 and python3.11-venv, then rerun." >&2
  exit 1
fi
if ! "$PYTHON" -c 'import sys; assert sys.version_info[:2] == (3, 11)' >/dev/null 2>&1; then
  echo "$PYTHON must point to Python 3.11." >&2
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y ffmpeg
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y ffmpeg
  elif command -v pacman >/dev/null 2>&1; then
    sudo pacman -S --needed --noconfirm ffmpeg
  else
    echo "FFmpeg and FFprobe are required. Install them with your OS package manager, then rerun." >&2
    exit 1
  fi
fi
command -v ffmpeg >/dev/null 2>&1 && command -v ffprobe >/dev/null 2>&1 || {
  echo "FFmpeg installation did not provide both ffmpeg and ffprobe on PATH." >&2
  exit 1
}

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then "$PYTHON" -m venv "$ROOT/.venv"; fi
"$ROOT/.venv/bin/python" -m pip install --upgrade pip
"$ROOT/.venv/bin/python" -m pip install '.[dev]'
if [[ "$WITH_VOICE_CONVERSION" == 1 ]]; then
  if [[ "$VOICE_DEVICE" == cuda ]] && ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "CUDA was requested but nvidia-smi is unavailable. Install an NVIDIA driver or use --voice-device=cpu." >&2
    exit 1
  fi
  "$ROOT/.venv/bin/python" "$ROOT/tools/setup_meanvc2.py" --python "$PYTHON" --device "$VOICE_DEVICE"
fi

echo "Faceless DJ Studio is installed. Run ./run.sh and open http://127.0.0.1:7878."
