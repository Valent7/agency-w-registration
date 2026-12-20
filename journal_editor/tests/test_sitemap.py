"""Offline publication checks. No external calls or changes to the live site."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from journal_editor import editor


class SitemapTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.site = Path(temp.name)
        self.folder = self.site / "editorial"
        self.folder.mkdir()
        self.feed = self.folder / "feed.json"
        self.feed.write_text('{"articles": []}', encoding="utf-8")
        self.map = self.site / "sitemap.xml"
        self.home = "https://vremya-zhit.com/"
        self.old = self.home + "editorial/old.html"
        (self.folder / "old.html").write_text(f'<link rel="canonical" href="{self.old}">')
        config = patch.multiple(editor, SITE=self.site, FEED=self.feed)
        config.start()
        self.addCleanup(config.stop)

    def publish(self) -> None:
        editor.publish({"title": "Проверка", "summary": "Описание", "paragraphs": ["Текст"]},
                       {"slug": "new", "category": "Журнал"}, automatic=False)

    def test_keep_archive_and_skip_hidden(self) -> None:
        (self.folder / "hidden.html").write_text('<meta name="robots" content="noindex,follow">')
        self.publish()
        expected = [self.home, self.home + "editorial/new.html", self.old]
        for _ in range(2):
            self.assertCountEqual([e.text for e in ET.parse(self.map).iterfind(".//{*}loc")], expected)
            editor.write_sitemap(json.loads(self.feed.read_text()))

    def test_invalid_canonical_cancels_release(self) -> None:
        editor.write_sitemap({})
        before = self.map.read_bytes()
        (self.folder / "broken.html").write_text('<link rel="canonical" href="https://invalid.example/">')
        with self.assertRaises(editor.EditorialError):
            self.publish()
        self.assertEqual(self.map.read_bytes(), before)
        self.assertEqual(json.loads(self.feed.read_text()), {"articles": []})
        self.assertFalse((self.folder / "new.html").exists())
