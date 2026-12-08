"""Read screen text locally when the video analysis provider is unavailable."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading

import requests


_TESSDATA_RELEASE = "4.1.0"
_TESSDATA_SHA256 = {
    "rus": "e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225",
    "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
}
_models: tempfile.TemporaryDirectory | None = None
_model_lock = threading.Lock()


def _language_directory() -> str:
    global _models
    with _model_lock:
        if _models is not None:
            return _models.name
        directory = tempfile.TemporaryDirectory(prefix="neona-ocr-models-")
        try:
            for language, expected in _TESSDATA_SHA256.items():
                filename = f"{language}.traineddata"
                url = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/{_TESSDATA_RELEASE}/{filename}"
                response = requests.get(url, timeout=10)
                response.raise_for_status()
                if sha256(response.content).hexdigest() != expected:
                    raise ValueError("Unexpected OCR language model checksum")
                (Path(directory.name) / filename).write_bytes(response.content)
        except Exception:
            directory.cleanup()
            raise
        _models = directory
        return _models.name


def read_screen_text(frames: list[Path]) -> str:
    """Bound CPU time and keep private frames in the local worker."""
    if not frames:
        return ""
    try:
        result = subprocess.run(
            [sys.executable, "-m", "neona_video_ocr", _language_directory(),
             *(str(frame) for frame in frames)],
            capture_output=True, text=True, timeout=24, check=True,
        )
        return json.loads(result.stdout)
    except (OSError, ValueError, requests.RequestException, subprocess.SubprocessError) as exc:
        print(f"[NeonaVideo] local_ocr_unavailable={type(exc).__name__}", flush=True)
        return ""


def _recognize(language_dir: str, frames: list[str]) -> str:
    import pymupdf

    lines = {}
    for frame in frames:
        pixmap = pymupdf.Pixmap(frame)
        pdf = pixmap.pdfocr_tobytes(language="rus+eng", tessdata=language_dir)
        with pymupdf.open(stream=pdf, filetype="pdf") as document:
            for raw_line in document[0].get_text().splitlines():
                line = raw_line.strip()
                if len(line) > 2 and sum(char.isalpha() for char in line) >= 3:
                    lines.setdefault(line.casefold(), line)
    return "\n".join(lines.values())[:1600]


if __name__ == "__main__":
    print(json.dumps(_recognize(sys.argv[1], sys.argv[2:]), ensure_ascii=False))
