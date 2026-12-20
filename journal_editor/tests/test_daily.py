"""Offline checks for single daily releases. No API calls or external writes."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from journal_editor import daily_issue as daily


class DailyTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.site = Path(tmp.name)
        self.out = self.site/'output'
        self.feed = self.site/'feed.json'
        self.day = dt.date(2026,12,21)
        config = patch.multiple(daily.editor, SITE=self.site, FEED=self.feed)
        config.start()
        self.addCleanup(config.stop)
        self.feed.write_text(json.dumps({"articles":[{"date":"2026-11-18","title":"Archive","slug":"t0","url":"editorial/t0.html"}]}))
        pages = [daily.ROOT]+[daily.ROOT+f"editorial/t{i}.html" for i in range(12)]
        (self.site/'sitemap.xml').write_text(f'<urlset xmlns="{daily.NS}">'+''.join(f'<url><loc>{u}</loc></url>' for u in pages)+'</urlset>')
        self.item = dict(date=str(self.day),title='Offline release test with two sources',category=daily.DAYS[0],
                         summary='A private offline example to check the release pipeline without any publication.',
                         slug='sample',cta='Calculator',paragraphs=[str(i)+'example '*24 for i in range(6)],
                         sources=[dict(label='Source',date=str(self.day),url='https://'+name+'.example/') for name in ['a','b']])

    def test_release(self) -> None:
        daily.build(self.item,self.out,self.day)
        self.assertEqual(len(ET.parse(self.out/'sitemap.xml').findall('{*}url')),14)
        self.assertIn('https://b.example/',(self.out/'editorial/sample.html').read_text())
        self.assertEqual(len(json.loads(self.feed.read_text())['articles']),1)

    def test_no_duplicates(self) -> None:
        self.item['slug']='t5'
        with self.assertRaises(ValueError):
            daily.build(self.item,self.out,self.day)

    def test_missing_evidence(self) -> None:
        self.item['sources'].pop()
        with self.assertRaises(ValueError):
            daily.build(self.item,self.out,self.day)

    def test_expired_evidence(self) -> None:
        self.item['sources'][0]['date']='2026-11-01'
        with self.assertRaises(ValueError):
            daily.build(self.item,self.out,self.day)

    def test_wrong_date(self) -> None:
        with self.assertRaises(ValueError):
            daily.build(self.item,self.out,self.day+dt.timedelta(days=1))

    def test_missing_video(self) -> None:
        with self.assertRaises(ValueError):
            daily.render_media({'video':'assets/demo.mp4'},self.day+dt.timedelta(days=2))

    def test_carousel(self) -> None:
        self.assertEqual(daily.render_media({'cards':['x']*5},self.day+dt.timedelta(days=3)).count('<li '),5)
