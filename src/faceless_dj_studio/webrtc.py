from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING, Any

import httpx

if TYPE_CHECKING:
    from .engine import BroadcastEngine

logger = logging.getLogger("faceless_dj_studio")
PCM_SAMPLE_RATE = 44_100
PCM_CHANNELS = 2
PCM_FRAME_SAMPLES = 882
PCM_FRAME_BYTES = PCM_FRAME_SAMPLES * PCM_CHANNELS * 2
MAX_LISTENERS = 16


@dataclass
class PublisherPeer:
    peer: Any
    queue: asyncio.Queue[bytes | None]
    track: Any
    disconnected_at: float | None = None


class BroadcastPcmTrack:
    """Lazy adapter so Studio can run without the optional aiortc extra."""

    @staticmethod
    def create(queue: asyncio.Queue[bytes | None], aiortc: Any, av: Any):
        class Track(aiortc.MediaStreamTrack):
            kind = "audio"

            def __init__(self):
                super().__init__()
                self._queue = queue
                self._resampler = av.AudioResampler(
                    format="s16", layout="stereo", rate=48_000, frame_size=960,
                )
                self._pts = 0
                self._output_pts = 0

            async def recv(self):
                if self.readyState != "live":
                    raise aiortc.MediaStreamError
                payload = await self._queue.get()
                if payload is None:
                    raise aiortc.MediaStreamError
                frame = av.AudioFrame(format="s16", layout="stereo", samples=PCM_FRAME_SAMPLES)
                frame.planes[0].update(payload)
                frame.sample_rate = PCM_SAMPLE_RATE
                frame.pts = self._pts
                frame.time_base = Fraction(1, PCM_SAMPLE_RATE)
                self._pts += PCM_FRAME_SAMPLES
                converted = self._resampler.resample(frame)
                if not converted:
                    return await self.recv()
                output = converted[0]
                output.pts = self._output_pts
                output.time_base = Fraction(1, 48_000)
                self._output_pts += output.samples
                return output

        return Track()


class WebRtcPublisher:
    def __init__(self, engine: BroadcastEngine):
        self.engine = engine
        self.task: asyncio.Task | None = None
        self.peers: dict[str, PublisherPeer] = {}
        self._session_tasks: dict[str, asyncio.Task] = {}
        self._stop = asyncio.Event()
        self.state = "idle"
        self.last_error: str | None = None
        self.last_connection_error: str | None = None
        self._aiortc: Any = None
        self._av: Any = None

    @property
    def ready(self) -> bool:
        return self.state in {"ready", "listening"}

    def status(self) -> dict[str, object]:
        return {
            "state": self.state,
            "listenerCount": len(self.peers),
            "lastError": self.last_error or self.last_connection_error,
        }

    async def start(self) -> None:
        if self.task and not self.task.done():
            return
        try:
            import av
            import aiortc
        except ImportError as exc:
            self.state = "unavailable"
            self.last_error = (
                "Install Studio's WebRTC dependencies with: "
                "python -m pip install 'faceless-dj-studio[dev]'"
            )
            logger.error("Faceless DJ WebRTC is unavailable: %s", exc)
            return
        self._aiortc = aiortc
        self._av = av
        self._stop = asyncio.Event()
        self.state = "ready"
        self.last_error = None
        self.last_connection_error = None
        self.task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.task = None
        for session_id in list(self.peers):
            await self._close_peer(session_id)
        for task in self._session_tasks.values():
            if not task.done():
                task.cancel()
        if self._session_tasks:
            await asyncio.gather(*self._session_tasks.values(), return_exceptions=True)
        self._session_tasks.clear()
        self.state = "idle"

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set() and self.engine.is_active and self.engine.directory:
            cfg = self.engine.directory
            try:
                async with httpx.AsyncClient(timeout=8) as client:
                    response = await client.get(f"{cfg['apiBaseUrl']}/stations/{cfg['stationId']}/publisher-sessions",
                        headers={"Authorization": f"Bearer {cfg['publishToken']}"})
                    response.raise_for_status()
                    sessions = response.json().get("sessions", [])
                self.last_error = None
                backoff = 1.0
                self.state = "listening" if self.peers else "ready"
                seen: set[str] = set()
                for session in sessions:
                    session_id = str(session.get("sessionId") or "")
                    state = session.get("state")
                    if not session_id:
                        continue
                    seen.add(session_id)
                    if state in {"closed", "failed"}:
                        await self._close_peer(session_id)
                        continue
                    if state == "pending" and session_id not in self.peers and session_id not in self._session_tasks:
                        task = asyncio.create_task(self._accept_session(session_id, str(session.get("offerSdp") or "")))
                        self._session_tasks[session_id] = task
                        task.add_done_callback(lambda _task, key=session_id: self._session_tasks.pop(key, None))
                for session_id, entry in list(self.peers.items()):
                    if session_id not in seen:
                        await self._close_peer(session_id)
                        continue
                    state = entry.peer.connectionState
                    if state == "failed":
                        self.last_connection_error = "A direct listener connection failed; this station or listener network may block peer-to-peer media."
                        await self._close_peer(session_id)
                    elif state == "disconnected":
                        entry.disconnected_at = entry.disconnected_at or time.monotonic()
                        if time.monotonic() - entry.disconnected_at > 20:
                            self.last_connection_error = "A direct listener connection remained disconnected for 20 seconds and was closed."
                            await self._close_peer(session_id)
                    else:
                        entry.disconnected_at = None
                        if state == "connected":
                            self.last_connection_error = None
                self.state = "listening" if self.peers else "ready"
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"Directory signaling failed: {exc}"
                self.state = "retrying"
                logger.warning("WebRTC signaling poll failed station_id=%s error=%s", cfg["stationId"], exc)
                await asyncio.sleep(backoff)
                backoff = min(10.0, backoff * 2)
        for session_id in list(self.peers):
            await self._close_peer(session_id)
        self.state = "idle"

    async def _accept_session(self, session_id: str, offer_sdp: str) -> None:
        cfg = self.engine.directory
        if not cfg or not offer_sdp or len(self.peers) >= MAX_LISTENERS:
            return
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=12)
        track = BroadcastPcmTrack.create(queue, self._aiortc, self._av)
        peer = None
        try:
            config_url = f"{cfg['apiBaseUrl']}/config"
            async with httpx.AsyncClient(timeout=8) as client:
                config_response = await client.get(config_url)
                config_response.raise_for_status()
                ice_servers = [
                    self._aiortc.RTCIceServer(**server)
                    for server in config_response.json().get("iceServers", [])
                ]
                peer = self._aiortc.RTCPeerConnection(
                    self._aiortc.RTCConfiguration(iceServers=ice_servers),
                )
                entry = PublisherPeer(peer=peer, queue=queue, track=track)
                self.peers[session_id] = entry
                self.engine.add_pcm_listener(queue)
                await peer.setRemoteDescription(self._aiortc.RTCSessionDescription(sdp=offer_sdp, type="offer"))
                peer.addTrack(track)
                answer = await peer.createAnswer()
                await peer.setLocalDescription(answer)
                answer_sdp = peer.localDescription.sdp if peer.localDescription else ""
                response = await client.post(
                    f"{cfg['apiBaseUrl']}/stations/{cfg['stationId']}/publisher-sessions/{session_id}/answer",
                    headers={"Authorization": f"Bearer {cfg['publishToken']}"},
                    json={"answerSdp": answer_sdp},
                )
                response.raise_for_status()
            logger.info("WebRTC listener negotiated station_id=%s session_id=%s", cfg["stationId"], session_id)
        except asyncio.CancelledError:
            await self._close_peer(session_id)
            if peer is None:
                track.stop()
            raise
        except Exception as exc:
            self.last_connection_error = f"Could not establish listener connection: {exc}"
            logger.warning("WebRTC negotiation failed station_id=%s session_id=%s error=%s", cfg["stationId"], session_id, exc)
            try:
                async with httpx.AsyncClient(timeout=5) as client:
                    await client.post(
                        f"{cfg['apiBaseUrl']}/stations/{cfg['stationId']}/publisher-sessions/{session_id}/fail",
                        headers={"Authorization": f"Bearer {cfg['publishToken']}"},
                    )
            except Exception:
                pass
            await self._close_peer(session_id)
            if peer is None:
                track.stop()

    async def _close_peer(self, session_id: str) -> None:
        entry = self.peers.pop(session_id, None)
        if not entry:
            return
        self.engine.remove_pcm_listener(entry.queue)
        try:
            entry.queue.put_nowait(None)
        except asyncio.QueueFull:
            pass
        entry.track.stop()
        await entry.peer.close()
        logger.info("WebRTC listener closed session_id=%s", session_id)
