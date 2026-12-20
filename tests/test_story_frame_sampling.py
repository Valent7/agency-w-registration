import ast
import base64
import io
from pathlib import Path
import re
import subprocess
import tempfile
from types import SimpleNamespace as NS

import imageio_ffmpeg
from PIL import Image


def isolated():
    # Only import the pure media functions, without the live Streamlit session.
    p = Path(__file__).resolve().parents[1] / "telegram_stories_ui.py"
    tree = ast.parse(p.read_text(encoding="utf-8"))
    tree.body = [f for f in tree.body if getattr(f, "name", "") in {
        "_extract_story_video_context", "_compress_preview", "_public_story_choice"}]
    env = dict(globals(), _story_key=lambda uid, sid: (uid,sid),
               _story_expire_date=lambda s: True, _story_date=lambda s: True)
    exec(compile(tree, str(p), "exec"), env)
    return env


def test_short_story_shows_final_scene_and_reads_audio_once(tmp_path):
    p = tmp_path / "story.mp4"
    binary = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run([binary, "-loglevel", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=192x320:rate=25:duration=2",
                    "-f", "lavfi", "-i", "sine=duration=2",
                    "-c:v", "libx264", "-c:a", "aac", str(p)], check=True)
    calls = []
    frames, voice = isolated()["_extract_story_video_context"](
        p.read_bytes(), transcribe=lambda a: calls.append(a.stat().st_size) or "ok",
        max_audio_seconds=30)
    assert len(frames) == len({f["preview_b64"] for f in frames}) == 4
    assert len(calls) == 1 and voice == "ok"


def test_public_selection_without_paid_calls():
    choose = isolated()["_public_story_choice"]
    story = NS(id=5, caption="", public=True, media=NS(document=NS(size=2000, mime_type="video/mp4")))
    assert choose([story], 1, set(), True) == (story, True)
    assert choose([story], 1, {(1,5)}, True) == (None, False)
    story.public = False
    assert choose([story], 1, set(), True) == (None, False)
