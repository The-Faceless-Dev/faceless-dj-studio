from __future__ import annotations

import asyncio
import array
import json
import logging
import math
import random
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine import BroadcastEngine, StudioTrack

logger = logging.getLogger("faceless_dj_studio")
PCM_BYTES_PER_SECOND = 44_100 * 2 * 2


class SourcePipeline:
    """Select, decode, and switch station sources into the persistent encoder."""

    def __init__(self, engine: BroadcastEngine):
        self.engine = engine

    async def run(self) -> None:
        engine = self.engine
        while engine.is_active and not engine._stopping.is_set():
            if engine._paused:
                source_kind, track = "paused", None
            elif engine._live_input:
                source_kind, track = "live", None
            elif engine._spacer_pending_seconds is not None:
                source_kind = "spacer"
                track = engine.tracks.get(engine.spacer_track_id or "")
            elif not engine._playlist_exhausted and engine.playlist_ids:
                source_kind = "playlist"
                track = self._current_playlist_track()
                if track is None:
                    engine._playlist_exhausted = True
                    continue
            elif engine.standby_track_id and engine.standby_track_id in engine.tracks and not engine._standby_failed:
                source_kind, track = "standby", engine.tracks[engine.standby_track_id]
            else:
                source_kind, track = "silence", None

            engine._source_changed.clear()
            if source_kind in {"silence", "paused"}:
                if source_kind == "silence":
                    engine.track_id = None
                engine.active_source = source_kind
                await self._feed_silence()
                continue
            if source_kind == "spacer" and track is None:
                engine.active_source = "spacer"
                await self._feed_spacer_silence(engine._spacer_pending_seconds or engine.spacer_duration_seconds)
                engine._spacer_pending_seconds = None
                continue

            try:
                decoder = await self._spawn_decoder(source_kind, track)
            except Exception as exc:
                await self._source_failed(source_kind, track, str(exc))
                continue

            engine.source_process = decoder
            try:
                await asyncio.sleep(0.25)
                if decoder.returncode is not None:
                    _, stderr = await decoder.communicate()
                    detail = stderr.decode("utf-8", errors="replace").strip()[-700:]
                    await self._source_failed(source_kind, track, detail or f"FFmpeg exited with code {decoder.returncode}.")
                    continue
                engine.source_stderr_task = asyncio.create_task(engine._read_stderr(decoder, source_kind))
                engine.active_source = source_kind
                engine.last_error = None
                if source_kind != "spacer":
                    engine.track_id = track.id if track else None
                if source_kind in {"playlist", "standby"} and engine._end_fx_pending:
                    engine._end_fx_pending = False
                if source_kind == "live" and engine._live_ready and not engine._live_ready.done():
                    engine._live_ready.set_result(None)
                outcome = await self._consume_source(decoder, source_kind)
                if outcome == "eof" or (outcome == "elapsed" and source_kind == "spacer"):
                    if source_kind == "playlist":
                        self._advance_playlist()
                    elif source_kind == "standby":
                        engine._track_offset_seconds = 0
                    elif source_kind == "spacer":
                        engine._spacer_pending_seconds = None
                elif outcome == "failed":
                    await self._source_failed(source_kind, track, f"FFmpeg exited with code {decoder.returncode}.")
            finally:
                if engine.source_process is decoder:
                    engine.source_process = None
                if decoder.returncode is None:
                    await engine._terminate_process_tree(decoder)
                await engine._release_process_pipes(decoder)
                if engine.source_stderr_task:
                    try:
                        await asyncio.wait_for(engine.source_stderr_task, timeout=1)
                    except asyncio.TimeoutError:
                        engine.source_stderr_task.cancel()
                        await asyncio.gather(engine.source_stderr_task, return_exceptions=True)
                    engine.source_stderr_task = None

    def _current_playlist_track(self) -> StudioTrack | None:
        engine = self.engine
        if not engine.playlist_ids:
            return None
        for _ in range(len(engine.playlist_ids)):
            engine._playlist_index %= len(engine.playlist_ids)
            track_id = engine.playlist_ids[engine._playlist_index]
            track = engine.tracks.get(track_id)
            if track and track.path.is_file() and track_id not in engine._failed_tracks:
                return track
            engine.track_id = track_id
            engine._failed_tracks.add(track_id)
            self._advance_playlist(failed=True)
            if engine._playlist_exhausted:
                return None
        engine._playlist_exhausted = True
        return None

    def _advance_playlist(self, failed: bool = False) -> None:
        engine = self.engine
        if not engine.playlist_ids:
            engine._playlist_exhausted = True
            return
        was_exhausted = engine._playlist_exhausted
        if failed and engine.track_id:
            engine._failed_tracks.add(engine.track_id)
        if engine.repeat_mode == "one" and not failed:
            pass
        elif engine.repeat_mode == "all":
            candidates = [
                index for index, track_id in enumerate(engine.playlist_ids)
                if track_id not in engine._failed_tracks
            ]
            if not candidates:
                engine._playlist_exhausted = True
            else:
                after = engine._playlist_index + 1
                engine._playlist_index = next((index for index in candidates if index >= after), candidates[0])
        elif engine._playlist_index + 1 < len(engine.playlist_ids):
            engine._playlist_index += 1
        else:
            engine._playlist_exhausted = True
        engine._track_offset_seconds = 0
        engine.track_id = None
        if not failed and not was_exhausted and not engine._playlist_exhausted and engine.spacer_enabled:
            variability = min(engine.spacer_variability_seconds, engine.spacer_duration_seconds - 0.5)
            engine._spacer_pending_seconds = max(
                0.5,
                engine.spacer_duration_seconds + random.uniform(-variability, variability),
            )

    async def _spawn_decoder(self, source_kind: str, track: StudioTrack | None) -> asyncio.subprocess.Process:
        engine = self.engine
        args = [engine.config.resolve_ffmpeg(), "-hide_banner", "-loglevel", "warning", "-nostdin", "-thread_queue_size", "512"]
        if source_kind == "spacer":
            if not track or not track.path.is_file():
                raise RuntimeError("The selected spacer audio file is missing.")
            args.extend(["-stream_loop", "-1", "-re", "-i", str(track.path)])
        elif source_kind in {"playlist", "standby"}:
            if not track or not track.path.is_file():
                raise RuntimeError("The selected audio file is missing.")
            if source_kind == "standby":
                args.extend(["-stream_loop", "-1"])
            args.append("-re")
            if source_kind == "playlist" and engine._track_offset_seconds > 0.2:
                args.extend(["-ss", f"{engine._track_offset_seconds:.3f}"])
            args.extend(["-i", str(track.path)])
        elif source_kind == "live":
            if not engine._live_input:
                raise RuntimeError("No live input is selected.")
            args.extend(json.loads(engine._live_input["args"]))

        fx_track_id = engine.live_start_fx_track_id if source_kind == "live" and engine.live_start_fx_enabled else None
        fx_duration = engine.live_start_fx_seconds if source_kind == "live" else None
        if source_kind in {"playlist", "standby"} and engine._end_fx_pending:
            fx_track_id = engine.live_end_fx_track_id if engine.live_end_fx_enabled else None
            fx_duration = engine.live_end_fx_seconds
        fx_track = engine.tracks.get(fx_track_id or "")
        use_effect = bool(fx_track and fx_track.path.is_file() and fx_duration)
        if use_effect:
            args.extend(["-i", str(fx_track.path)])
            args.extend([
                "-filter_complex",
                "[0:a]aformat=sample_rates=44100:channel_layouts=stereo[main];"
                f"[1:a]atrim=duration={fx_duration:.3f},asetpts=PTS-STARTPTS,volume=0.42,"
                "aformat=sample_rates=44100:channel_layouts=stereo[effect];"
                "[main][effect]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
                "alimiter=limit=0.95[mixed]",
                "-map", "[mixed]",
            ])
        else:
            args.extend(["-map", "0:a:0"])
        args.extend([
            "-vn", "-ac", "2", "-ar", "44100",
            "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
        ])
        logger.info("Starting audio source decoder source=%s track_id=%s", source_kind, track.id if track else None)
        return await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _consume_source(self, decoder: asyncio.subprocess.Process, source_kind: str) -> str:
        engine = self.engine
        if not decoder.stdout or not engine.process or not engine.process.stdin:
            return "failed"
        spacer_deadline = (
            time.monotonic() + engine._spacer_pending_seconds
            if source_kind == "spacer" and engine._spacer_pending_seconds is not None
            else None
        )
        while not engine._stopping.is_set():
            read_task = asyncio.create_task(decoder.stdout.read(8192))
            change_task = asyncio.create_task(engine._source_changed.wait())
            stop_task = asyncio.create_task(engine._stopping.wait())
            timeout = max(0, spacer_deadline - time.monotonic()) if spacer_deadline is not None else None
            done, pending = await asyncio.wait(
                {read_task, change_task, stop_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if not done and spacer_deadline is not None:
                return "elapsed"
            if stop_task in done and stop_task.result():
                return "stopped"
            if change_task in done and change_task.result():
                return "changed"
            chunk = read_task.result()
            if not chunk:
                await decoder.wait()
                return "eof" if decoder.returncode == 0 else "failed"
            if source_kind == "playlist":
                engine._track_offset_seconds += len(chunk) / PCM_BYTES_PER_SECOND
            samples = array.array("h")
            samples.frombytes(chunk[: len(chunk) - len(chunk) % 2])
            if sys.byteorder != "little":
                samples.byteswap()
            level = min(
                1.0,
                math.sqrt(sum(sample * sample for sample in samples) / len(samples)) / 32768,
            ) if samples else 0.0
            engine.audio_levels.append(level)
            engine._input_level = level if source_kind == "live" else 0.0
            output_chunk = chunk
            if (
                source_kind == "live"
                and engine.voice_conversion_enabled
                and engine.meanvc2.process
                and engine.meanvc2.process.returncode is None
            ):
                try:
                    output_chunk = await engine.meanvc2.process_pcm(chunk)
                except Exception as exc:
                    logger.exception("MeanVC2 failed during live conversion; bypassing to raw live audio")
                    engine.meanvc2.last_error = str(exc)
                    engine.last_error = f"Voice conversion stopped; live audio is continuing without conversion: {exc}"
                    await engine.meanvc2.stop()
            try:
                engine.publish_pcm(output_chunk)
                engine.process.stdin.write(output_chunk)
                await engine.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                engine.last_error = "MP3 encoder input closed unexpectedly."
                engine._stopping.set()
                return "failed"
        return "stopped"

    async def _feed_silence(self) -> None:
        engine = self.engine
        if not engine.process or not engine.process.stdin:
            return
        chunk = bytes(8192)
        delay = len(chunk) / PCM_BYTES_PER_SECOND
        while not engine._stopping.is_set() and not engine._source_changed.is_set():
            engine.audio_levels.append(0.0)
            try:
                engine.publish_pcm(chunk)
                engine.process.stdin.write(chunk)
                await engine.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                engine._stopping.set()
                return
            try:
                await asyncio.wait_for(engine._source_changed.wait(), timeout=delay)
            except asyncio.TimeoutError:
                continue

    async def _feed_spacer_silence(self, duration_seconds: float) -> None:
        engine = self.engine
        if not engine.process or not engine.process.stdin:
            return
        chunk = bytes(8192)
        chunk_duration = len(chunk) / PCM_BYTES_PER_SECOND
        deadline = time.monotonic() + max(0.0, duration_seconds)
        while not engine._stopping.is_set() and not engine._source_changed.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            interval = min(chunk_duration, remaining)
            size = max(4, int(len(chunk) * interval / chunk_duration))
            size -= size % 4
            try:
                engine.publish_pcm(chunk[:size])
                engine.process.stdin.write(chunk[:size])
                await engine.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                engine._stopping.set()
                return
            engine.audio_levels.append(0.0)
            try:
                await asyncio.wait_for(engine._source_changed.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _source_failed(self, source_kind: str, track: StudioTrack | None, detail: str) -> None:
        engine = self.engine
        message = f"{source_kind.title()} source failed: {detail[:500]}"
        engine.last_error = message
        logger.error("%s", message)
        if source_kind == "live":
            if engine._live_ready and not engine._live_ready.done():
                engine._live_ready.set_exception(RuntimeError(message))
            engine._live_input = None
            engine._input_level = 0.0
        elif source_kind == "spacer":
            engine._spacer_pending_seconds = None
        elif source_kind == "playlist":
            if track:
                engine.track_id = track.id
                engine._failed_tracks.add(track.id)
            self._advance_playlist(failed=True)
        elif source_kind == "standby":
            engine._standby_failed = True
        engine.track_id = None
        engine.active_source = "switching"
