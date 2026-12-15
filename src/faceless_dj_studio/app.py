from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from .config import StudioConfig
from .engine import BroadcastEngine
from .live_inputs import enumerate_live_inputs

STATIC_DIR = Path(__file__).parent / "static"


class StartBroadcastRequest(BaseModel):
    track_id: str | None = Field(default=None, min_length=1, max_length=64)


class StationSettingsRequest(BaseModel):
    playlist_track_ids: list[str] = Field(default_factory=list, max_length=500)
    repeat_mode: str = Field(default="all", pattern="^(all|one|off)$")
    standby_track_id: str | None = Field(default=None, max_length=64)
    spacer_enabled: bool = False
    spacer_track_id: str | None = Field(default=None, max_length=64)
    spacer_duration_seconds: float = Field(default=8.0, ge=0.5, le=60)
    spacer_variability_seconds: float = Field(default=0.0, ge=0, le=30)
    live_start_fx_track_id: str | None = Field(default=None, max_length=64)
    live_start_fx_enabled: bool = True
    live_start_fx_seconds: float = Field(default=1.3, ge=0.1, le=30)
    live_end_fx_track_id: str | None = Field(default=None, max_length=64)
    live_end_fx_enabled: bool = True
    live_end_fx_seconds: float = Field(default=1.7, ge=0.1, le=30)


class LiveInputRequest(BaseModel):
    source_type: str = Field(pattern="^(device|url)$")
    input_id: str | None = Field(default=None, max_length=512)
    url: str | None = Field(default=None, max_length=2048)


class VoiceConversionSettingsRequest(BaseModel):
    enabled: bool = False
    reference_id: str | None = Field(default=None, max_length=32)
    device: str | None = Field(default=None, pattern="^(auto|cpu|cuda)$")


class DirectoryConfigRequest(BaseModel):
    api_base_url: str = Field(min_length=8, max_length=512)
    station_id: str = Field(min_length=1, max_length=64)
    publish_token: str = Field(min_length=16, max_length=256)


class SeekRequest(BaseModel):
    position_seconds: float = Field(ge=0, le=86_400)


class SkipRequest(BaseModel):
    direction: int = Field(ge=-1, le=1)


def create_app(config: StudioConfig | None = None) -> FastAPI:
    settings = config or StudioConfig.from_env()
    engine = BroadcastEngine(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        await engine.refresh_missing_durations()
        yield
        await engine.close()

    app = FastAPI(title="Faceless DJ Studio", version="0.1.0", lifespan=lifespan)
    app.state.engine = engine
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"http://(localhost|127\.0\.0\.1)(:\d+)?",
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["Content-Type", "Cache-Control"],
    )

    @app.get("/")
    async def studio_ui():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/static/{asset_name}")
    async def studio_asset(asset_name: str):
        if asset_name not in {"app.js", "styles.css"}:
            raise HTTPException(status_code=404, detail="Asset not found")
        return FileResponse(STATIC_DIR / asset_name)

    @app.get("/health")
    async def health():
        return {"ok": True, "service": "faceless-dj-studio"}

    @app.get("/api/status")
    async def status():
        return engine.status()

    @app.get("/api/tracks")
    async def tracks():
        engine.refresh_track_inventory()
        return {"tracks": engine.list_tracks()}

    @app.get("/api/tracks/{track_id}/cover")
    async def track_cover(track_id: str):
        track = engine.tracks.get(track_id)
        if not track or not track.cover_path or not track.cover_path.is_file():
            raise HTTPException(status_code=404, detail="Track artwork not found")
        return FileResponse(track.cover_path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/api/station/settings")
    async def station_settings():
        engine.refresh_track_inventory()
        return engine.station_settings()

    @app.put("/api/station/settings")
    async def update_station_settings(request: StationSettingsRequest):
        try:
            engine.refresh_track_inventory()
            return engine.update_station_settings(
                request.playlist_track_ids,
                request.repeat_mode,
                request.standby_track_id,
                spacer_enabled=request.spacer_enabled,
                spacer_track_id=request.spacer_track_id,
                spacer_duration_seconds=request.spacer_duration_seconds,
                spacer_variability_seconds=request.spacer_variability_seconds,
                live_start_fx_track_id=request.live_start_fx_track_id,
                live_start_fx_enabled=request.live_start_fx_enabled,
                live_start_fx_seconds=request.live_start_fx_seconds,
                live_end_fx_track_id=request.live_end_fx_track_id,
                live_end_fx_enabled=request.live_end_fx_enabled,
                live_end_fx_seconds=request.live_end_fx_seconds,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/live/inputs")
    async def live_inputs():
        try:
            return await enumerate_live_inputs(settings)
        except RuntimeError as exc:
            return {"inputs": [], "message": str(exc)}

    @app.get("/api/voice-conversion")
    async def voice_conversion_settings():
        return engine.voice_conversion_settings()

    @app.put("/api/voice-conversion")
    async def update_voice_conversion(request: VoiceConversionSettingsRequest):
        try:
            return engine.update_voice_conversion(request.enabled, request.reference_id, request.device)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/voice-conversion/references")
    async def upload_voice_reference(file: UploadFile = File(...)):
        try:
            async def chunks():
                while chunk := await file.read(1024 * 1024):
                    yield chunk

            reference = await engine.meanvc2.save_reference(file.filename or "voice-reference.wav", chunks())
            return {"reference": reference, "voiceConversion": engine.voice_conversion_settings()}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        finally:
            await file.close()

    @app.delete("/api/voice-conversion/references/{reference_id}")
    async def delete_voice_reference(reference_id: str):
        try:
            engine.meanvc2.delete_reference(reference_id)
            if engine.voice_conversion_reference_id == reference_id:
                engine.update_voice_conversion(False, None)
            return engine.voice_conversion_settings()
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/tracks")
    async def upload_track(file: UploadFile = File(...)):
        try:
            async def chunks():
                while chunk := await file.read(1024 * 1024):
                    yield chunk

            track = await engine.add_track(file.filename or "audio.mp3", chunks())
            return {"track": track}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            await file.close()

    @app.post("/api/broadcast/start")
    async def start_broadcast(request: StartBroadcastRequest):
        try:
            engine.refresh_track_inventory()
            return await engine.start(request.track_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:
            logging.getLogger("faceless_dj_studio").exception("Broadcast startup failed")
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/broadcast/stop")
    async def stop_broadcast():
        return await engine.stop()

    @app.post("/api/broadcast/pause")
    async def toggle_pause():
        try:
            return await engine.pause_or_resume()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/broadcast/skip")
    async def skip_track(request: SkipRequest):
        if request.direction == 0:
            raise HTTPException(status_code=422, detail="Direction must be -1 or 1.")
        try:
            return await engine.skip_track(request.direction)
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/broadcast/seek")
    async def seek_track(request: SeekRequest):
        try:
            return await engine.seek(request.position_seconds)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/broadcast/live/start")
    async def start_live_input(request: LiveInputRequest):
        try:
            if request.source_type == "device":
                if not request.input_id:
                    raise ValueError("Choose a capture device first.")
                return await engine.start_live_device(request.input_id)
            if not request.url:
                raise ValueError("Enter a live input URL first.")
            return await engine.start_live_url(request.url)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/broadcast/live/stop")
    async def stop_live_input():
        return await engine.stop_live()

    @app.post("/api/directory")
    async def configure_directory(request: DirectoryConfigRequest):
        try:
            engine.configure_directory(request.api_base_url, request.station_id, request.publish_token)
            return engine.directory_status()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/stream/live.mp3")
    async def live_stream():
        if not engine.is_active:
            raise HTTPException(status_code=503, detail="No live broadcast is available")

        return StreamingResponse(
            engine.stream(),
            media_type="audio/mpeg",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Accept-Ranges": "none"},
        )

    return app
