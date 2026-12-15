from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
import uuid
from pathlib import Path

from faceless_dj_studio.config import StudioConfig
from faceless_dj_studio.engine import BroadcastEngine


async def _file_chunks(path: Path):
    with path.open("rb") as audio:
        while chunk := audio.read(1024 * 1024):
            yield chunk


async def smoke_test(args: argparse.Namespace) -> dict[str, object]:
    root = args.root.resolve()
    source = args.source.resolve()
    target = args.target.resolve()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    storage = output.parent / f".meanvc2-studio-smoke-{uuid.uuid4().hex}"
    config = StudioConfig(
        storage_dir=storage,
        meanvc2_root=root,
        meanvc2_python=str(args.python.resolve()),
        meanvc2_device=args.device,
    )
    engine = BroadcastEngine(config)
    reference = await engine.meanvc2.save_reference(target.name, _file_chunks(target))
    engine.update_voice_conversion(True, str(reference["id"]))
    live_source = {
        "kind": "url",
        "url": "local file smoke test",
        "args": json.dumps(["-stream_loop", "-1", "-re", "-i", str(source)]),
        "label": "MeanVC2 smoke test",
    }
    listener = None
    chunks: list[bytes] = []
    try:
        await engine._start_live(live_source)
        listener = engine.stream()
        stop_at = time.monotonic() + args.duration
        while time.monotonic() < stop_at:
            try:
                chunk = await asyncio.wait_for(listener.__anext__(), timeout=3)
            except asyncio.TimeoutError:
                continue
            if chunk is None:
                break
            chunks.append(chunk)
        output.write_bytes(b"".join(chunks))
        runtime_status = engine.meanvc2.status()
        if engine.status()["activeSource"] != "live":
            raise RuntimeError(f"Expected live input, got {engine.status()['activeSource']}.")
        if not runtime_status["active"]:
            raise RuntimeError(f"MeanVC2 stopped during the smoke test: {runtime_status['lastError']}")
    finally:
        await engine.stop()
        if listener:
            await listener.aclose()

    if not output.is_file() or output.stat().st_size < 10_000:
        raise RuntimeError("Studio produced too little MP3 output to verify the stream.")
    probe = subprocess.run(
        [config.resolve_ffprobe(), "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(output)],
        capture_output=True,
        text=True,
        check=True,
    )
    duration = float(probe.stdout.strip())
    if duration < min(3, args.duration / 2):
        raise RuntimeError(f"Studio stream output is unexpectedly short ({duration:.2f}s).")
    return {
        "output": str(output),
        "durationSeconds": round(duration, 2),
        "sizeBytes": output.stat().st_size,
        "meanvc2Device": runtime_status["activeDevice"],
        "lastChunkRtf": runtime_status["lastRtf"],
        "bufferSilenceFrames": runtime_status["silenceFrames"],
        "convertedFrames": runtime_status["convertedFrames"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Exercise MeanVC2 through Faceless DJ Studio's real live-input and MP3 path.")
    parser.add_argument("--root", type=Path, required=True, help="Pinned MeanVC2 repository/runtime root.")
    parser.add_argument("--python", type=Path, required=True, help="MeanVC2 environment Python executable.")
    parser.add_argument("--target", type=Path, required=True, help="Target speaker reference audio file.")
    parser.add_argument("--source", type=Path, required=True, help="Source audio file used as a looped live input.")
    parser.add_argument("--output", type=Path, required=True, help="MP3 path for the captured Studio stream.")
    parser.add_argument("--duration", type=float, default=8.0, help="Number of seconds to capture.")
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    args = parser.parse_args()
    if args.duration < 3 or args.duration > 120:
        parser.error("--duration must be between 3 and 120 seconds.")
    result = asyncio.run(smoke_test(args))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
