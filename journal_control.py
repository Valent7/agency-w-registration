"""Read-only rehearsal with real drafts and synthetic approvals, never production.

The actual editor runs only in a temporary directory, with no API key.
No queue variables, production approval, commit, deployment or network request.
"""
import argparse
from datetime import date, timedelta
from hashlib import sha256
import html
import json
from pathlib import Path
import shutil
import tempfile

from journal_release import run


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def snapshot(directory):
    return {p.name: p.read_bytes() for p in directory.glob("*.json")}


def control(journal_root, draft_root):
    original_feed = journal_root / "journal-public/editorial/feed.json"
    original_bytes = original_feed.read_bytes()
    original = json.loads(original_bytes)
    known = {row["slug"] for row in original["articles"]}
    source = draft_root / "journal_editor/drafts"
    originals = snapshot(source)
    require(bool(originals), "No real drafts to test")
    today = date.today()
    tested = 0
    for name, raw in sorted(originals.items()):
        draft = json.loads(raw)
        slug = draft["topic"]["slug"]
        require(name == slug + ".json", "Draft filename mismatch")
        require(6 <= len(draft["article"]["paragraphs"]) <= 9, "Draft paragraph count")
        # These references exist only inside this offline rehearsal.
        entry = {"slug": slug, "date": today.isoformat(),
                 "review_reference": "CONTROL_ONLY_NOT_AN_APPROVAL",
                 "approval_reference": "CONTROL_ONLY_NOT_AN_APPROVAL",
                 "sha256": sha256(raw).hexdigest(), "cost_cents": 0,
                 "kind": "practical", "goal": "offline rehearsal"}
        with tempfile.TemporaryDirectory(prefix="journal-control-") as tmp:
            root = Path(tmp)
            (root / "journal_editor").mkdir()
            (root / "journal-public/editorial").mkdir(parents=True)
            shutil.copyfile(journal_root / "journal_editor/editor.py",
                            root / "journal_editor/editor.py")
            feed = root / "journal-public/editorial/feed.json"
            feed.write_bytes(original_bytes)
            page = feed.parent / (slug + ".html")
            staged = root / "journal_editor/drafts" / name
            if slug in known:
                run(root, [entry], today, draft_root=draft_root)
                require(feed.read_bytes() == original_bytes and not staged.exists()
                        and not page.exists(), "Published draft must be skipped")
                print("SKIP existing:", slug)
                continue
            for bad in ({**entry, "approval_reference": ""},
                        {**entry, "review_reference": ""},
                        {**entry, "sha256": "0" * 64},
                        {**entry, "cost_cents": 1}):
                try:
                    run(root, [bad], today, draft_root=draft_root)
                except ValueError:
                    pass
                else:
                    raise AssertionError("Invalid approval passed")
                require(not staged.exists() and not page.exists()
                        and feed.read_bytes() == original_bytes, "Invalid release wrote files")
            run(root, [{**entry, "date": (today + timedelta(days=1)).isoformat()}],
                today, draft_root=draft_root)
            require(not staged.exists() and not page.exists(), "Early release")
            run(root, [entry], today, draft_root=draft_root)
            require(staged.read_bytes() == raw, "Draft changed")
            rows = json.loads(feed.read_bytes())["articles"]
            require(len(rows) == len(original["articles"]) + 1
                    and rows[0]["slug"] == slug and rows[1:] == original["articles"],
                    "Feed mismatch")
            body = page.read_text(encoding="utf-8")
            require(all(html.escape(p) in body for p in draft["article"]["paragraphs"]),
                    "Article text mismatch")
            require("metrika-consent.js" in body, "Consent script missing")
            require(slug + ".html" in (root / "journal-public/sitemap.xml").read_text(),
                    "Sitemap mismatch")
            after = feed.read_bytes()
            run(root, [entry], today, draft_root=draft_root)
            require(feed.read_bytes() == after, "Replay changed feed")
            require(staged.read_bytes() == raw, "Replay changed draft")
            tested += 1
            print("PASS offline:", slug)
    require(snapshot(source) == originals and original_feed.read_bytes() == original_bytes,
            "Source files changed")
    require(tested > 0, "No unpublished drafts exercised")
    print(f"PASS: {tested} unpublished drafts, {len(originals)-tested} existing; "
          "approval, hash, date, cost, feed, page, sitemap, consent hook, replay; "
          "no production writes or OpenAI calls.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--journal-root", required=True, type=Path)
    parser.add_argument("--draft-root", required=True, type=Path)
    args = parser.parse_args()
    control(args.journal_root, args.draft_root)
