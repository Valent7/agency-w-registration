"""Prepare a due issue in an isolated checkout using the existing journal editor."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

from journal_schedule import reviewed_release


def run(journal_root, entries, today, *, draft_root=None):
    root = Path(journal_root).resolve()
    feed = root / "journal-public" / "editorial" / "feed.json"
    published = {item["slug"] for item in json.loads(feed.read_text())["articles"]}
    due = [entry for entry in entries if entry["date"] == today.isoformat()]
    slugs = [entry["slug"] for entry in due]
    if len(slugs) != len(set(slugs)):
        raise ValueError("В очереди повторяется идентификатор выпуска.")
    # Read exact bytes from the separate editorial checkout. Never write there.
    source = Path(draft_root).resolve() if draft_root is not None else root
    drafts = root / "journal_editor" / "drafts"
    source_drafts = source / "journal_editor" / "drafts"
    staged = []
    for entry in due:
        slug = entry["slug"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
            raise ValueError("Некорректный идентификатор выпуска.")
        if slug in published:
            continue
        path = source_drafts / f"{slug}.json"
        target = drafts / path.name
        if (source_drafts.is_symlink() or source_drafts.parent.is_symlink()
                or path.is_symlink() or not path.is_file()
                or drafts.is_symlink() or drafts.parent.is_symlink()
                or target.is_symlink()):
            raise ValueError("Утверждённый черновик отсутствует или путь небезопасен.")
        raw = path.read_bytes()
        reviewed_release(entry, raw, today)
        if json.loads(raw)["topic"]["slug"] != slug:
            raise ValueError("Тема черновика не совпадает с заданием.")
        if target.exists() and (not target.is_file() or target.read_bytes() != raw):
            raise ValueError("Локальная копия отличается от утверждённого черновика.")
        staged.append((entry, target, raw))
    # No copies or editor calls until all due entries pass the approval gate.
    for entry, target, raw in staged:
        if not target.exists():
            drafts.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(raw)
        slug = entry["slug"]
        subprocess.run(
            [sys.executable, str(root / "journal_editor" / "editor.py"),
             "--publish", slug, "--review-sha256", entry["sha256"]],
            cwd=root, env={"PATH": os.environ.get("PATH", ""), "JOURNAL_AUTOPUBLISH": "1"},
            check=True, timeout=30,
        )
    return len(due)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--journal-root", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--draft-root", required=True, type=Path,
                        help="Отдельная копия редакционной ветки")
    args = parser.parse_args()
    entries = json.loads(args.manifest.read_text(encoding="utf-8"))
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    try:
        print(f"Заданий на дату {today}: {run(args.journal_root, entries, today, draft_root=args.draft_root)}")
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as error:
        print(f"::error title=Редакционный выпуск остановлен::{str(error).splitlines()[0]}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
