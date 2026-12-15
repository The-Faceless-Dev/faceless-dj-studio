from __future__ import annotations

import asyncio
import json
import shutil
import struct
import subprocess
from pathlib import Path
from types import MethodType

import pytest
from fastapi.testclient import TestClient

import faceless_dj_studio.engine as engine_module
from faceless_dj_studio.config import StudioConfig
from faceless_dj_studio.engine import BroadcastEngine
from faceless_dj_studio.engine import StudioTrack
from faceless_dj_studio.app import create_app
from faceless_dj_studio.meanvc2 import MeanVC2Controller
from faceless_dj_studio.live_inputs import capture_input_args, validate_network_input_url


def test_studio_only_binds_to_loopback(monkeypatch):
    monkeypatch.setenv("FACELESS_DJ_HOST", "0.0.0.0")
    with pytest.raises(ValueError, match="loopback"):
        StudioConfig.from_env()


def test_studio_rejects_unsupported_bitrate(monkeypatch):
    monkeypatch.setenv("FACELESS_DJ_HOST", "127.0.0.1")
    monkeypatch.setenv("FACELESS_DJ_BITRATE", "320k")
    with pytest.raises(ValueError, match="FACELESS_DJ_BITRATE"):
        StudioConfig.from_env()


def test_station_settings_persist_playlist_repeat_and_standby(tmp_path: Path):
    storage = tmp_path / "studio"
    track_dir = storage / "tracks"
    track_dir.mkdir(parents=True)
    first_path = track_dir / "first.mp3"
    second_path = track_dir / "second.mp3"
    first_path.write_bytes(b"first")
    second_path.write_bytes(b"second")
    (track_dir / "first.mp3.json").write_text(json.dumps({"title": "First"}), encoding="utf-8")
    (track_dir / "second.mp3.json").write_text(json.dumps({"title": "Second"}), encoding="utf-8")
    engine = BroadcastEngine(StudioConfig(storage_dir=storage))

    saved = engine.update_station_settings(["first", "second", "first"], "off", "second")
    assert saved["playlistTrackIds"] == ["first", "second", "first"]
    assert saved["repeatMode"] == "off"
    assert saved["standbyTrackId"] == "second"
    assert saved["spacerEnabled"] is False
    assert saved["spacerDurationSeconds"] == 8.0

    restored = BroadcastEngine(StudioConfig(storage_dir=storage))
    assert restored.station_settings() == saved


def test_directory_identity_persists_without_token_and_restores_from_credential_store(tmp_path: Path, monkeypatch):
    storage = tmp_path / "studio"
    credentials = {}
    monkeypatch.setattr(engine_module, "store_directory_token", lambda station_id, token: credentials.__setitem__(station_id, token))
    monkeypatch.setattr(engine_module, "load_directory_token", lambda station_id: credentials.get(station_id))
    engine = BroadcastEngine(StudioConfig(storage_dir=storage))

    engine.configure_directory("https://example.test/api/dj/v1", "station-123", "fdj_private-token")
    settings_json = (storage / "station-settings.json").read_text(encoding="utf-8")
    assert "station-123" in settings_json
    assert "fdj_private-token" not in settings_json

    restored = BroadcastEngine(StudioConfig(storage_dir=storage))
    assert restored.directory == {
        "apiBaseUrl": "https://example.test/api/dj/v1",
        "stationId": "station-123",
        "publishToken": "fdj_private-token",
    }
    assert restored.directory_status()["credentialStored"] is True
    assert restored.directory_status()["connectionState"] == "configured"


def test_directory_status_explains_missing_saved_credential(tmp_path: Path, monkeypatch):
    storage = tmp_path / "studio"
    monkeypatch.setattr(engine_module, "store_directory_token", lambda station_id, token: None)
    monkeypatch.setattr(engine_module, "load_directory_token", lambda station_id: None)
    BroadcastEngine(StudioConfig(storage_dir=storage)).configure_directory(
        "https://example.test/api/dj/v1", "station-123", "fdj_private-token",
    )

    restored = BroadcastEngine(StudioConfig(storage_dir=storage))
    status = restored.directory_status()
    assert status["configured"] is False
    assert status["connectionState"] == "credentials_missing"
    assert "Re-enter" in status["credentialWarning"]


def test_directory_api_reports_health_without_returning_publish_token(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(engine_module, "store_directory_token", lambda station_id, token: None)
    app = create_app(StudioConfig(storage_dir=tmp_path / "studio"))

    with TestClient(app) as client:
        response = client.post("/api/directory", json={
            "api_base_url": "https://example.test/api/dj/v1",
            "station_id": "station-123",
            "publish_token": "fdj_private-token",
        })

    assert response.status_code == 200
    assert response.json()["connectionState"] == "configured"
    assert response.json()["credentialStored"] is True
    assert "fdj_private-token" not in response.text


def test_directory_heartbeat_recovers_and_clears_transient_error(tmp_path: Path, monkeypatch):
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    engine.directory = {
        "apiBaseUrl": "https://example.test/api/dj/v1",
        "stationId": "station-123",
        "publishToken": "fdj_private-token",
    }
    engine.started_at = "2026-12-11T12:00:00+00:00"

    class RunningProcess:
        returncode = None

    class Response:
        status_code = 204

        @staticmethod
        def raise_for_status():
            return None

    first_failure = asyncio.Event()
    recovered = asyncio.Event()
    attempts = 0

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                first_failure.set()
                raise engine_module.httpx.ConnectError("temporary disconnect")
            recovered.set()
            return Response()

    monkeypatch.setattr(engine_module.httpx, "AsyncClient", FakeClient)
    engine.process = RunningProcess()

    async def exercise():
        task = asyncio.create_task(engine._heartbeat_loop())
        try:
            await asyncio.wait_for(first_failure.wait(), timeout=1)
            for _ in range(100):
                if engine.directory_status()["consecutiveFailures"]:
                    break
                await asyncio.sleep(0.005)
            assert engine.directory_status()["connectionState"] == "retrying"
            engine._heartbeat_wakeup.set()
            await asyncio.wait_for(recovered.wait(), timeout=1)
            for _ in range(100):
                if engine.directory_status()["connectionState"] == "connected":
                    break
                await asyncio.sleep(0.005)
            status = engine.directory_status()
            assert status["connectionState"] == "connected"
            assert status["lastError"] is None
            assert status["consecutiveFailures"] == 0
            assert status["lastSuccessAt"]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(exercise())


def test_station_settings_persist_spacers_and_live_effects(tmp_path: Path):
    storage = tmp_path / "studio"
    track_dir = storage / "tracks"
    track_dir.mkdir(parents=True)
    for track_id in ("music", "stinger"):
        path = track_dir / f"{track_id}.mp3"
        path.write_bytes(b"audio")
        path.with_suffix(path.suffix + ".json").write_text(json.dumps({"title": track_id}), encoding="utf-8")
    engine = BroadcastEngine(StudioConfig(storage_dir=storage))

    saved = engine.update_station_settings(
        ["music"], "all", None,
        spacer_enabled=True, spacer_track_id="stinger", spacer_duration_seconds=7.5,
        spacer_variability_seconds=2, live_start_fx_track_id="stinger", live_start_fx_enabled=False,
        live_start_fx_seconds=1.2, live_end_fx_track_id="music", live_end_fx_enabled=True,
        live_end_fx_seconds=2.4,
    )
    restored = BroadcastEngine(StudioConfig(storage_dir=storage))
    assert restored.station_settings() == saved
    assert restored.spacer_enabled and restored.spacer_track_id == "stinger"
    assert restored.live_start_fx_enabled is False
    assert restored.live_end_fx_track_id == "music"


def test_transport_controls_seek_pause_and_navigate(tmp_path: Path):
    class RunningProcess:
        returncode = None

    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    engine.tracks = {
        key: StudioTrack(key, key, f"{key}.mp3", tmp_path / f"{key}.mp3", 10, 12.0)
        for key in ("a", "b")
    }
    engine.playlist_ids = ["a", "b"]
    engine.track_id = "a"
    engine.started_at = "2026-12-05T12:00:00+00:00"
    engine.active_source = "playlist"
    engine.process = RunningProcess()
    engine._track_offset_seconds = 4

    async def exercise():
        paused = await engine.pause_or_resume()
        assert paused["paused"] is True
        resumed = await engine.pause_or_resume()
        assert resumed["paused"] is False
        seeked = await engine.seek(11.5)
        assert seeked["trackPositionSeconds"] == pytest.approx(11.5)
        previous = await engine.skip_track(-1)
        assert previous["trackPositionSeconds"] == 0
        assert previous["queuePosition"] == 1
        following = await engine.skip_track(1)
        assert following["queuePosition"] == 2

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_spacer_runs_between_tracks_without_affecting_queue_order(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    sources = []
    for name, frequency in (("one", 440), ("two", 660), ("spacer", 880)):
        source = tmp_path / f"{name}.wav"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=0.55", "-ac", "2", "-ar", "44100", "-y", str(source)],
            check=True, timeout=20,
        )
        sources.append(source)
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))

    async def exercise():
        ids = []
        for source in sources:
            async def chunks(path=source):
                yield path.read_bytes()
            ids.append((await engine.add_track(source.name, chunks()))["id"])
        engine.update_station_settings(
            ids[:2], "off", None, spacer_enabled=True, spacer_track_id=ids[2],
            spacer_duration_seconds=0.55, spacer_variability_seconds=0,
        )
        await engine.start()
        listener = engine.stream()
        await asyncio.wait_for(listener.__anext__(), timeout=4)
        for _ in range(80):
            if engine.active_source == "spacer":
                break
            await asyncio.sleep(0.05)
        assert engine.active_source == "spacer"
        assert engine._playlist_index == 1
        for _ in range(80):
            if engine.active_source == "playlist" and engine.track_id == ids[1]:
                break
            await asyncio.sleep(0.05)
        assert engine.active_source == "playlist"
        assert engine.track_id == ids[1]
        await engine.stop()
        await listener.aclose()

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_silent_spacer_finishes_and_returns_to_playlist(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    sources = []
    for name, frequency, duration in (("one", 440, 3.0), ("two", 660, 3.0)):
        source = tmp_path / f"{name}.wav"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration={duration}", "-ac", "2", "-ar", "44100", "-y", str(source)],
            check=True, timeout=20,
        )
        sources.append(source)
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))

    async def exercise():
        listener = None
        try:
            track_ids = []
            for source in sources:
                async def chunks(path=source):
                    yield path.read_bytes()
                track_ids.append((await engine.add_track(source.name, chunks()))["id"])
            engine.update_station_settings(
                track_ids, "off", None, spacer_enabled=True, spacer_duration_seconds=0.55,
                spacer_variability_seconds=0,
            )
            await engine.start()
            listener = engine.stream()
            for _ in range(80):
                if engine.active_source == "spacer":
                    break
                await asyncio.sleep(0.05)
            assert engine.active_source == "spacer"
            assert engine.audio_levels[-1] == 0
            assert await asyncio.wait_for(listener.__anext__(), timeout=4)
            for _ in range(80):
                if engine.active_source == "playlist" and engine.track_id == track_ids[1]:
                    break
                await asyncio.sleep(0.05)
            assert engine.active_source == "playlist"
            assert engine.track_id == track_ids[1]
        finally:
            await engine.stop()
            if listener:
                await listener.aclose()

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_live_start_and_return_fx_mix_valid_ffmpeg_audio(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    effect = tmp_path / "effect.wav"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=880:duration=1", "-ac", "2", "-ar", "44100", "-y", str(effect)],
        check=True, timeout=20,
    )
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    engine.tracks["effect"] = StudioTrack("effect", "Effect", "effect.wav", effect, effect.stat().st_size, 1.0)
    engine.live_start_fx_track_id = "effect"
    engine.live_end_fx_track_id = "effect"
    engine._live_input = {"args": json.dumps(["-f", "lavfi", "-i", "sine=frequency=440:duration=0.3"])}

    async def exercise():
        decoder = await engine._source_pipeline._spawn_decoder("live", None)
        stdout, stderr = await asyncio.wait_for(decoder.communicate(), timeout=10)
        assert decoder.returncode == 0, stderr.decode("utf-8", errors="replace")
        assert stdout
        engine._live_input = None
        engine._end_fx_pending = True
        decoder = await engine._source_pipeline._spawn_decoder("playlist", engine.tracks["effect"])
        stdout, stderr = await asyncio.wait_for(decoder.communicate(), timeout=10)
        assert decoder.returncode == 0, stderr.decode("utf-8", errors="replace")
        assert stdout

    asyncio.run(exercise())


def test_playlist_repeat_modes_advance_deterministically(tmp_path: Path):
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    engine.tracks = {
        key: StudioTrack(key, key, f"{key}.mp3", tmp_path / f"{key}.mp3", 1)
        for key in ("a", "b")
    }
    engine.playlist_ids = ["a", "b"]

    engine.repeat_mode = "all"
    engine._playlist_index = 0
    engine.track_id = "a"
    engine._source_pipeline._advance_playlist()
    assert engine._playlist_index == 1 and not engine._playlist_exhausted
    engine.track_id = "b"
    engine._source_pipeline._advance_playlist()
    assert engine._playlist_index == 0 and not engine._playlist_exhausted

    engine.repeat_mode = "one"
    engine._playlist_index = 1
    engine.track_id = "b"
    engine._source_pipeline._advance_playlist()
    assert engine._playlist_index == 1 and not engine._playlist_exhausted

    engine.repeat_mode = "off"
    engine._playlist_index = 0
    engine.track_id = "a"
    engine._source_pipeline._advance_playlist()
    assert engine._playlist_index == 1 and not engine._playlist_exhausted
    engine.track_id = "b"
    engine._source_pipeline._advance_playlist()
    assert engine._playlist_exhausted


def test_live_input_validation():
    assert capture_input_args("pulse:default") == ["-f", "pulse", "-i", "default"]
    assert capture_input_args("dshow:Microphone (USB)") == ["-f", "dshow", "-i", "audio=Microphone (USB)"]
    assert validate_network_input_url("https://radio.example/live.mp3") == "https://radio.example/live.mp3"
    with pytest.raises(ValueError, match="hostname"):
        validate_network_input_url("https:///live.mp3")
    with pytest.raises(ValueError, match="must use"):
        validate_network_input_url("file:///tmp/audio.wav")


def test_station_control_api_persists_queue_and_reports_empty_capture_list(tmp_path: Path, monkeypatch):
    from faceless_dj_studio import app as studio_app

    async def no_inputs(_config):
        return {"inputs": [], "message": "No capture devices found."}

    monkeypatch.setattr(studio_app, "enumerate_live_inputs", no_inputs)
    app = create_app(StudioConfig(storage_dir=tmp_path / "studio"))
    client = TestClient(app)
    initial_settings = client.get("/api/station/settings").json()
    assert initial_settings["playlistTrackIds"] == []
    assert initial_settings["repeatMode"] == "all"
    assert initial_settings["standbyTrackId"] is None
    assert client.get("/api/live/inputs").json()["message"] == "No capture devices found."
    response = client.put("/api/station/settings", json={
        "playlist_track_ids": [], "repeat_mode": "off", "standby_track_id": None,
    })
    assert response.status_code == 200
    assert response.json()["repeatMode"] == "off"
    assert client.post("/api/broadcast/start", json={}).status_code == 400


def test_tracks_api_discovers_completed_uploads_from_another_studio_process(tmp_path: Path):
    storage = tmp_path / "shared-studio"
    app = create_app(StudioConfig(storage_dir=storage))
    peer_track_dir = storage / "tracks"
    peer_track_dir.mkdir(parents=True, exist_ok=True)
    track_path = peer_track_dir / "peer-upload.mp3"
    track_path.write_bytes(b"completed audio")
    track_path.with_suffix(".mp3.json").write_text(
        json.dumps({"title": "Peer Upload", "fileName": "Peer Upload.mp3", "durationSeconds": 12.5}),
        encoding="utf-8",
    )

    with TestClient(app) as client:
        tracks = client.get("/api/tracks").json()["tracks"]
        assert len(tracks) == 1
        assert tracks[0]["id"] == "peer-upload"
        assert tracks[0]["title"] == "Peer Upload"
        assert tracks[0]["durationSeconds"] == 12.5


def test_tracks_api_ignores_incomplete_peer_upload_until_metadata_exists(tmp_path: Path):
    storage = tmp_path / "shared-studio"
    app = create_app(StudioConfig(storage_dir=storage))
    peer_track_dir = storage / "tracks"
    peer_track_dir.mkdir(parents=True, exist_ok=True)
    track_path = peer_track_dir / "partial-upload.mp3"
    track_path.write_bytes(b"still uploading")

    with TestClient(app) as client:
        assert client.get("/api/tracks").json()["tracks"] == []
        track_path.with_suffix(".mp3.json").write_text(
            json.dumps({"title": "Partial Upload", "fileName": "Partial Upload.mp3"}),
            encoding="utf-8",
        )
        tracks = client.get("/api/tracks").json()["tracks"]
        assert [track["title"] for track in tracks] == ["Partial Upload"]


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_ffmpeg_broadcast_streams_audio_and_stops_cleanly(tmp_path: Path):
    source = tmp_path / "tone.wav"
    subprocess.run(
        [
            shutil.which("ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-ac", "2", "-ar", "44100",
            "-y", str(source),
        ],
        check=True,
        timeout=20,
    )
    config = StudioConfig(storage_dir=tmp_path / "studio", port=7878)
    engine = BroadcastEngine(config)

    async def exercise():
        async def source_chunks():
            yield source.read_bytes()

        track = await engine.add_track(source.name, source_chunks())
        started = await engine.start(str(track["id"]))
        assert started["state"] == "on_air"

        stream = engine.stream()
        chunk = await asyncio.wait_for(stream.__anext__(), timeout=5)
        assert chunk.startswith(b"\xff") or b"ID3" in chunk[:16]
        assert max(engine.audio_levels) > 0
        await stream.aclose()

        stopped = await engine.stop()
        assert stopped["state"] == "idle"
        assert await engine._validate_audio(source) == pytest.approx(3.0)
        await engine.close()

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_embedded_cover_is_extracted_and_art_free_audio_still_uploads(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    cover = tmp_path / "cover.png"
    covered_audio = tmp_path / "covered.mp3"
    plain_audio = tmp_path / "plain.wav"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=orange:s=64x64:d=0.1", "-frames:v", "1", "-y", str(cover)],
        check=True, timeout=20,
    )
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6", "-i", str(cover), "-map", "0:a", "-map", "1:v", "-c:a", "libmp3lame", "-q:a", "5", "-c:v", "mjpeg", "-disposition:v:0", "attached_pic", "-y", str(covered_audio)],
        check=True, timeout=20,
    )
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=660:duration=0.6", "-ac", "2", "-ar", "44100", "-y", str(plain_audio)],
        check=True, timeout=20,
    )
    client = TestClient(create_app(StudioConfig(storage_dir=tmp_path / "studio")))
    with client:
        response = client.post("/api/tracks", files={"file": (covered_audio.name, covered_audio.read_bytes(), "audio/mpeg")})
        assert response.status_code == 200
        covered_track = response.json()["track"]
        assert covered_track["coverUrl"]
        cover_response = client.get(covered_track["coverUrl"])
        assert cover_response.status_code == 200
        assert cover_response.headers["content-type"] == "image/jpeg"

        response = client.post("/api/tracks", files={"file": (plain_audio.name, plain_audio.read_bytes(), "audio/wav")})
        assert response.status_code == 200
        plain_track = response.json()["track"]
        assert plain_track["coverUrl"] is None
        assert client.get(f"/api/tracks/{plain_track['id']}/cover").status_code == 404


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_sources_switch_without_restarting_listener_encoder(tmp_path: Path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    source = tmp_path / "tone.wav"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=5", "-ac", "2", "-ar", "44100", "-y", str(source)],
        check=True,
        timeout=20,
    )
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))

    async def exercise():
        async def chunks():
            yield source.read_bytes()

        track = await engine.add_track(source.name, chunks())
        engine.update_station_settings([str(track["id"])], "all", str(track["id"]))
        await engine.start()
        encoder = engine.process
        listener = engine.stream()
        assert await asyncio.wait_for(listener.__anext__(), timeout=4)

        original_spawn = engine._source_pipeline._spawn_decoder

        async def spawn_with_test_live(self, source_kind, selected_track):
            if source_kind == "live":
                return await asyncio.create_subprocess_exec(
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "sine=frequency=880",
                    "-ac", "2", "-ar", "44100", "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            return await original_spawn(source_kind, selected_track)

        monkeypatch.setattr(engine._source_pipeline, "_spawn_decoder", MethodType(spawn_with_test_live, engine._source_pipeline))
        await engine.start_live_device("dshow:Test Microphone")
        assert engine.status()["activeSource"] == "live"
        assert engine.process is encoder
        assert await asyncio.wait_for(listener.__anext__(), timeout=4)

        await engine.stop_live()
        for _ in range(40):
            if engine.active_source == "playlist":
                break
            await asyncio.sleep(0.1)
        assert engine.active_source == "playlist"
        assert engine.process is encoder
        assert await asyncio.wait_for(listener.__anext__(), timeout=4)
        await engine.stop()
        await listener.aclose()

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_voice_conversion_reference_upload_and_settings_are_local_and_persistent(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    reference = tmp_path / "target.wav"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=190:duration=2", "-y", str(reference)],
        check=True,
        timeout=20,
    )
    config = StudioConfig(storage_dir=tmp_path / "studio")
    app = create_app(config)

    with TestClient(app) as client:
        initial = client.get("/api/voice-conversion").json()
        assert initial["enabled"] is False
        assert initial["device"] == "auto"
        assert initial["runtime"]["active"] is False

        with reference.open("rb") as audio:
            uploaded = client.post(
                "/api/voice-conversion/references",
                files={"file": ("target.wav", audio, "audio/wav")},
            )
        assert uploaded.status_code == 200
        reference_id = uploaded.json()["reference"]["id"]

        enabled = client.put(
            "/api/voice-conversion",
            json={"enabled": True, "reference_id": reference_id, "device": "cpu"},
        )
        assert enabled.status_code == 200
        assert enabled.json()["enabled"] is True
        assert enabled.json()["referenceId"] == reference_id
        assert enabled.json()["device"] == "cpu"
        assert enabled.json()["runtime"]["active"] is False
        assert enabled.json()["runtime"]["devicePreference"] == "cpu"

        invalid_device = client.put("/api/voice-conversion", json={"device": "tpu"})
        assert invalid_device.status_code == 422

        settings = client.get("/api/station/settings").json()
        assert settings["voiceConversionEnabled"] is True
        assert settings["voiceConversionReferenceId"] == reference_id
        assert settings["voiceConversionDevice"] == "cpu"
        assert settings["voiceReferences"][0]["id"] == reference_id

    restored = BroadcastEngine(config)
    assert restored.voice_conversion_settings()["enabled"] is True
    assert restored.voice_conversion_settings()["referenceId"] == reference_id
    assert restored.voice_conversion_settings()["device"] == "cpu"


def test_meanvc2_worker_receives_explicit_cpu_device(tmp_path: Path, monkeypatch):
    controller = MeanVC2Controller(StudioConfig(storage_dir=tmp_path / "studio"))
    reference_id = "a" * 32
    controller.reference_dir.mkdir(parents=True, exist_ok=True)
    (controller.reference_dir / f"{reference_id}.wav").write_bytes(b"reference")
    monkeypatch.setattr(controller, "runtime_files", lambda: [])

    class FakeInput:
        def __init__(self):
            self.closed = False

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    class FakeOutput:
        async def readline(self):
            return b'{"type":"ready","device":"cpu"}\n'

    class FakeStderr:
        async def readline(self):
            return b""

    class FakeProcess:
        def __init__(self):
            self.stdin = FakeInput()
            self.stdout = FakeOutput()
            self.stderr = FakeStderr()
            self.returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    process = FakeProcess()
    command = []

    async def create_process(*args, **_kwargs):
        command.extend(args)
        return process

    monkeypatch.setattr("faceless_dj_studio.meanvc2.asyncio.create_subprocess_exec", create_process)

    async def exercise():
        await controller.start(reference_id, "cpu")
        assert command[command.index("--device") + 1] == "cpu"
        assert controller.status()["activeDevice"] == "cpu"
        await controller.stop()

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_playlist_exhaustion_switches_to_standby_without_stream_restart(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    sources = []
    for name, frequency in (("one", 440), ("two", 660), ("standby", 220)):
        source = tmp_path / f"{name}.wav"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=0.55", "-ac", "2", "-ar", "44100", "-y", str(source)],
            check=True,
            timeout=20,
        )
        sources.append(source)
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))

    async def exercise():
        track_ids = []
        for source in sources:
            async def chunks(path=source):
                yield path.read_bytes()

            track = await engine.add_track(source.name, chunks())
            track_ids.append(str(track["id"]))
        engine.update_station_settings(track_ids[:2], "off", track_ids[2])
        await engine.start()
        encoder = engine.process
        listener = engine.stream()
        assert await asyncio.wait_for(listener.__anext__(), timeout=4)

        for _ in range(100):
            if engine.active_source == "standby":
                break
            await asyncio.sleep(0.1)
        assert engine.active_source == "standby"
        assert engine.track_id == track_ids[2]
        assert engine.process is encoder
        assert engine.is_active
        assert await asyncio.wait_for(listener.__anext__(), timeout=4)
        await engine.stop()
        await listener.aclose()

    asyncio.run(exercise())


def test_meanvc2_stop_waits_for_inflight_audio_chunk(tmp_path: Path):
    class FakeStdin:
        def __init__(self):
            self.drain_started = asyncio.Event()
            self.allow_drain = asyncio.Event()
            self.closed = False

        def write(self, _payload):
            pass

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def drain(self):
            self.drain_started.set()
            await self.allow_drain.wait()

    class FakeStdout:
        def __init__(self):
            self.reads = 0

        async def readexactly(self, size):
            self.reads += 1
            if self.reads == 1:
                assert size == 4
                return struct.pack("<I", 2_560)
            return bytes(size)

    class FakeProcess:
        def __init__(self):
            self.stdin = FakeStdin()
            self.stdout = FakeStdout()
            self.stderr = None
            self.returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    controller = MeanVC2Controller(StudioConfig(storage_dir=tmp_path / "studio"))
    controller._reset_audio_buffers()
    process = FakeProcess()
    controller.process = process
    controller.active_reference_id = "a" * 32

    async def exercise():
        conversion = asyncio.create_task(controller.process_pcm(bytes(32_768)))
        await process.stdin.drain_started.wait()
        shutdown = asyncio.create_task(controller.stop())
        await asyncio.sleep(0)
        assert controller.process is process
        assert not shutdown.done()

        process.stdin.allow_drain.set()
        converted = await conversion
        await shutdown
        assert len(converted) == 32_768
        assert controller.process is None

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_duplicate_live_start_does_not_restart_source_decoder(tmp_path: Path, monkeypatch):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    source = tmp_path / "playlist.wav"
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-ac", "2", "-ar", "44100", "-y", str(source)],
        check=True,
        timeout=20,
    )
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    calls = {"meanvc_start": 0, "live_decoder": 0}

    async def start_meanvc(_reference_id, _device):
        calls["meanvc_start"] += 1
        await asyncio.sleep(0.1)

    monkeypatch.setattr(engine.meanvc2, "start", start_meanvc)
    engine.voice_conversion_enabled = True
    engine.voice_conversion_reference_id = "b" * 32
    original_spawn = engine._source_pipeline._spawn_decoder

    async def spawn_with_test_live(self, source_kind, selected_track):
        if source_kind == "live":
            calls["live_decoder"] += 1
            return await asyncio.create_subprocess_exec(
                ffmpeg, "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "sine=frequency=880",
                "-ac", "2", "-ar", "44100", "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        return await original_spawn(source_kind, selected_track)

    monkeypatch.setattr(engine._source_pipeline, "_spawn_decoder", MethodType(spawn_with_test_live, engine._source_pipeline))

    async def exercise():
        async def chunks():
            yield source.read_bytes()

        track = await engine.add_track(source.name, chunks())
        engine.update_station_settings([str(track["id"])], "all", str(track["id"]))
        await engine.start()
        results = await asyncio.gather(
            engine.start_live_device("dshow:Test Microphone"),
            engine.start_live_device("dshow:Test Microphone"),
        )
        assert all(result["activeSource"] == "live" for result in results)
        assert calls == {"meanvc_start": 2, "live_decoder": 1}
        await engine.stop_live()
        await engine.stop()

    asyncio.run(exercise())


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg/FFprobe not installed")
def test_playlist_exhaustion_switches_to_standby_without_stream_restart(tmp_path: Path):
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    sources = []
    for name, frequency in (("one", 440), ("two", 660), ("standby", 220)):
        source = tmp_path / f"{name}.wav"
        subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=0.55", "-ac", "2", "-ar", "44100", "-y", str(source)],
            check=True,
            timeout=20,
        )
        sources.append(source)
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))

    async def exercise():
        track_ids = []
        for source in sources:
            async def chunks(path=source):
                yield path.read_bytes()

            track = await engine.add_track(source.name, chunks())
            track_ids.append(str(track["id"]))
        engine.update_station_settings(track_ids[:2], "off", track_ids[2])
        await engine.start()
        encoder = engine.process

        for _ in range(100):
            if engine.active_source == "standby":
                break
            await asyncio.sleep(0.1)
        assert engine.active_source == "standby"
        assert engine.track_id == track_ids[2]
        assert engine.process is encoder
        assert engine.is_active
        stream = engine.stream()
        chunk = await asyncio.wait_for(stream.__anext__(), timeout=4)
        assert chunk
        await stream.aclose()
        await engine.stop()

    asyncio.run(exercise())
