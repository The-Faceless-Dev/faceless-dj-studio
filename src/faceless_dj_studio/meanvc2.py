from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import struct
import sys
import time
import uuid
from pathlib import Path
from typing import AsyncIterable

import numpy as np
import soxr

from .config import StudioConfig

logger = logging.getLogger("faceless_dj_studio.meanvc2")
INPUT_RATE = 44_100
MODEL_RATE = 16_000
MODEL_CHUNK_SAMPLES = 2_560
_SAFE_ID = re.compile(r"^[a-f0-9]{32}$")


class MeanVC2Controller:
    """Owns the optional MeanVC2 worker and local target-voice references."""

    def __init__(self, config: StudioConfig):
        self.config = config
        self.reference_dir = config.storage_dir / "voice-references"
        self.reference_dir.mkdir(parents=True, exist_ok=True)
        self.process: asyncio.subprocess.Process | None = None
        self.stderr_task: asyncio.Task | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._process_io_lock = asyncio.Lock()
        self._starting_reference_id: str | None = None
        self.active_reference_id: str | None = None
        self.active_device: str | None = None
        self.device_preference = config.meanvc2_device
        self.last_error: str | None = None
        self.last_rtf: float | None = None
        self.total_input_frames = 0
        self.total_output_frames = 0
        self.silence_frames = 0
        self._input_resampler: soxr.ResampleStream | None = None
        self._output_resampler: soxr.ResampleStream | None = None
        self._input_samples = np.empty(0, dtype=np.float32)
        self._output_samples = np.empty(0, dtype=np.float32)

    @property
    def runtime_root(self) -> Path:
        return self.config.meanvc2_root or self.config.storage_dir / "runtime" / "MeanVC2"

    @property
    def runtime_python(self) -> Path:
        if self.config.meanvc2_python:
            return Path(self.config.meanvc2_python).expanduser()
        binary = "python.exe" if os.name == "nt" else "python"
        return self.runtime_root / "venv" / ("Scripts" if os.name == "nt" else "bin") / binary

    @property
    def worker_script(self) -> Path:
        return Path(__file__).with_name("meanvc2_worker.py")

    def runtime_files(self) -> list[Path]:
        root = self.runtime_root
        return [
            self.runtime_python,
            root / "runtime" / "run_rt.py",
            root / "runtime" / "src" / "speaker.py",
            root / "src" / "config" / "config_40ms_40ms.json",
            root / "preprocess" / "ckpts" / "fastu2pp_80ms.pt",
            root / "preprocess" / "ckpts" / "wavlm_large_cfg.pt",
            root / "preprocess" / "ckpts" / "wavlm_large_finetune.pth",
            root / "ckpts" / "pretrained_models" / "meanvc2_40ms_40ms.safetensors",
            root / "ckpts" / "vocos" / "vocos.pt",
        ]

    def status(self) -> dict[str, object]:
        missing = [str(path) for path in self.runtime_files() if not path.is_file()]
        return {
            "enabled": False,
            "installed": not missing and self.worker_script.is_file(),
            "missingFiles": missing,
            "runtimeRoot": str(self.runtime_root),
            "model": "MeanVC2 40ms + 40ms context",
            "devicePreference": self.device_preference,
            "active": bool(self.process and self.process.returncode is None),
            "activeDevice": self.active_device,
            "activeReferenceId": self.active_reference_id,
            "lastError": self.last_error,
            "lastRtf": round(self.last_rtf, 3) if self.last_rtf is not None else None,
            "inputFrames": self.total_input_frames,
            "convertedFrames": self.total_output_frames,
            "silenceFrames": self.silence_frames,
            "references": self.list_references(),
        }

    def list_references(self) -> list[dict[str, object]]:
        references = []
        for path in sorted(self.reference_dir.iterdir(), key=lambda item: item.name.casefold()):
            if path.suffix.lower() not in {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus"}:
                continue
            references.append({
                "id": path.stem,
                "name": self._read_label(path),
                "sizeBytes": path.stat().st_size,
            })
        return references

    @staticmethod
    def _read_label(path: Path) -> str:
        metadata_path = path.with_suffix(path.suffix + ".json")
        try:
            return str(json.loads(metadata_path.read_text(encoding="utf-8")).get("name") or path.name)
        except (OSError, json.JSONDecodeError, TypeError):
            return path.name

    async def save_reference(self, filename: str, chunks: AsyncIterable[bytes]) -> dict[str, object]:
        suffix = Path(filename).suffix.lower()
        if suffix not in {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus"}:
            raise ValueError("Use a WAV, MP3, FLAC, M4A, AAC, OGG, or OPUS voice reference.")
        reference_id = uuid.uuid4().hex
        target = self.reference_dir / f"{reference_id}{suffix}"
        temporary = target.with_suffix(target.suffix + ".upload")
        size = 0
        try:
            with temporary.open("wb") as output:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.config.max_upload_bytes:
                        raise ValueError("Voice reference exceeds the configured upload limit.")
                    output.write(chunk)
            if not size:
                raise ValueError("The uploaded voice reference is empty.")
            await asyncio.to_thread(self._validate_audio, temporary)
            temporary.replace(target)
            label = Path(filename).name[:180]
            target.with_suffix(target.suffix + ".json").write_text(
                json.dumps({"name": label}, indent=2), encoding="utf-8",
            )
        except Exception:
            temporary.unlink(missing_ok=True)
            target.unlink(missing_ok=True)
            raise
        return {"id": reference_id, "name": label, "sizeBytes": size}

    def _validate_audio(self, path: Path) -> None:
        result = asyncio.run(self._probe_audio(path))
        if not result:
            raise ValueError("FFprobe could not read the voice reference audio.")

    async def _probe_audio(self, path: Path) -> bool:
        process = await asyncio.create_subprocess_exec(
            self.config.resolve_ffprobe(), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_type", "-of", "default=noprint_wrappers=1:nokey=1", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await process.communicate()
        return process.returncode == 0 and stdout.strip() == b"audio"

    def reference_path(self, reference_id: str) -> Path:
        if not _SAFE_ID.fullmatch(reference_id):
            raise ValueError("Choose a valid target voice reference.")
        matches = list(self.reference_dir.glob(f"{reference_id}.*"))
        audio = [path for path in matches if path.suffix.lower() in {".wav", ".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus"}]
        if len(audio) != 1 or not audio[0].is_file():
            raise ValueError("The selected voice reference is missing. Upload it again.")
        return audio[0]

    def delete_reference(self, reference_id: str) -> None:
        if reference_id == self.active_reference_id:
            raise RuntimeError("Stop live input before removing its active target voice.")
        path = self.reference_path(reference_id)
        path.unlink(missing_ok=True)
        path.with_suffix(path.suffix + ".json").unlink(missing_ok=True)

    def set_device_preference(self, device: str) -> None:
        if device not in {"auto", "cpu", "cuda"}:
            raise ValueError("MeanVC2 device must be auto, cpu, or cuda.")
        self.device_preference = device

    async def start(self, reference_id: str, device: str | None = None) -> None:
        async with self._lifecycle_lock:
            if device is not None:
                self.set_device_preference(device)
            await self._start_locked(reference_id)

    async def _start_locked(self, reference_id: str) -> None:
        target = self.reference_path(reference_id)
        if self.process and self.process.returncode is None:
            if self.active_reference_id == reference_id or self._starting_reference_id == reference_id:
                return
        if self.process:
            await self._stop_locked()
        missing = [str(path) for path in self.runtime_files() if not path.is_file()]
        if missing:
            raise RuntimeError("MeanVC2 is not installed. Run tools/setup_meanvc2.py from the Studio project directory first.")
        if not self.worker_script.is_file():
            raise RuntimeError("The MeanVC2 Studio worker script is missing from this installation.")
        self.last_error = None
        self.last_rtf = None
        self.total_input_frames = 0
        self.total_output_frames = 0
        self.silence_frames = 0
        async with self._process_io_lock:
            self._reset_audio_buffers()
            self.process = await asyncio.create_subprocess_exec(
                str(self.runtime_python), str(self.worker_script),
                "--root", str(self.runtime_root), "--target", str(target),
                "--device", self.device_preference,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            process = self.process
            self._starting_reference_id = reference_id
            self.stderr_task = asyncio.create_task(self._read_stderr(process))
        try:
            assert process.stdout
            ready_line = await asyncio.wait_for(process.stdout.readline(), timeout=180)
            if not ready_line:
                raise RuntimeError("MeanVC2 worker exited before reporting ready.")
            ready = json.loads(ready_line.decode("utf-8"))
            if ready.get("type") != "ready":
                raise RuntimeError(str(ready.get("error") or "MeanVC2 worker returned an invalid startup response."))
            self.active_reference_id = reference_id
            self._starting_reference_id = None
            self.active_device = str(ready.get("device") or "unknown")
            logger.info("MeanVC2 ready model=40ms+40ms device=%s reference=%s", self.active_device, reference_id)
        except Exception as exc:
            self.last_error = str(exc)
            await self._stop_locked()
            raise RuntimeError(f"MeanVC2 could not start: {exc}") from exc

    async def process_pcm(self, pcm_stereo_s16le_44100: bytes) -> bytes:
        async with self._process_io_lock:
            process = self.process
            if not process or not process.stdin or not process.stdout or process.returncode is not None:
                raise RuntimeError("MeanVC2 worker is not running.")
            usable_bytes = len(pcm_stereo_s16le_44100) - len(pcm_stereo_s16le_44100) % 4
            samples = np.frombuffer(pcm_stereo_s16le_44100[:usable_bytes], dtype="<i2").astype(np.float32)
            if samples.size:
                mono = samples.reshape(-1, 2).mean(axis=1) / 32768.0
                assert self._input_resampler and self._output_resampler
                converted = self._input_resampler.resample_chunk(mono)
                self._input_samples = np.concatenate((self._input_samples, converted))
                while self._input_samples.size >= MODEL_CHUNK_SAMPLES:
                    model_chunk = self._input_samples[:MODEL_CHUNK_SAMPLES]
                    self._input_samples = self._input_samples[MODEL_CHUNK_SAMPLES:]
                    payload = model_chunk.astype("<f4", copy=False).tobytes()
                    started_at = time.perf_counter()
                    process.stdin.write(struct.pack("<I", len(payload)))
                    process.stdin.write(payload)
                    await process.stdin.drain()
                    size_header = await asyncio.wait_for(process.stdout.readexactly(4), timeout=8)
                    self.last_rtf = (time.perf_counter() - started_at) / (MODEL_CHUNK_SAMPLES / MODEL_RATE)
                    output_count = struct.unpack("<I", size_header)[0]
                    if output_count > MODEL_RATE * 2:
                        raise RuntimeError(f"MeanVC2 returned an invalid output chunk ({output_count} samples).")
                    if output_count:
                        output_bytes = await asyncio.wait_for(
                            process.stdout.readexactly(output_count * 4), timeout=8,
                        )
                        output = np.frombuffer(output_bytes, dtype="<f4").copy()
                        resampled = self._output_resampler.resample_chunk(output)
                        self._output_samples = np.concatenate((self._output_samples, resampled))
                        self.total_output_frames += resampled.size
            expected_frames = usable_bytes // 4
            self.total_input_frames += expected_frames
            output_mono = np.zeros(expected_frames, dtype=np.float32)
            copied = min(expected_frames, self._output_samples.size)
            if copied:
                output_mono[:copied] = self._output_samples[:copied]
                self._output_samples = self._output_samples[copied:]
            self.silence_frames += expected_frames - copied
            output_mono = np.clip(output_mono, -1.0, 1.0)
            output_stereo = np.repeat(output_mono[:, None], 2, axis=1)
            converted_pcm = (output_stereo * 32767.0).astype("<i2").tobytes()
            return converted_pcm + bytes(len(pcm_stereo_s16le_44100) - len(converted_pcm))

    def _reset_audio_buffers(self) -> None:
        self._input_resampler = soxr.ResampleStream(INPUT_RATE, MODEL_RATE, 1, dtype="float32")
        self._output_resampler = soxr.ResampleStream(MODEL_RATE, INPUT_RATE, 1, dtype="float32")
        self._input_samples = np.empty(0, dtype=np.float32)
        self._output_samples = np.empty(0, dtype=np.float32)

    async def _read_stderr(self, process: asyncio.subprocess.Process) -> None:
        if not process.stderr:
            return
        while line := await process.stderr.readline():
            logger.info("MeanVC2: %s", line.decode("utf-8", errors="replace").rstrip())

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        async with self._process_io_lock:
            process = self.process
            self.process = None
            self._starting_reference_id = None
            self.active_reference_id = None
            self.active_device = None
            self._reset_audio_buffers()
        if process and process.returncode is None:
            if process.stdin and not process.stdin.is_closing():
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
        if self.stderr_task:
            try:
                await asyncio.wait_for(self.stderr_task, timeout=1)
            except asyncio.TimeoutError:
                self.stderr_task.cancel()
                await asyncio.gather(self.stderr_task, return_exceptions=True)
            self.stderr_task = None
