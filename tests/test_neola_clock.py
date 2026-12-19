"""Reproduce a morning login, 16:00 return, and delayed audio without API calls."""
import ast
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from neola_daily_brief import BERLIN, berlin_greeting, build_daily_brief


def functions(module, names, **context):
    tree = ast.parse(Path(module + ".py").read_text(encoding="utf-8"))
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    for node in tree.body:
        node.decorator_list = []
    exec(compile(tree, module, "exec"), context)
    return context


class NeolaClockTests(unittest.TestCase):
    def test_boundaries_and_summer_time(self):
        for month, offset in [(7, 2), (12, 1)]:
            for hour, phrase in [(0, "Доброй ночи"), (4, "Доброй ночи"), (5, "Доброе утро"),
                                 (11, "Доброе утро"), (12, "Добрый день"), (16, "Добрый день"),
                                 (17, "Добрый день"), (18, "Добрый вечер"), (23, "Добрый вечер")]:
                now = datetime(2026, month, 19, hour, 59, tzinfo=BERLIN).astimezone(timezone.utc)
                self.assertEqual(now.hour, (hour - offset) % 24)
                self.assertTrue(build_daily_brief("Валентина", motto="Тест", now=now).startswith(phrase))
                hello, _, stamp, expiry = berlin_greeting(now)
                self.assertEqual(hello, phrase)
                boundary = datetime.fromtimestamp(expiry / 1000, tz=BERLIN)
                self.assertNotEqual(berlin_greeting(boundary)[2], stamp)
                self.assertGreater(boundary.timestamp(), now.timestamp())

    def test_clock_change_nights(self):
        for month, day in [(3, 29), (10, 25)]:
            now = datetime(2026, month, day, 0, 1, tzinfo=BERLIN)
            expiry = berlin_greeting(now)[3]
            self.assertEqual(datetime.fromtimestamp(expiry / 1000, BERLIN).hour, 5)

    def test_long_session_and_new_entry(self):
        st = SimpleNamespace(session_state={"neola_daily_brief_1": {"today": "2026-12-19", "text": "old"}},
                             button=Mock(return_value=False), markdown=Mock())
        clip, agenda, clock = Mock(), Mock(return_value=[]), Mock()
        m = functions("neola_partner_center", {"render_neola_daily_greeting", "build_neola_daily_greeting",
                       "_render_current_brief", "render_berlin_welcome"}, datetime=clock, BERLIN_TZ=BERLIN,
                      UTC_TZ=timezone.utc, st=st, _render_neola_voice_clip=clip, _neola_today_agenda=agenda)
        for hour, hello in [(8, "Доброе утро"), (16, "Добрый день"), (16, "Добрый день"), (19, "Добрый вечер")]:
            clock.now.return_value = datetime(2026, 12, 19, hour, tzinfo=BERLIN)
            m["render_berlin_welcome"]("Валентина")
            self.assertIn(hello, st.markdown.call_args.args[0])
            m["render_neola_daily_greeting"](1, "Валентина")
            self.assertTrue(clip.call_args.args[1].startswith(hello))
            stamp = clip.call_args.kwargs["stamp"]
            self.assertEqual(stamp, berlin_greeting(clock.now.return_value)[2])
        self.assertEqual(agenda.call_count, 3)
        clock.now.return_value = datetime(2026, 12, 20, 1, tzinfo=BERLIN)
        m["_render_current_brief"](1, "Валентина", 0, stamp)
        self.assertEqual(clip.call_count, 4)
        st.button.return_value = True
        m["_render_current_brief"](1, "Валентина", 0, stamp)
        self.assertTrue(clip.call_args.args[1].startswith("Доброй ночи"))

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_player_rejects_expired_audio_and_repeated_open(self):
        import base64
        st = Mock()
        m = functions("neola_partner_center", {"_render_neola_voice_clip"}, st=st, json=json,
                      base64=base64, _neola_cached_daily_speech=lambda _: b"test")
        m["_render_neola_voice_clip"](1, "Тест", kind="daily_greeting", stamp="test:day",
                                      expires_ms=2000, button_label="Тест")
        script = re.search(r"<script>(.*?)</script>", st.html.call_args.args[0], re.S)[1]
        js = """
const assert = require("node:assert/strict");
let plays = 0, listeners = {}, wall = 1000;
Date.now = () => wall;
const window = {localStorage: new Map()};
window.localStorage.getItem = window.localStorage.get;
window.localStorage.setItem = window.localStorage.set;
const root = { isConnected:true, contains:()=>false, querySelector:()=>root,
  addEventListener:(k,fn)=>listeners[k]=fn, removeEventListener:()=>{} };
const document = {...root,getElementById:()=>root};
class Audio {pause(){this.paused=true} addEventListener(){} play(){plays++;return Promise.resolve()}}
async function render(){""" + script + """
await Promise.resolve()}
(async()=>{
 await render(); assert.equal(plays,1);
 await render(); assert.equal(plays,1);
 listeners.click({stopPropagation(){}}); assert.equal(plays,2);
 await Promise.resolve();
 wall=2000;
 window.localStorage.clear(); window.__agencyWNeolaPlayed={};
 await render(); listeners.pointerdown({}); listeners.click({stopPropagation(){}});
 assert.equal(plays,2);
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        subprocess.run(["node", "-"], input=js, text=True, check=True, timeout=10)

    @unittest.skipUnless(shutil.which("node"), "Node unavailable")
    def test_voice_clock_script(self):
        m = functions("neola_realtime_voice", {"_render_realtime_html"}, json=json, KNOWLEDGE_SEARCH_TOOL={})
        html = m["_render_realtime_html"]("test", "test", "test")
        js = re.search(r"<script>(.*?)</script>", html, re.S)[1]
        subprocess.run(["node", "--check", "-"], input=js, text=True, check=True, timeout=10)
        self.assertIn("Europe/Berlin", js)
        self.assertIn("sendContextUpdate(true)", js)
