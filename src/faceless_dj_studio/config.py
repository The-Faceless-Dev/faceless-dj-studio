from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class StudioConfig:
    host: str = "127.0.0.1"
    port: int = 7878
    storage_dir: Path = Path.home() / ".faceless-dj-studio"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    bitrate: str = "128k"
    max_upload_bytes: int = 512 * 1024 * 1024
    meanvc2_root: Path | None = None
    meanvc2_python: str | None = None
    meanvc2_device: str = "auto"

    @classmethod
    def from_env(cls) -> "StudioConfig":
        host = os.getenv("FACELESS_DJ_HOST", "127.0.0.1").strip()
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Faceless DJ Studio must bind to loopback for the local control API.")
        bitrate = os.getenv("FACELESS_DJ_BITRATE", "128k").strip()
        if bitrate not in {"96k", "128k", "192k", "256k"}:
            raise ValueError("FACELESS_DJ_BITRATE must be 96k, 128k, 192k, or 256k.")
        default_storage = Path.home() / ".faceless-dj-studio"
        port = int(os.getenv("FACELESS_DJ_PORT", "7878"))
        max_upload_bytes = int(os.getenv("FACELESS_DJ_MAX_UPLOAD_MB", "512")) * 1024 * 1024
        meanvc2_root_value = os.getenv("FACELESS_DJ_MEANVC2_ROOT", "").strip()
        meanvc2_python = os.getenv("FACELESS_DJ_MEANVC2_PYTHON", "").strip()
        meanvc2_device = os.getenv("FACELESS_DJ_MEANVC2_DEVICE", "auto").strip().lower()
        if not 1 <= port <= 65535:
            raise ValueError("FACELESS_DJ_PORT must be between 1 and 65535.")
        if max_upload_bytes <= 0:
            raise ValueError("FACELESS_DJ_MAX_UPLOAD_MB must be positive.")
        if meanvc2_device not in {"auto", "cpu", "cuda"}:
            raise ValueError("FACELESS_DJ_MEANVC2_DEVICE must be auto, cpu, or cuda.")
        return cls(
            host=host,
            port=port,
            storage_dir=Path(os.getenv("FACELESS_DJ_STORAGE_DIR", str(default_storage))).expanduser(),
            ffmpeg=os.getenv("FFMPEG_BINARY", "ffmpeg"),
            ffprobe=os.getenv("FFPROBE_BINARY", "ffprobe"),
            bitrate=bitrate,
            max_upload_bytes=max_upload_bytes,
            meanvc2_root=Path(meanvc2_root_value).expanduser() if meanvc2_root_value else None,
            meanvc2_python=meanvc2_python or None,
            meanvc2_device=meanvc2_device,
        )

    def resolve_ffmpeg(self) -> str:
        found = shutil.which(self.ffmpeg)
        if not found:
            raise RuntimeError(f"FFmpeg executable not found: {self.ffmpeg}. Install FFmpeg or set FFMPEG_BINARY.")
        return found

    def resolve_ffprobe(self) -> str:
        found = shutil.which(self.ffprobe)
        if not found:
            raise RuntimeError(f"FFprobe executable not found: {self.ffprobe}. Install FFmpeg or set FFPROBE_BINARY.")
        return found
