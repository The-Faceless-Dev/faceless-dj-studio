from __future__ import annotations

import asyncio
import os
import re
import shutil
from urllib.parse import urlparse

from .config import StudioConfig


async def enumerate_live_inputs(config: StudioConfig) -> dict[str, object]:
    """Return locally available capture devices without making them a startup requirement."""
    ffmpeg = config.resolve_ffmpeg()
    if os.name == "nt":
        try:
            process = await asyncio.create_subprocess_exec(
                ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=8)
        except (OSError, asyncio.TimeoutError) as exc:
            return {"inputs": [], "message": f"Could not enumerate DirectShow devices: {exc}"}

        devices = []
        for line in stderr.decode("utf-8", errors="replace").splitlines():
            match = re.search(r'"(.+?)"\s+\(audio\)', line, re.IGNORECASE)
            if match:
                name = match.group(1)
                devices.append({"id": f"dshow:{name}", "label": name, "backend": "dshow"})
        return {"inputs": devices, "message": None if devices else "No DirectShow audio inputs were found."}

    if os.name == "posix":
        pactl = shutil.which("pactl")
        if pactl:
            try:
                process = await asyncio.create_subprocess_exec(
                    pactl, "list", "short", "sources",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
            except (OSError, asyncio.TimeoutError) as exc:
                return {"inputs": [], "message": f"Could not enumerate PulseAudio/PipeWire inputs: {exc}"}
            if process.returncode == 0:
                devices = []
                for line in stdout.decode("utf-8", errors="replace").splitlines():
                    fields = line.split()
                    if len(fields) >= 2:
                        name = fields[1]
                        devices.append({"id": f"pulse:{name}", "label": name, "backend": "pulse"})
                return {"inputs": devices, "message": None if devices else "No PulseAudio/PipeWire sources were found."}
            detail = stderr.decode("utf-8", errors="replace").strip()
            return {"inputs": [], "message": detail or "pactl could not enumerate audio sources."}

        arecord = shutil.which("arecord")
        if arecord:
            try:
                process = await asyncio.create_subprocess_exec(
                    arecord, "-L",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=5)
            except (OSError, asyncio.TimeoutError) as exc:
                return {"inputs": [], "message": f"Could not enumerate ALSA inputs: {exc}"}
            devices = []
            for line in stdout.decode("utf-8", errors="replace").splitlines():
                name = line.strip()
                if name and not line[:1].isspace() and name not in {"null", "default"}:
                    devices.append({"id": f"alsa:{name}", "label": name, "backend": "alsa"})
            if devices:
                return {"inputs": devices, "message": None}

    return {"inputs": [], "message": "No supported capture-device backend was found. Use a network audio input URL instead."}


def validate_network_input_url(value: str) -> str:
    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https", "rtmp", "rtmps", "rtsp", "rtsps", "srt", "tcp", "udp"}:
        raise ValueError("Live input URL must use HTTP(S), RTMP(S), RTSP(S), SRT, TCP, or UDP.")
    if not parsed.hostname:
        raise ValueError("Enter a live input URL with a hostname.")
    return url


def capture_input_args(input_id: str) -> list[str]:
    backend, separator, device = input_id.partition(":")
    if not separator or not device:
        raise ValueError("Choose a listed live capture input.")
    if backend == "dshow":
        return ["-f", "dshow", "-i", f"audio={device}"]
    if backend == "pulse":
        return ["-f", "pulse", "-i", device]
    if backend == "alsa":
        return ["-f", "alsa", "-i", device]
    raise ValueError("Unsupported live capture backend.")
