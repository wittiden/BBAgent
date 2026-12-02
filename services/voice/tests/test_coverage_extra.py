from __future__ import annotations

import subprocess
import sys
import wave
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as voice_app


def wav_audio(seconds: int, channels: int = 1) -> bytes:
    audio = BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((channels, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0" * (seconds * 32_000 * channels))
    return audio.getvalue()


def test_ready_requires_provider_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice_app, "OPENROUTER_API_KEY", "")
    response = TestClient(voice_app.app).get("/ready")
    assert response.status_code == 503


def test_speech_endpoint_success_and_failure_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def __init__(self, content_type: str = "audio/mpeg", chunks: tuple[bytes, ...] = (b"audio",)) -> None:
            self.headers = {"content-type": content_type}
            self.chunks = chunks

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self):
            for chunk in self.chunks:
                yield chunk

    class Connection:
        def __init__(self, response: Response) -> None:
            self.response = response
            self.error = None

        def stream(self, *args, **kwargs):
            if self.error:
                raise self.error
            return self.response

    class FakeClient:
        def __init__(self, response: Response, error: Exception | None = None) -> None:
            self.connection = Connection(response)
            self.connection.error = error

        async def __aenter__(self):
            return self.connection

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(voice_app, "_openrouter_client", lambda: FakeClient(Response()))
    client = TestClient(voice_app.app)
    success = client.post("/speech", json={"text": "hello"})
    assert success.status_code == 200
    assert success.content == b"audio"
    assert client.post("/speech", json={"text": " "}).status_code == 422

    monkeypatch.setattr(voice_app, "_openrouter_client", lambda: FakeClient(Response(content_type="text/plain")))
    assert client.post("/speech", json={"text": "hello"}).status_code == 503
    monkeypatch.setattr(voice_app, "_openrouter_client", lambda: FakeClient(Response(chunks=())))
    assert client.post("/speech", json={"text": "hello"}).status_code == 503
    monkeypatch.setattr(voice_app, "MAX_SPEECH_BYTES", 2)
    monkeypatch.setattr(voice_app, "_openrouter_client", lambda: FakeClient(Response(chunks=(b"audio",))))
    assert client.post("/speech", json={"text": "hello"}).status_code == 503
    monkeypatch.setattr(voice_app, "MAX_SPEECH_BYTES", 8 * 1024 * 1024)
    monkeypatch.setattr(
        voice_app,
        "_openrouter_client",
        lambda: FakeClient(Response(), httpx.ConnectError("down")),
    )
    assert client.post("/speech", json={"text": "hello"}).status_code == 503


def test_decode_audio_wav_and_ffmpeg_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    assert len(voice_app._decode_audio(wav_audio(1))) == 32_000
    with pytest.raises(voice_app.HTTPException) as long:
        voice_app._decode_audio(wav_audio(61))
    assert long.value.status_code == 422
    with pytest.raises(voice_app.HTTPException):
        voice_app._decode_audio(b"invalid")

    monkeypatch.setattr(voice_app.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=b"\0" * 32_000))
    assert len(voice_app._decode_audio(wav_audio(1, channels=2))) == 32_000
    assert len(voice_app._decode_audio(b"OggS" + b"\0" * 20)) == 32_000

    monkeypatch.setattr(
        voice_app.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.CalledProcessError(1, "ffmpeg")),
    )
    with pytest.raises(voice_app.HTTPException) as failed:
        voice_app._decode_audio(b"OggS")
    assert failed.value.status_code == 422

    monkeypatch.setattr(
        voice_app.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("missing")),
    )
    with pytest.raises(voice_app.HTTPException) as unavailable:
        voice_app._decode_audio(b"OggS")
    assert unavailable.value.status_code == 503

    monkeypatch.setattr(voice_app.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=b""))
    with pytest.raises(voice_app.HTTPException):
        voice_app._decode_audio(b"OggS")
    monkeypatch.setattr(
        voice_app.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=b"\0" * (voice_app.MAX_AUDIO_BYTES + 1)),
    )
    with pytest.raises(voice_app.HTTPException):
        voice_app._decode_audio(b"OggS")


def test_transcribe_busy_and_missing_file() -> None:
    client = TestClient(voice_app.app)
    assert client.post(
        "/transcribe",
        files={"other": ("voice.wav", wav_audio(1), "audio/wav")},
    ).status_code == 400

    voice_app._transcription_slot.acquire()
    try:
        assert client.post(
            "/transcribe",
            files={"file": ("voice.wav", wav_audio(1), "audio/wav")},
        ).status_code == 503
        streamed = client.post(
            "/transcribe",
            headers={"Accept": "application/x-ndjson"},
            files={"file": ("voice.wav", wav_audio(1), "audio/wav")},
        )
        assert streamed.status_code == 200
        assert "503" in streamed.text
    finally:
        voice_app._transcription_slot.release()
