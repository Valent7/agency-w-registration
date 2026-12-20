import asyncio
import io
import subprocess
import tempfile
import wave
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import imageio_ffmpeg
import pytest
from PIL import Image

import neona_media as media
import neona_telegram_dialogs as core
from neona_inbound_draft import _remember_media, _spoken_stop

FF = imageio_ffmpeg.get_ffmpeg_exe()


def clip(name, *args):
    with tempfile.TemporaryDirectory() as d:
        target = Path(d) / name
        subprocess.run([FF, "-loglevel", "error", *args, str(target)], check=True)
        return target.read_bytes()


def message(raw, seconds=None, **kw):
    return NS(file=NS(size=len(raw), duration=seconds), message="", **kw,
              download_media=AsyncMock(return_value=raw))


def read(m, finance):
    cfg = NS(inbound_finance=finance, draft_only=False, transcription_api_key="test")
    with patch.object(core, "_ffmpeg_executable", return_value=FF):
        return asyncio.run(core._incoming_message_text(cfg, m))


def model():
    finance = Mock()
    finance.request_text.return_value = {"output": [{"type": "message",
        "content": [{"type": "output_text", "text": "Test summary"}]}]}
    return finance


def test_photo_or_screenshot_without_caption():
    buf = io.BytesIO()
    Image.new("RGB", (1920, 360)).save(buf, "PNG")
    for opts in (dict(photo=True), dict(document=NS(mime_type="image/png"))):
        finance = model()
        assert read(message(buf.getvalue(), **opts), finance).startswith("[Фото.")
        assert finance.request_text.call_args.kwargs["image_count"] == 1
        finance.request_audio.assert_not_called()
    assert not media.is_image(NS(photo=True, web_preview=True))
    assert not media.is_image(NS(sticker=True, document=NS(mime_type="image/webp")))


def test_audio_over_30_seconds_normalized_once():
    raw = clip("msg.ogg", "-f", "lavfi", "-i", "sine=duration=38", "-c:a", "libopus")
    def check(cfg, path, model, mime):
        with wave.open(str(path)) as stream:
            assert stream.getframerate() == 16000 and stream.getnchannels() == 1
            assert stream.getnframes() == 38*16000
        return {"text":"Стоп!"}
    finance = model()
    finance.request_audio.side_effect = check
    result = read(message(raw, 38, voice=True), finance)
    assert _spoken_stop(result)
    finance.request_audio.assert_called_once()
    assert not finance.request_audio.call_args.args[1].exists()
    assert "Стоп!" in media.recent_media(_remember_media({}, 123, result))


def test_video_and_sound_combined():
    raw = clip("msg.mp4", "-f", "lavfi", "-i", "testsrc2=size=128x144:duration=4:rate=5",
               "-f", "lavfi", "-i", "sine=duration=4", "-c:v", "libx264", "-c:a", "aac")
    finance = model()
    finance.request_audio.return_value = {"text": "SPEECH"}
    assert read(message(raw, 4, video_note=True), finance).startswith("[Видео.")
    assert finance.request_text.call_args.kwargs["image_count"] == 3
    assert "SPEECH" in finance.request_text.call_args.args[3][0]["content"][0]["text"]
    assert finance.request_audio.call_count == finance.request_text.call_count == 1


def test_no_retries_after_paid_stage_and_no_empty_text():
    raw = clip("msg.wav", "-f", "lavfi", "-i", "sine=duration=1")
    f = model()
    f.request_audio.return_value = {"text":" "}
    with pytest.raises(media.MediaError):
        read(message(raw, 1, audio=True), f)
    f.request_audio.assert_called_once()
    f.request_text.assert_not_called()


def test_limits_before_download_and_recovery_only_on_disconnect():
    for m in (message(b"x", 121, voice=True), message(b"x", photo=True, media=NS(ttl_seconds=1)),
              message(b"x"*(media.MAX_BYTES+1), photo=True)):
        with pytest.raises(media.MediaError):
            read(m, model())
        m.download_media.assert_not_called()
    m = message(b"a")
    m.download_media.side_effect = [ConnectionResetError(), b"a"]
    with patch("asyncio.sleep", new=AsyncMock()):
        assert asyncio.run(media.download(m)) == b"a"
    m.download_media.side_effect = RuntimeError("wait")
    with pytest.raises(RuntimeError):
        asyncio.run(media.download(m))
    assert m.download_media.call_count == 3


def test_memory_fence():
    ctx = _remember_media({"confirmed_outbound_id":20}, 19, "[Фото.] old")
    ctx = _remember_media(ctx, 22, "[Видео.] new")
    assert media.recent_media(ctx) == "[Видео.] new"
