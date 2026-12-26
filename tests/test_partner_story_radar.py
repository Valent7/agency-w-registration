"""Offline regression tests. No real network, workspace or message actions."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

import requests


def response(payload, status=200):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    return result


def output(text):
    return response({"output": [{"type": "message", "content": [
        {"type": "output_text", "text": text}]}]})


def batch(start=1):
    return [{"telegram_id": i, "story_id": 1, "caption": "fixture",
             "expire_date": "2099-01-01T00:00:00Z"} for i in range(start, start + 5)]


class PartnerRadarTests(unittest.TestCase):
    def setUp(self):
        names = ("streamlit cryptography.fernet PIL imageio_ffmpeg telethon telethon.errors "
                 "telethon.sessions telethon.tl.functions.stories neonia_delegation_policy "
                 "neona_telegram_dialogs workspace_persistence telegram_scout_worker "
                 "neona_story_finance neonia_pilot_daily telethon.tl.types telethon.tl.functions.messages "
                 "neona_story_quality").split()
        mocks = {name: MagicMock() for name in names}
        mocks["telethon.errors"].FloodWaitError = RuntimeError
        mocks["neonia_delegation_policy"].PILOT_OWNER = -1
        modules = patch.dict(sys.modules, mocks)
        modules.start()
        self.addCleanup(modules.stop)
        for name in ("telegram_stories_ui", "neona_story_drafts", "neona_story_delivery"):
            path = Path(__file__).resolve().parents[1] / (name + ".py")
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        ui = self.ui = sys.modules["telegram_stories_ui"]
        ui.st.session_state = {}
        ui.stored_dismissals = MagicMock(return_value=set())
        ui._secret = MagicMock(return_value="")
        ui.read_owner_policy.return_value = None
        ui._persisted_story_cooldown_authors = MagicMock(return_value=set())
        ui._run = lambda value: value
        ui.fetch_telegram_story_feed = MagicMock(return_value={"stories": batch()})
        env = patch.dict(os.environ, {"NEONA_OPENAI_API_KEY": "fixture"})
        env.start()
        self.addCleanup(env.stop)
        for method in ("get", "post"):
            mock = patch.object(requests, method)
            setattr(self, method, mock.start())
            self.addCleanup(mock.stop)
        self.get.return_value = response({"data": [{"id": "gpt-5.4-mini"}]})

    def run_radar(self):
        return self.ui.prepare_telegram_stories_radar(1)

    def test_404_is_not_a_telegram_failure_or_a_scan(self):
        self.post.return_value = response({"error": {"code": "model_not_found",
                                                     "message": "PRIVATE"}}, 404)
        result = self.run_radar()
        self.assertIn("Модель", result["draft_error"])
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(result["checked"], 0)
        self.assertEqual(result["pending"], batch())
        self.assertFalse(result["recommendations"])
        self.assertFalse(self.ui._story_rotation_history(1))
        self.post.assert_called_once()
        self.ui.fetch_telegram_story_feed.assert_called_once()

    def test_keep_first_batch_on_second_timeout(self):
        self.ui.fetch_telegram_story_feed.side_effect = [{"stories": batch()}, {"stories": batch(6)}]
        self.post.side_effect = [output('[{"story_index":1,"reply":"fixture"}]'), requests.Timeout()]
        result = self.run_radar()
        self.assertEqual(result["checked"], 5)
        self.assertEqual(len(result["recommendations"]), 1)
        self.assertFalse(result["complete"])
        self.assertEqual(result["pending"], batch(6))
        self.assertEqual(len(self.ui._story_rotation_history(1)), 6)
        self.assertEqual(self.post.call_count, 2)
        self.get.assert_called_once()

    def test_bad_output_does_not_consume_batch(self):
        for text in ("", "{}", "bad", '[{"story_index":0,"reply":"fixture"}]'):
            self.post.return_value = output(text)
            self.assertTrue(self.run_radar()["draft_error"])
            self.assertFalse(self.ui._story_rotation_history(1))

    def test_lookup_never_generates_or_switches_family(self):
        self.get.return_value = response({"data": [{"id": "gpt-5.4-nano"}]})
        self.assertTrue(self.run_radar()["draft_error"])
        self.post.assert_not_called()
        self.assertEqual(self.get.call_args.args[0], "https://api.openai.com/v1/models")
        self.assertNotIn("json", self.get.call_args.kwargs)

    def test_same_model_snapshot_only_for_default(self):
        self.get.return_value = response({"data": [{"id": "gpt-5.4-mini-2026-03-17"}]})
        self.assertEqual(self.ui._partner_story_model(), ("gpt-5.4-mini-2026-03-17", True))
        self.ui._secret.return_value = "configured"
        with self.assertRaises(self.ui.StoryDraftError):
            self.ui._partner_story_model()
        self.post.assert_not_called()

    def test_rate_limit_stops_generation(self):
        self.get.return_value = response({}, 429)
        self.assertTrue(self.run_radar()["draft_error"])
        self.post.assert_not_called()

    def test_restricted_catalog_uses_project_story_model_once(self):
        self.get.return_value = response({}, 403)
        self.post.return_value = output('[{"story_index":1,"reply":"fixture"}]')
        self.ui.fetch_telegram_story_feed.return_value = {"stories": batch()[:1]}
        result = self.run_radar()
        self.assertEqual(len(result["recommendations"]), 1)
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.kwargs["json"]["model"], "gpt-5.4-mini")
        self.assertEqual(self.post.call_args.kwargs["headers"]["Authorization"], "Bearer fixture")

    def test_restricted_catalog_preserves_configured_model(self):
        self.get.return_value = response({}, 403)
        self.ui._secret.return_value = "configured"
        self.post.return_value = output(json.dumps([{"story_index": i, "reply": "fixture"}
                                                     for i in range(1, 6)]))
        result = self.run_radar()
        self.assertTrue(result["complete"])
        self.assertEqual(self.post.call_args.kwargs["json"]["model"], "configured")
        self.assertFalse(self.post.call_args.kwargs["allow_redirects"])
        self.post.assert_called_once()

    def test_empty_feed_no_requests(self):
        self.ui.fetch_telegram_story_feed.return_value = {}
        self.assertFalse(self.run_radar()["pending"])
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_pending_ui_preserves_edits_and_skips_expired_and_dismissed(self):
        ui = self.ui
        ui.st.button.return_value = False
        ui.st.form_submit_button.return_value = False
        ui.st.columns.side_effect = lambda shape: [MagicMock() for _ in range(
            shape if isinstance(shape, int) else len(shape))]
        ui._render_recent_story_reply_history = MagicMock()
        items = batch()
        items[0]["expire_date"] = "2001-01-01T00:00:00Z"
        ui._append_story_rotation_event(1, items[1], "dismissed")
        ui.st.session_state["telegram_stories_radar_1"] = {
            "pending": items + [items[2]], "draft_error": "fixture"}
        ui.st.session_state["telegram_story_reply_1_3_1"] = "manual"
        ui.render_telegram_stories_radar(1)
        self.assertEqual(ui.st.text_area.call_count, 3)
        self.assertEqual(ui.st.session_state["telegram_story_reply_1_3_1"], "manual")
        self.post.assert_not_called()
        self.get.assert_not_called()
        ui.fetch_telegram_story_feed.assert_not_called()
