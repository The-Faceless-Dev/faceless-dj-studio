from __future__ import annotations

import asyncio
import importlib.util
import math
import shutil
import struct
import wave
from array import array

import pytest

from faceless_dj_studio.config import StudioConfig
from faceless_dj_studio.engine import BroadcastEngine, StudioTrack
import faceless_dj_studio.webrtc as webrtc_module
from faceless_dj_studio.webrtc import PCM_FRAME_BYTES, PCM_FRAME_SAMPLES, WebRtcPublisher


def test_broadcast_pcm_fans_out_exact_twenty_millisecond_frames(tmp_path):
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=12)
    engine.add_pcm_listener(queue)
    samples = array("h", [1234, -2345] * PCM_FRAME_SAMPLES)
    pcm = samples.tobytes()

    engine.publish_pcm(pcm[:1900])
    assert queue.empty()
    engine.publish_pcm(pcm[1900:])

    assert queue.get_nowait() == pcm
    assert queue.empty()
    assert PCM_FRAME_BYTES == 3528
    engine.remove_pcm_listener(queue)


def test_broadcast_pcm_drops_stale_frames_when_listener_falls_behind(tmp_path):
    engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=2)
    engine.add_pcm_listener(queue)
    frames = [struct.pack("<h", value) * (PCM_FRAME_BYTES // 2) for value in (1, 2, 3)]

    for frame in frames:
        engine.publish_pcm(frame)

    assert queue.qsize() == 2
    assert queue.get_nowait() == frames[1]
    assert queue.get_nowait() == frames[2]
    engine.remove_pcm_listener(queue)


@pytest.mark.skipif(
    importlib.util.find_spec("aiortc") is None or importlib.util.find_spec("av") is None,
    reason="install project dependencies for the direct WebRTC integration test",
)
def test_studio_publisher_negotiates_and_delivers_broadcast_audio(tmp_path, monkeypatch):
    import av
    import aiortc
    from aiortc import RTCPeerConnection

    async def exercise():
        engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
        engine.directory = {
            "apiBaseUrl": "https://directory.example/api/dj/v1",
            "stationId": "station-test",
            "publishToken": "fdj_test-token",
        }
        answer_payload: dict[str, str] = {}

        class FakeResponse:
            def __init__(self, data=None):
                self.data = data or {}

            def json(self):
                return self.data

            def raise_for_status(self):
                return None

        class FakeHttpClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def get(self, _url, **_kwargs):
                return FakeResponse({"iceServers": []})

            async def post(self, _url, *, json, **_kwargs):
                answer_payload.update(json)
                return FakeResponse({"accepted": True})

        monkeypatch.setattr(webrtc_module.httpx, "AsyncClient", FakeHttpClient)
        publisher = WebRtcPublisher(engine)
        publisher._aiortc = aiortc
        publisher._av = av
        listener = RTCPeerConnection()
        received_track = asyncio.get_running_loop().create_future()

        @listener.on("track")
        def on_track(track):
            if not received_track.done():
                received_track.set_result(track)

        listener.addTransceiver("audio", direction="recvonly")
        offer = await listener.createOffer()
        await listener.setLocalDescription(offer)
        await publisher._accept_session("session-test", listener.localDescription.sdp)
        assert answer_payload.get("answerSdp", "").startswith("v=0")
        await listener.setRemoteDescription(
            aiortc.RTCSessionDescription(sdp=answer_payload["answerSdp"], type="answer"),
        )
        sending_peer = publisher.peers["session-test"].peer

        try:
            for _ in range(100):
                if sending_peer.connectionState == "connected" and listener.connectionState == "connected":
                    break
                await asyncio.sleep(0.05)
            assert sending_peer.connectionState == "connected"
            assert listener.connectionState == "connected"

            tone = array("h")
            for index in range(PCM_FRAME_SAMPLES):
                sample = int(9000 * math.sin(2 * math.pi * 440 * index / 44_100))
                tone.extend((sample, sample))
            for _ in range(8):
                engine.publish_pcm(tone.tobytes())

            remote_track = await asyncio.wait_for(received_track, timeout=2)
            frame = await asyncio.wait_for(remote_track.recv(), timeout=3)
            assert isinstance(frame, av.AudioFrame)
            assert frame.sample_rate == 48_000
            samples = frame.to_ndarray()
            assert samples.size > 0
            assert float(abs(samples).max()) > 100
        finally:
            await listener.close()
            await publisher.stop()

    asyncio.run(exercise())


@pytest.mark.skipif(
    importlib.util.find_spec("aiortc") is None
    or importlib.util.find_spec("av") is None
    or shutil.which("ffmpeg") is None,
    reason="install Studio requirements and FFmpeg for the broadcast pipeline integration test",
)
def test_broadcast_engine_streams_source_audio_to_webrtc_listener(tmp_path, monkeypatch):
    import av
    import aiortc
    from aiortc import RTCPeerConnection

    async def exercise():
        audio_path = tmp_path / "tone.wav"
        sample_rate = 44_100
        with wave.open(str(audio_path), "wb") as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(sample_rate)
            pcm = array("h")
            for index in range(sample_rate * 8):
                sample = int(9000 * math.sin(2 * math.pi * 440 * index / sample_rate))
                pcm.extend((sample, sample))
            output.writeframes(pcm.tobytes())

        class FakeResponse:
            def __init__(self, data=None):
                self.data = data or {}

            def json(self):
                return self.data

            def raise_for_status(self):
                return None

        class FakeHttpClient:
            def __init__(self, **_kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

            async def get(self, url, **_kwargs):
                if url.endswith("/config"):
                    return FakeResponse({"iceServers": []})
                return FakeResponse({"sessions": []})

            async def post(self, _url, **_kwargs):
                return FakeResponse({"accepted": True})

        monkeypatch.setattr(webrtc_module.httpx, "AsyncClient", FakeHttpClient)
        engine = BroadcastEngine(StudioConfig(storage_dir=tmp_path / "studio"))
        engine.tracks["tone"] = StudioTrack(
            id="tone",
            title="Tone",
            file_name=audio_path.name,
            path=audio_path,
            size_bytes=audio_path.stat().st_size,
            duration_seconds=8,
        )
        engine.directory = {
            "apiBaseUrl": "https://directory.example/api/dj/v1",
            "stationId": "station-test",
            "publishToken": "fdj_test-token",
        }
        listener = RTCPeerConnection()
        received_track = asyncio.get_running_loop().create_future()

        @listener.on("track")
        def on_track(track):
            if not received_track.done():
                received_track.set_result(track)

        try:
            await engine.start("tone")
            listener.addTransceiver("audio", direction="recvonly")
            offer = await listener.createOffer()
            await listener.setLocalDescription(offer)
            await engine.webrtc_publisher._accept_session("session-test", listener.localDescription.sdp)
            answer_sdp = engine.webrtc_publisher.peers["session-test"].peer.localDescription.sdp
            await listener.setRemoteDescription(aiortc.RTCSessionDescription(sdp=answer_sdp, type="answer"))

            for _ in range(100):
                if listener.connectionState == "connected":
                    break
                await asyncio.sleep(0.05)
            assert listener.connectionState == "connected"
            remote_track = await asyncio.wait_for(received_track, timeout=2)
            frame = await asyncio.wait_for(remote_track.recv(), timeout=3)
            assert isinstance(frame, av.AudioFrame)
            assert frame.sample_rate == 48_000
            assert float(abs(frame.to_ndarray()).max()) > 100
        finally:
            await listener.close()
            await engine.stop()

    asyncio.run(exercise())
