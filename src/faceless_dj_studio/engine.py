from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import secrets
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

import httpx

from .config import StudioConfig
from .credentials import load_directory_token, store_directory_token
from .live_inputs import capture_input_args, validate_network_input_url
from .meanvc2 import MeanVC2Controller
from .source_pipeline import SourcePipeline
from .webrtc import PCM_FRAME_BYTES, WebRtcPublisher

logger = logging.getLogger("faceless_dj_studio")
ALLOWED_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus"}


@dataclass
class StudioTrack:
    id: str
    title: str
    file_name: str
    path: Path
    size_bytes: int
    duration_seconds: float | None = None
    cover_path: Path | None = None
    cover_checked: bool = False


class BroadcastEngine:
    """Persistent MP3 output with replaceable playlist, live, and fallback sources."""

    def __init__(self, config: StudioConfig):
        self.config = config
        self.track_dir = config.storage_dir / "tracks"
        self.track_dir.mkdir(parents=True, exist_ok=True)
        self.tracks: dict[str, StudioTrack] = {}
        self.process: asyncio.subprocess.Process | None = None
        self.source_process: asyncio.subprocess.Process | None = None
        self.track_id: str | None = None
        self.active_source = "idle"
        self.started_at: str | None = None
        self.last_error: str | None = None
        self.listeners: set[asyncio.Queue[bytes | None]] = set()
        self.pcm_listeners: set[asyncio.Queue[bytes | None]] = set()
        self._pcm_pending = bytearray()
        self.recent_chunks: deque[bytes] = deque(maxlen=8)
        self.audio_levels: deque[float] = deque([0.0] * 80, maxlen=80)
        self.pump_task: asyncio.Task | None = None
        self.stderr_task: asyncio.Task | None = None
        self.source_stderr_task: asyncio.Task | None = None
        self.source_task: asyncio.Task | None = None
        self.heartbeat_task: asyncio.Task | None = None
        self.directory: dict[str, str] | None = None
        self._directory_api_base_url: str | None = None
        self._directory_station_id: str | None = None
        self._directory_credential_stored = False
        self._directory_credential_warning: str | None = None
        self._directory_last_error: str | None = None
        self._directory_last_attempt_at: str | None = None
        self._directory_last_success_at: str | None = None
        self._directory_failures = 0
        self._directory_retry_in_seconds: int | None = None
        self._directory_auth_error = False
        self._heartbeat_wakeup = asyncio.Event()
        self._lock = asyncio.Lock()
        self._source_changed = asyncio.Event()
        self._stopping = asyncio.Event()
        self._live_ready: asyncio.Future[None] | None = None
        self._live_input: dict[str, str] | None = None
        self.meanvc2 = MeanVC2Controller(config)
        self.voice_conversion_enabled = False
        self.voice_conversion_reference_id: str | None = None
        self.voice_conversion_device = config.meanvc2_device
        self._input_level = 0.0
        self._track_offset_seconds = 0.0
        self._playlist_index = 0
        self._playlist_exhausted = False
        self._paused = False
        self._spacer_pending_seconds: float | None = None
        self._end_fx_pending = False
        self._failed_tracks: set[str] = set()
        self._standby_failed = False
        self._settings_path = config.storage_dir / "station-settings.json"
        self._source_pipeline = SourcePipeline(self)
        self.webrtc_publisher = WebRtcPublisher(self)
        self.playlist_ids: list[str] = []
        self.repeat_mode = "all"
        self.standby_track_id: str | None = None
        self.spacer_enabled = False
        self.spacer_track_id: str | None = None
        self.spacer_duration_seconds = 8.0
        self.spacer_variability_seconds = 0.0
        self.live_start_fx_track_id: str | None = None
        self.live_start_fx_enabled = True
        self.live_start_fx_seconds = 1.3
        self.live_end_fx_track_id: str | None = None
        self.live_end_fx_enabled = True
        self.live_end_fx_seconds = 1.7
        self._load_tracks()
        self._load_settings()

    def _load_tracks(self, *, require_metadata_for_new_tracks: bool = False) -> None:
        discovered: dict[str, StudioTrack] = {}
        for path in self.track_dir.iterdir():
            if not path.is_file() or path.suffix.lower() not in ALLOWED_EXTENSIONS:
                continue
            track_id = path.stem
            metadata_path = path.with_suffix(path.suffix + ".json")
            metadata = {}
            if metadata_path.is_file():
                try:
                    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    logger.warning("Ignoring invalid track metadata file %s", metadata_path.name)
                    if require_metadata_for_new_tracks and track_id not in self.tracks:
                        continue
            elif require_metadata_for_new_tracks and track_id not in self.tracks:
                # A second local Studio process may be in the middle of writing
                # this upload. add_track writes metadata only after validation.
                continue
            cover_path = self._cover_path(path)
            discovered[track_id] = StudioTrack(
                id=track_id,
                title=str(metadata.get("title") or path.name),
                file_name=str(metadata.get("fileName") or path.name),
                path=path,
                size_bytes=path.stat().st_size,
                duration_seconds=self._read_duration(metadata.get("durationSeconds")),
                cover_path=cover_path if cover_path.is_file() else None,
                cover_checked=bool(metadata.get("coverChecked", False)),
            )
        self.tracks = discovered

    def refresh_track_inventory(self) -> None:
        """Discover completed uploads written by another local Studio process."""
        self._load_tracks(require_metadata_for_new_tracks=True)

    async def refresh_missing_durations(self) -> None:
        semaphore = asyncio.Semaphore(4)

        async def inspect(track: StudioTrack) -> None:
            if not track.path.is_file():
                return
            async with semaphore:
                try:
                    changed = False
                    if track.duration_seconds is None:
                        track.duration_seconds = await self._validate_audio(track.path)
                        changed = True
                    if not track.cover_checked:
                        track.cover_path, track.cover_checked = await self._extract_cover_art(track.path)
                        changed = changed or track.cover_checked
                    if not changed:
                        return
                    metadata_path = track.path.with_suffix(track.path.suffix + ".json")
                    metadata = {}
                    if metadata_path.is_file():
                        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                    metadata.update({
                        "title": track.title,
                        "fileName": track.file_name,
                        "durationSeconds": track.duration_seconds,
                        "coverChecked": track.cover_checked,
                    })
                    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
                except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
                    logger.info("Could not read duration for track %s: %s", track.id, exc)

        await asyncio.gather(*(inspect(track) for track in self.tracks.values()))

    def _load_settings(self) -> None:
        if not self._settings_path.is_file():
            return
        try:
            data = json.loads(self._settings_path.read_text(encoding="utf-8"))
            playlist = data.get("playlistTrackIds", [])
            self.playlist_ids = [track_id for track_id in playlist if track_id in self.tracks]
            self.repeat_mode = data.get("repeatMode") if data.get("repeatMode") in {"all", "one", "off"} else "all"
            standby_id = data.get("standbyTrackId")
            self.standby_track_id = standby_id if standby_id in self.tracks else None
            self.spacer_enabled = bool(data.get("spacerEnabled", False))
            spacer_id = data.get("spacerTrackId")
            self.spacer_track_id = spacer_id if spacer_id in self.tracks else None
            self.spacer_duration_seconds = self._bounded_setting(data.get("spacerDurationSeconds"), 8.0, 0.5, 60.0)
            self.spacer_variability_seconds = self._bounded_setting(data.get("spacerVariabilitySeconds"), 0.0, 0.0, 30.0)
            start_fx_id = data.get("liveStartFxTrackId")
            end_fx_id = data.get("liveEndFxTrackId")
            self.live_start_fx_enabled = bool(data.get("liveStartFxEnabled", True))
            self.live_end_fx_enabled = bool(data.get("liveEndFxEnabled", True))
            self.live_start_fx_track_id = start_fx_id if start_fx_id in self.tracks else None
            self.live_end_fx_track_id = end_fx_id if end_fx_id in self.tracks else None
            self.live_start_fx_seconds = self._bounded_setting(data.get("liveStartFxSeconds"), 1.3, 0.1, 30.0)
            self.live_end_fx_seconds = self._bounded_setting(data.get("liveEndFxSeconds"), 1.7, 0.1, 30.0)
            self.voice_conversion_enabled = bool(data.get("voiceConversionEnabled", False))
            saved_device = data.get("voiceConversionDevice")
            if isinstance(saved_device, str) and saved_device in {"auto", "cpu", "cuda"}:
                self.voice_conversion_device = saved_device
            self.meanvc2.set_device_preference(self.voice_conversion_device)
            reference_id = data.get("voiceConversionReferenceId")
            if isinstance(reference_id, str):
                try:
                    self.meanvc2.reference_path(reference_id)
                    self.voice_conversion_reference_id = reference_id
                except ValueError:
                    self.voice_conversion_enabled = False
            api_base_url = str(data.get("directoryApiBaseUrl") or "").strip().rstrip("/")
            station_id = str(data.get("directoryStationId") or "").strip()
            if api_base_url and station_id:
                self._directory_api_base_url = api_base_url
                self._directory_station_id = station_id
                try:
                    token = load_directory_token(station_id)
                except Exception as exc:
                    token = None
                    self._directory_credential_warning = (
                        "Could not access the OS credential store. Re-enter the publish token in Directory Settings."
                    )
                    logger.warning("Directory credential store unavailable (%s)", type(exc).__name__)
                if token:
                    self.directory = {
                        "apiBaseUrl": api_base_url,
                        "stationId": station_id,
                        "publishToken": token,
                    }
                    self._directory_credential_stored = True
                elif not self._directory_credential_warning:
                    self._directory_credential_warning = (
                        "The saved publish token is unavailable. Re-enter it in Directory Settings."
                    )
            if (
                len(self.playlist_ids) != len(playlist)
                or (standby_id and not self.standby_track_id)
                or (spacer_id and not self.spacer_track_id)
                or (start_fx_id and not self.live_start_fx_track_id)
                or (end_fx_id and not self.live_end_fx_track_id)
            ):
                self._save_settings()
        except (OSError, json.JSONDecodeError, TypeError):
            logger.warning("Ignoring invalid station settings at %s", self._settings_path)

    def _save_settings(self) -> None:
        self.config.storage_dir.mkdir(parents=True, exist_ok=True)
        temporary_path = self._settings_path.with_suffix(".tmp")
        payload = {
            "playlistTrackIds": self.playlist_ids,
            "repeatMode": self.repeat_mode,
            "standbyTrackId": self.standby_track_id,
            "spacerEnabled": self.spacer_enabled,
            "spacerTrackId": self.spacer_track_id,
            "spacerDurationSeconds": self.spacer_duration_seconds,
            "spacerVariabilitySeconds": self.spacer_variability_seconds,
            "liveStartFxTrackId": self.live_start_fx_track_id,
            "liveStartFxEnabled": self.live_start_fx_enabled,
            "liveStartFxSeconds": self.live_start_fx_seconds,
            "liveEndFxTrackId": self.live_end_fx_track_id,
            "liveEndFxEnabled": self.live_end_fx_enabled,
            "liveEndFxSeconds": self.live_end_fx_seconds,
            "voiceConversionEnabled": self.voice_conversion_enabled,
            "voiceConversionReferenceId": self.voice_conversion_reference_id,
            "voiceConversionDevice": self.voice_conversion_device,
            "directoryApiBaseUrl": self._directory_api_base_url,
            "directoryStationId": self._directory_station_id,
        }
        temporary_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary_path.replace(self._settings_path)

    def list_tracks(self) -> list[dict[str, object]]:
        return [
            {
                "id": track.id,
                "title": track.title,
                "fileName": track.file_name,
                "sizeBytes": track.size_bytes,
                "durationSeconds": track.duration_seconds,
                "coverUrl": f"/api/tracks/{track.id}/cover" if track.cover_path and track.cover_path.is_file() else None,
            }
            for track in sorted(self.tracks.values(), key=lambda item: item.title.casefold())
        ]

    def station_settings(self) -> dict[str, object]:
        return {
            "playlistTrackIds": list(self.playlist_ids),
            "repeatMode": self.repeat_mode,
            "standbyTrackId": self.standby_track_id,
            "spacerEnabled": self.spacer_enabled,
            "spacerTrackId": self.spacer_track_id,
            "spacerDurationSeconds": self.spacer_duration_seconds,
            "spacerVariabilitySeconds": self.spacer_variability_seconds,
            "liveStartFxTrackId": self.live_start_fx_track_id,
            "liveStartFxEnabled": self.live_start_fx_enabled,
            "liveStartFxSeconds": self.live_start_fx_seconds,
            "liveEndFxTrackId": self.live_end_fx_track_id,
            "liveEndFxEnabled": self.live_end_fx_enabled,
            "liveEndFxSeconds": self.live_end_fx_seconds,
            "voiceConversionEnabled": self.voice_conversion_enabled,
            "voiceConversionReferenceId": self.voice_conversion_reference_id,
            "voiceConversionDevice": self.voice_conversion_device,
            "voiceReferences": self.meanvc2.list_references(),
        }

    def update_voice_conversion(
        self, enabled: bool, reference_id: str | None, device: str | None = None,
    ) -> dict[str, object]:
        if self.is_active and self._live_input:
            raise RuntimeError("Return to the playlist before changing live voice conversion settings.")
        if enabled:
            if not reference_id:
                raise ValueError("Upload and select a target voice reference first.")
            self.meanvc2.reference_path(reference_id)
        elif reference_id:
            self.meanvc2.reference_path(reference_id)
        if device is not None:
            self.meanvc2.set_device_preference(device)
            self.voice_conversion_device = device
        self.voice_conversion_enabled = enabled
        self.voice_conversion_reference_id = reference_id or None
        self._save_settings()
        return self.voice_conversion_settings()

    def voice_conversion_settings(self) -> dict[str, object]:
        return {
            "enabled": self.voice_conversion_enabled,
            "referenceId": self.voice_conversion_reference_id,
            "device": self.voice_conversion_device,
            "runtime": self.meanvc2.status(),
        }

    def update_station_settings(
        self,
        playlist_track_ids: list[str],
        repeat_mode: str,
        standby_track_id: str | None,
        *,
        spacer_enabled: bool | None = None,
        spacer_track_id: str | None = None,
        spacer_duration_seconds: float | None = None,
        spacer_variability_seconds: float | None = None,
        live_start_fx_track_id: str | None = None,
        live_start_fx_enabled: bool | None = None,
        live_start_fx_seconds: float | None = None,
        live_end_fx_track_id: str | None = None,
        live_end_fx_enabled: bool | None = None,
        live_end_fx_seconds: float | None = None,
    ) -> dict[str, object]:
        if repeat_mode not in {"all", "one", "off"}:
            raise ValueError("Repeat mode must be all, one, or off.")
        if len(playlist_track_ids) > 500:
            raise ValueError("A playlist can contain at most 500 entries.")
        missing = [track_id for track_id in playlist_track_ids if track_id not in self.tracks]
        if missing:
            raise ValueError("One or more playlist tracks no longer exist. Refresh the library and try again.")
        if standby_track_id and standby_track_id not in self.tracks:
            raise ValueError("The selected standby track no longer exists. Refresh the library and try again.")
        for label, track_id in (
            ("spacer", spacer_track_id),
            ("live start effect", live_start_fx_track_id),
            ("live end effect", live_end_fx_track_id),
        ):
            if track_id and track_id not in self.tracks:
                raise ValueError(f"The selected {label} track no longer exists. Refresh the library and try again.")
        if spacer_duration_seconds is not None and not 0.5 <= spacer_duration_seconds <= 60:
            raise ValueError("Spacer duration must be between 0.5 and 60 seconds.")
        if spacer_variability_seconds is not None and not 0 <= spacer_variability_seconds <= 30:
            raise ValueError("Spacer variability must be between 0 and 30 seconds.")
        for label, value in (("Live start effect", live_start_fx_seconds), ("Live end effect", live_end_fx_seconds)):
            if value is not None and not 0.1 <= value <= 30:
                raise ValueError(f"{label} duration must be between 0.1 and 30 seconds.")

        current_track_id = self.track_id if self.active_source == "playlist" else None
        playlist_changed = list(playlist_track_ids) != self.playlist_ids
        repeat_changed = repeat_mode != self.repeat_mode
        standby_changed = standby_track_id != self.standby_track_id
        self.playlist_ids = list(playlist_track_ids)
        self.repeat_mode = repeat_mode
        self.standby_track_id = standby_track_id or None
        if spacer_enabled is not None:
            self.spacer_enabled = spacer_enabled
        self.spacer_track_id = spacer_track_id or None
        if spacer_duration_seconds is not None:
            self.spacer_duration_seconds = spacer_duration_seconds
        if spacer_variability_seconds is not None:
            self.spacer_variability_seconds = spacer_variability_seconds
        self.live_start_fx_track_id = live_start_fx_track_id or None
        if live_start_fx_enabled is not None:
            self.live_start_fx_enabled = live_start_fx_enabled
        if live_start_fx_seconds is not None:
            self.live_start_fx_seconds = live_start_fx_seconds
        self.live_end_fx_track_id = live_end_fx_track_id or None
        if live_end_fx_enabled is not None:
            self.live_end_fx_enabled = live_end_fx_enabled
        if live_end_fx_seconds is not None:
            self.live_end_fx_seconds = live_end_fx_seconds
        if current_track_id and current_track_id in self.playlist_ids:
            self._playlist_index = self.playlist_ids.index(current_track_id)
        else:
            self._playlist_index = min(self._playlist_index, max(0, len(self.playlist_ids) - 1))
        if playlist_changed or not self.playlist_ids:
            self._playlist_exhausted = not self.playlist_ids
        elif repeat_changed and repeat_mode != "off":
            self._playlist_exhausted = False
        self._failed_tracks.clear()
        self._standby_failed = False
        self._save_settings()
        should_switch_source = playlist_changed or (
            self.active_source in {"standby", "silence"}
            and (standby_changed or (repeat_changed and repeat_mode != "off"))
        )
        if self._spacer_pending_seconds is not None and (not self.spacer_enabled or not self.playlist_ids):
            self._spacer_pending_seconds = None
        if self.is_active and not self._live_input and self.active_source == "spacer":
            self._source_changed.set()
        if self.is_active and not self._live_input and should_switch_source:
            self._source_changed.set()
        return self.station_settings()

    async def add_track(self, file_name: str, chunks: AsyncIterator[bytes]) -> dict[str, object]:
        extension = Path(file_name).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            raise ValueError("Choose an MP3, WAV, FLAC, M4A, AAC, Ogg, or Opus audio file.")

        safe_name = re.sub(r"[^A-Za-z0-9._ -]+", "_", Path(file_name).name).strip(" .") or "audio" + extension
        track_id = secrets.token_hex(12)
        path = self.track_dir / f"{track_id}{extension}"
        size = 0
        try:
            with path.open("wb") as output:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > self.config.max_upload_bytes:
                        raise ValueError(f"Audio file exceeds the {self.config.max_upload_bytes // 1024 // 1024} MB upload limit.")
                    output.write(chunk)
            if size == 0:
                raise ValueError("The uploaded file is empty.")
            duration = await self._validate_audio(path)
            cover_path, cover_checked = await self._extract_cover_art(path)
            track = StudioTrack(track_id, Path(safe_name).stem, safe_name, path, size, duration, cover_path, cover_checked)
            path.with_suffix(path.suffix + ".json").write_text(
                json.dumps({
                    "title": track.title,
                    "fileName": track.file_name,
                    "durationSeconds": duration,
                    "coverChecked": cover_checked,
                }), encoding="utf-8"
            )
            self.tracks[track_id] = track
            return {
                "id": track.id,
                "title": track.title,
                "fileName": track.file_name,
                "sizeBytes": size,
                "durationSeconds": duration,
                "coverUrl": f"/api/tracks/{track.id}/cover" if cover_path else None,
            }
        except Exception:
            self.tracks.pop(track_id, None)
            path.unlink(missing_ok=True)
            self._cover_path(path).unlink(missing_ok=True)
            path.with_suffix(path.suffix + ".json").unlink(missing_ok=True)
            raise

    @staticmethod
    def _cover_path(audio_path: Path) -> Path:
        return audio_path.with_name(f"{audio_path.name}.cover.jpg")

    async def _extract_cover_art(self, audio_path: Path) -> tuple[Path | None, bool]:
        cover_path = self._cover_path(audio_path)
        try:
            probe = await asyncio.create_subprocess_exec(
                self.config.resolve_ffprobe(), "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream_disposition=attached_pic", "-of", "json", str(audio_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _ = await asyncio.wait_for(probe.communicate(), timeout=15)
            except asyncio.TimeoutError:
                await self._terminate_process_tree(probe)
                await self._release_process_pipes(probe)
                return None, False
            await self._release_process_pipes(probe)
            if probe.returncode != 0:
                return None, False
            streams = json.loads(stdout.decode("utf-8", errors="replace")).get("streams", [])
            if not any(stream.get("disposition", {}).get("attached_pic") for stream in streams):
                return None, True

            process = await asyncio.create_subprocess_exec(
                self.config.resolve_ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
                "-i", str(audio_path), "-map", "0:v:0", "-frames:v", "1", "-q:v", "3", "-y", str(cover_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
            except asyncio.TimeoutError:
                await self._terminate_process_tree(process)
                await self._release_process_pipes(process)
                return None, True
            await self._release_process_pipes(process)
            if process.returncode == 0 and cover_path.is_file() and cover_path.stat().st_size:
                return cover_path, True
            cover_path.unlink(missing_ok=True)
            logger.info("Could not extract embedded artwork from %s: %s", audio_path.name, stderr.decode("utf-8", errors="replace")[-300:])
            return None, True
        except (OSError, RuntimeError, asyncio.TimeoutError, json.JSONDecodeError) as exc:
            cover_path.unlink(missing_ok=True)
            logger.info("Embedded artwork extraction skipped for %s: %s", audio_path.name, exc)
            return None, False

    async def _validate_audio(self, path: Path) -> float | None:
        process = await asyncio.create_subprocess_exec(
            self.config.resolve_ffprobe(), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=15)
        except asyncio.TimeoutError:
            await self._terminate_process_tree(process)
            await self._release_process_pipes(process)
            raise RuntimeError("Audio validation timed out.")
        await self._release_process_pipes(process)
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise ValueError(f"FFprobe could not read an audio stream. {detail[:300]}")
        try:
            probe = json.loads(stdout)
            if not any(stream.get("codec_type") == "audio" for stream in probe.get("streams", [])):
                raise ValueError("No audio stream was found.")
            duration = float(probe.get("format", {}).get("duration"))
            return duration if duration > 0 else None
        except (ValueError, TypeError, json.JSONDecodeError):
            raise ValueError("FFprobe could not determine a valid audio duration.")

    async def start(self, track_id: str | None = None) -> dict[str, object]:
        async with self._lock:
            if self.is_active:
                raise RuntimeError("A broadcast is already running.")
            if track_id:
                track = self.tracks.get(track_id)
                if not track or not track.path.is_file():
                    raise ValueError("Track not found. Upload it again and retry.")
                if not self.playlist_ids:
                    self.playlist_ids = [track_id]
                    self.repeat_mode = "one"
                    self._playlist_index = 0
                    self._playlist_exhausted = False
                    self._save_settings()
            if not self.playlist_ids and not self.standby_track_id:
                raise ValueError("Add tracks to the playlist or choose standby audio before starting.")
            self._playlist_index = 0
            self._track_offset_seconds = 0.0
            self._playlist_exhausted = not self.playlist_ids
            self._paused = False
            self._spacer_pending_seconds = None
            await self._start_output_locked()
            return self.status()

    async def _start_output_locked(self) -> None:
        if self.is_active:
            return
        self.last_error = None
        self.recent_chunks.clear()
        self.started_at = datetime.now(timezone.utc).isoformat()
        self._stopping = asyncio.Event()
        self._source_changed = asyncio.Event()
        self._playlist_index = min(self._playlist_index, max(0, len(self.playlist_ids) - 1))
        self._playlist_exhausted = not self.playlist_ids
        self._paused = False
        self._spacer_pending_seconds = None
        self._track_offset_seconds = 0.0
        self._failed_tracks.clear()
        self._standby_failed = False
        args = [
            self.config.resolve_ffmpeg(), "-hide_banner", "-loglevel", "warning", "-nostdin",
            "-f", "s16le", "-ar", "44100", "-ac", "2", "-i", "pipe:0",
            "-map", "0:a:0", "-vn", "-c:a", "libmp3lame", "-b:a", self.config.bitrate,
            "-f", "mp3", "pipe:1",
        ]
        logger.info("Starting persistent MP3 encoder bitrate=%s", self.config.bitrate)
        self.process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.sleep(0.2)
        if self.process.returncode is not None:
            failed_process = self.process
            _, stderr = await failed_process.communicate()
            detail = stderr.decode("utf-8", errors="replace")[-600:]
            self.process = None
            self.started_at = None
            await self._release_process_pipes(failed_process)
            raise RuntimeError(f"MP3 encoder exited during startup: {detail}")
        self.active_source = "starting"
        self.pump_task = asyncio.create_task(self._pump_audio(self.process))
        self.stderr_task = asyncio.create_task(self._read_stderr(self.process, "encoder"))
        self.source_task = asyncio.create_task(self._source_pipeline.run())
        if self.directory:
            await self.webrtc_publisher.start()
            self.heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def start_live_device(self, input_id: str) -> dict[str, object]:
        args = capture_input_args(input_id)
        return await self._start_live({"kind": "device", "id": input_id, "args": json.dumps(args), "label": input_id.split(":", 1)[-1]})

    async def start_live_url(self, url: str) -> dict[str, object]:
        safe_url = validate_network_input_url(url)
        return await self._start_live({"kind": "url", "url": safe_url, "args": json.dumps(["-i", safe_url]), "label": "Network live input"})

    async def _start_live(self, live_input: dict[str, str]) -> dict[str, object]:
        loop = asyncio.get_running_loop()
        voice_started = False
        if self.voice_conversion_enabled:
            if not self.voice_conversion_reference_id:
                raise ValueError("Upload and select a target voice reference before starting converted live input.")
            voice_started = not bool(self.meanvc2.process and self.meanvc2.process.returncode is None)
            await self.meanvc2.start(self.voice_conversion_reference_id, self.voice_conversion_device)
        async with self._lock:
            if self.is_active and self._live_input == live_input:
                ready = self._live_ready
                if not ready or ready.done():
                    return self.status()
                duplicate_start = True
            else:
                duplicate_start = False
                self.last_error = None
                self._live_input = live_input
                self._input_level = 0.0
                self._live_ready = loop.create_future()
                ready = self._live_ready
            if not duplicate_start:
                try:
                    if not self.is_active:
                        await self._start_output_locked()
                    else:
                        self._source_changed.set()
                except Exception:
                    self._live_input = None
                    self._live_ready = None
                    if voice_started:
                        await self.meanvc2.stop()
                    raise
        if duplicate_start:
            try:
                await asyncio.wait_for(asyncio.shield(ready), timeout=12)
            except asyncio.TimeoutError as exc:
                raise RuntimeError("Live input did not become ready within 12 seconds. Check the device, permissions, and FFmpeg input backend.") from exc
            return self.status()
        try:
            await asyncio.wait_for(asyncio.shield(ready), timeout=12)
        except asyncio.TimeoutError as exc:
            async with self._lock:
                if self._live_input is live_input:
                    self._live_input = None
                    self.last_error = "Live input did not become ready within 12 seconds. Check the device, permissions, and FFmpeg input backend."
                    self._source_changed.set()
                    await self.meanvc2.stop()
            raise RuntimeError("Live input did not become ready within 12 seconds. Check the device, permissions, and FFmpeg input backend.") from exc
        except Exception:
            raise
        return self.status()

    async def stop_live(self) -> dict[str, object]:
        async with self._lock:
            had_live = bool(self._live_input)
            self._live_input = None
            self._live_ready = None
            self._input_level = 0.0
            self._end_fx_pending = had_live and self.live_end_fx_enabled and bool(self.live_end_fx_track_id)
            if self.is_active:
                self._source_changed.set()
            await self.meanvc2.stop()
        return self.status()

    async def pause_or_resume(self) -> dict[str, object]:
        async with self._lock:
            if not self.is_active:
                raise RuntimeError("Start the station before pausing playback.")
            if self._live_input:
                raise RuntimeError("Return to the playlist before pausing station playback.")
            self._paused = not self._paused
            self._source_changed.set()
        return self.status()

    async def skip_track(self, direction: int) -> dict[str, object]:
        if direction not in {-1, 1}:
            raise ValueError("Direction must be -1 or 1.")
        async with self._lock:
            if not self.is_active or self.active_source not in {"playlist", "paused"} or self._live_input:
                raise RuntimeError("Track navigation is available while the playlist is on air.")
            if not self.playlist_ids:
                raise RuntimeError("The playlist is empty.")
            if direction > 0:
                self._source_pipeline._advance_playlist()
                self.track_id = self.playlist_ids[self._playlist_index] if not self._playlist_exhausted else None
            elif self._track_offset_seconds > 3:
                self._track_offset_seconds = 0
                self.track_id = self.playlist_ids[self._playlist_index]
            else:
                previous = self._playlist_index - 1
                if previous < 0:
                    previous = len(self.playlist_ids) - 1 if self.repeat_mode == "all" else 0
                self._playlist_index = previous
                self._track_offset_seconds = 0
                self.track_id = self.playlist_ids[self._playlist_index]
                self._playlist_exhausted = False
            self._source_changed.set()
        return self.status()

    async def seek(self, position_seconds: float) -> dict[str, object]:
        async with self._lock:
            if not self.is_active or self.active_source not in {"playlist", "paused"} or self._live_input:
                raise RuntimeError("Seeking is available while a playlist track is on air.")
            track = self.tracks.get(self.track_id or "")
            if not track or not track.duration_seconds:
                raise RuntimeError("Track duration is not available for seeking.")
            self._track_offset_seconds = min(max(0.0, position_seconds), track.duration_seconds - 0.1)
            self._source_changed.set()
        return self.status()

    async def stop(self) -> dict[str, object]:
        async with self._lock:
            self._stopping.set()
            self._source_changed.set()
            self._stop_heartbeat()
            await self.webrtc_publisher.stop()
            self._pcm_pending.clear()
            source_process = self.source_process
            output_process = self.process
            self.source_process = None
            self.process = None
            self._live_input = None
            self._paused = False
            self._spacer_pending_seconds = None
            self._end_fx_pending = False
            self._live_ready = None
            await self.meanvc2.stop()
            self.track_id = None
            self.active_source = "idle"
            self.started_at = None
            if source_process:
                await self._terminate_process_tree(source_process)
            if output_process:
                if output_process.stdin and not output_process.stdin.is_closing():
                    output_process.stdin.close()
                await self._terminate_process_tree(output_process)
            tasks = [task for task in (self.source_task, self.pump_task, self.stderr_task, self.source_stderr_task) if task]
            if tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=4)
                except asyncio.TimeoutError:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            self.source_task = self.pump_task = self.stderr_task = None
            self.source_stderr_task = None
            for process in (source_process, output_process):
                if process:
                    await self._release_process_pipes(process)
            for subscriber in tuple(self.listeners):
                self._enqueue(subscriber, None)
            return self.status()

    @staticmethod
    async def _release_process_pipes(process: asyncio.subprocess.Process) -> None:
        transport = getattr(process, "_transport", None)
        if transport:
            transport.close()
            await asyncio.sleep(0)

    @staticmethod
    async def _terminate_process_tree(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        if os.name == "nt":
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(process.pid), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=5)
            except (OSError, asyncio.TimeoutError):
                logger.warning("Could not terminate FFmpeg process tree pid=%s through taskkill", process.pid)
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    async def _pump_audio(self, process: asyncio.subprocess.Process) -> None:
        if not process.stdout:
            return
        try:
            while True:
                chunk = await process.stdout.read(8192)
                if not chunk:
                    break
                self.recent_chunks.append(chunk)
                for subscriber in tuple(self.listeners):
                    self._enqueue(subscriber, chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = f"Audio stream failed: {exc}"
            logger.exception("Audio output reader failed")
        finally:
            await process.wait()
            for subscriber in tuple(self.listeners):
                self._enqueue(subscriber, None)
            if process.returncode not in (None, 0) and self.process is process:
                self.last_error = self.last_error or f"MP3 encoder exited with code {process.returncode}."
                self._stopping.set()
                self._stop_heartbeat()
                asyncio.create_task(self.webrtc_publisher.stop())
                logger.error("MP3 encoder exited with code %s", process.returncode)

    async def _read_stderr(self, process: asyncio.subprocess.Process, label: str) -> None:
        if not process.stderr:
            return
        try:
            while line := await process.stderr.readline():
                logger.warning("ffmpeg %s: %s", label, line.decode("utf-8", errors="replace").rstrip())
        except asyncio.CancelledError:
            raise

    def _enqueue(self, queue: asyncio.Queue[bytes | None], item: bytes | None) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def add_pcm_listener(self, queue: asyncio.Queue[bytes | None]) -> None:
        self.pcm_listeners.add(queue)

    def remove_pcm_listener(self, queue: asyncio.Queue[bytes | None]) -> None:
        self.pcm_listeners.discard(queue)

    def publish_pcm(self, chunk: bytes) -> None:
        if not self.pcm_listeners:
            self._pcm_pending.clear()
            return
        usable = len(chunk) - len(chunk) % 4
        if usable:
            self._pcm_pending.extend(chunk[:usable])
        while len(self._pcm_pending) >= PCM_FRAME_BYTES:
            frame = bytes(self._pcm_pending[:PCM_FRAME_BYTES])
            del self._pcm_pending[:PCM_FRAME_BYTES]
            for queue in tuple(self.pcm_listeners):
                self._enqueue(queue, frame)

    async def stream(self) -> AsyncIterator[bytes]:
        if not self.is_active:
            raise RuntimeError("No broadcast is running.")
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
        self.listeners.add(queue)
        for chunk in self.recent_chunks:
            self._enqueue(queue, chunk)
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                yield chunk
        finally:
            self.listeners.discard(queue)

    def configure_directory(self, api_base_url: str, station_id: str, publish_token: str) -> None:
        base = api_base_url.strip().rstrip("/")
        from urllib.parse import urlparse

        parsed = urlparse(base)
        local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if parsed.scheme != "https" and not (parsed.scheme == "http" and local):
            raise ValueError("Directory API must be HTTPS, or localhost for local development.")
        if not station_id.strip() or not publish_token.startswith("fdj_"):
            raise ValueError("Enter a station ID and its publish token.")
        normalized_station_id = station_id.strip()
        token = publish_token.strip()
        self._directory_api_base_url = base
        self._directory_station_id = normalized_station_id
        self._directory_credential_warning = None
        self._directory_credential_stored = False
        try:
            store_directory_token(normalized_station_id, token)
            self._directory_credential_stored = True
        except Exception as exc:
            self._directory_credential_warning = (
                "Directory is configured for this session, but the OS credential store is unavailable. "
                "The token must be re-entered after Studio restarts."
            )
            logger.warning("Could not persist directory credential (%s)", type(exc).__name__)
        self.directory = {"apiBaseUrl": base, "stationId": normalized_station_id, "publishToken": token}
        self._directory_last_error = None
        self._directory_auth_error = False
        self._directory_failures = 0
        self._directory_retry_in_seconds = None
        self._save_settings()
        self._stop_heartbeat()
        self._heartbeat_wakeup.set()
        if self.is_active:
            asyncio.create_task(self._restart_directory_services())

    async def _restart_directory_services(self) -> None:
        await self.webrtc_publisher.stop()
        if not self.is_active or not self.directory:
            return
        await self.webrtc_publisher.start()
        self.heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    def directory_status(self) -> dict[str, object]:
        if self.directory:
            connection_state = (
                "configured" if not self.is_active else
                "attention" if self._directory_auth_error else
                "retrying" if self._directory_last_error else
                "connected" if self._directory_last_success_at else
                "connecting"
            )
        elif self._directory_station_id:
            connection_state = "credentials_missing"
        else:
            connection_state = "not_configured"
        return {
            "configured": bool(self.directory),
            "apiBaseUrl": self._directory_api_base_url,
            "stationId": self.directory.get("stationId") if self.directory else self._directory_station_id,
            "connectionState": connection_state,
            "credentialStored": self._directory_credential_stored,
            "credentialWarning": self._directory_credential_warning,
            "lastError": self._directory_last_error,
            "lastAttemptAt": self._directory_last_attempt_at,
            "lastSuccessAt": self._directory_last_success_at,
            "consecutiveFailures": self._directory_failures,
            "retryInSeconds": self._directory_retry_in_seconds,
        }

    def _now_playing_title(self) -> str | None:
        track = self.tracks.get(self.track_id or "")
        if track:
            return track.title
        if self.active_source == "live":
            return self._live_input.get("label", "Live input") if self._live_input else "Live input"
        if self.active_source == "silence":
            return "Silence"
        if self.active_source == "spacer":
            return "Audio spacer"
        return None

    async def _heartbeat_loop(self) -> None:
        while self.is_active and self.directory:
            cfg = self.directory
            self._directory_last_attempt_at = datetime.now(timezone.utc).isoformat()
            try:
                async with httpx.AsyncClient(timeout=4) as client:
                    response = await client.post(
                        f"{cfg['apiBaseUrl']}/stations/{cfg['stationId']}/heartbeat",
                        headers={"Authorization": f"Bearer {cfg['publishToken']}"},
                        json={
                            "nowPlaying": {"title": self._now_playing_title()} if self._now_playing_title() else None,
                            "webrtcReady": self.webrtc_publisher.ready,
                        },
                    )
                    if response.status_code in {401, 403}:
                        self._directory_auth_error = True
                        raise RuntimeError(f"Directory rejected the publish token (HTTP {response.status_code}).")
                    response.raise_for_status()
                recovered = self._directory_last_error is not None
                first_success = self._directory_last_success_at is None
                self._directory_last_success_at = datetime.now(timezone.utc).isoformat()
                self._directory_last_error = None
                self._directory_failures = 0
                self._directory_retry_in_seconds = None
                self._directory_auth_error = False
                if recovered:
                    logger.info("Directory heartbeat recovered station_id=%s", cfg["stationId"])
                elif first_success:
                    logger.info("Directory heartbeat connected station_id=%s", cfg["stationId"])
                else:
                    logger.debug("Directory heartbeat succeeded station_id=%s", cfg["stationId"])
            except Exception as exc:
                self._directory_failures += 1
                self._directory_retry_in_seconds = min(15, 2 ** min(self._directory_failures, 4))
                self._directory_last_error = (
                    str(exc) if isinstance(exc, RuntimeError) and "publish token" in str(exc)
                    else f"Directory heartbeat failed: {exc}"
                )
                logger.warning(
                    "Directory heartbeat failed station_id=%s failures=%s retry_seconds=%s error=%s",
                    cfg["stationId"], self._directory_failures, self._directory_retry_in_seconds,
                    self._directory_last_error,
                )
            delay = self._directory_retry_in_seconds or 15
            self._heartbeat_wakeup.clear()
            try:
                await asyncio.wait_for(self._heartbeat_wakeup.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    def _stop_heartbeat(self) -> None:
        if self.heartbeat_task and not self.heartbeat_task.done():
            self.heartbeat_task.cancel()
        self.heartbeat_task = None

    def status(self) -> dict[str, object]:
        track = self.tracks.get(self.track_id or "")
        active = self.is_active
        return {
            "state": "on_air" if active else "idle",
            "track": {"id": track.id, "title": track.title} if track else None,
            "activeSource": self.active_source if active else "idle",
            "nowPlaying": self._now_playing_title() if active else None,
            "queuePosition": self._playlist_index + 1 if self.playlist_ids and not self._playlist_exhausted else None,
            "queueLength": len(self.playlist_ids),
            "repeatMode": self.repeat_mode,
            "paused": self._paused,
            "trackPositionSeconds": round(self._track_offset_seconds, 2),
            "trackDurationSeconds": track.duration_seconds if track else None,
            "spacerEnabled": self.spacer_enabled,
            "spacerTrackId": self.spacer_track_id,
            "spacerDurationSeconds": self.spacer_duration_seconds,
            "spacerVariabilitySeconds": self.spacer_variability_seconds,
            "liveStartFxTrackId": self.live_start_fx_track_id,
            "liveStartFxEnabled": self.live_start_fx_enabled,
            "liveStartFxSeconds": self.live_start_fx_seconds,
            "liveEndFxTrackId": self.live_end_fx_track_id,
            "liveEndFxEnabled": self.live_end_fx_enabled,
            "liveEndFxSeconds": self.live_end_fx_seconds,
            "standbyTrack": (
                {"id": self.standby_track_id, "title": self.tracks[self.standby_track_id].title}
                if self.standby_track_id in self.tracks else None
            ),
            "liveInput": {"kind": self._live_input.get("kind"), "label": self._live_input.get("label")}
            if self._live_input else None,
            "inputLevel": round(self._input_level, 4),
            "audioLevels": [round(level, 4) for level in self.audio_levels],
            "startedAt": self.started_at,
            "listenerCount": len(self.listeners) + len(self.pcm_listeners),
            "webrtc": self.webrtc_publisher.status(),
            "streamUrl": f"http://127.0.0.1:{self.config.port}/stream/live.mp3",
            "bitrate": self.config.bitrate,
            "lastError": self.last_error,
            "voiceConversion": self.voice_conversion_settings(),
            "directory": self.directory_status(),
        }

    @property
    def is_active(self) -> bool:
        return bool(self.process and self.process.returncode is None and self.started_at)

    async def close(self) -> None:
        await self.stop()

    @staticmethod
    def _read_duration(value: object) -> float | None:
        try:
            duration = float(value)
        except (TypeError, ValueError):
            return None
        return duration if duration > 0 else None

    @classmethod
    def _bounded_setting(cls, value: object, default: float, minimum: float, maximum: float) -> float:
        parsed = cls._read_duration(value)
        if parsed is None and minimum == 0:
            try:
                parsed = float(value)
            except (TypeError, ValueError):
                parsed = None
        return min(maximum, max(minimum, parsed if parsed is not None else default))
