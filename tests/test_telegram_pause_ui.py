import ast
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, MagicMock, patch
from zoneinfo import ZoneInfo


def load(file, env, *names):
    tree = ast.parse((Path(__file__).resolve().parents[1] / file).read_text())
    tree.body = [node for node in tree.body if getattr(node, "name", "") in names]
    exec(compile(tree, file, "exec"), env)


class PauseUi(unittest.TestCase):
    def setUp(self):
        self.pilot = ModuleType("neonia_pilot_daily")
        self.db = Mock()
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        self.until = self.now + timedelta(hours=2, minutes=22, seconds=31, microseconds=1)
        clock = Mock(wraps=datetime)
        clock.now.side_effect = lambda _: self.now
        self.db._sb_get.return_value = [{"result":{"until":self.until.isoformat()}}]
        vars(self.pilot).update(telegram=self.db, TASK_TABLE="tasks", datetime=clock,
            timezone=timezone, timedelta=timedelta, BERLIN=ZoneInfo("Europe/Berlin"))
        load("neonia_pilot_daily.py", vars(self.pilot), "TelegramSearchPaused", "_find_telegram_wait",
             "telegram_pause_notice")
        self.enterContext(patch.dict(sys.modules, {"neonia_pilot_daily": self.pilot,
            "neonia_delegation_policy": SimpleNamespace(PILOT_OWNER=1)}))

    def test_deadline(self):
        self.assertIn("15:22:32 по Берлину", self.pilot.telegram_pause_notice(1))
        filters = self.db._sb_get.call_args.args[1]
        self.assertEqual(filters["order"], "result->>until.desc.nullslast")
        self.assertEqual(filters["owner_telegram_id"], "eq.1")
        self.now = self.until
        self.assertEqual(self.pilot.telegram_pause_notice(1), "")
        self.db._sb_get.side_effect = TimeoutError
        self.assertIn("Не удалось", self.pilot.telegram_pause_notice(1))

    def test_no_duplicate_queue(self):
        env = dict(db=self.db, TABLE="tasks", MANUAL="request", key=Mock(return_value="key"), save=Mock())
        load("neonia_topup.py", env, "request_director_scan", "_telegram_notice", "_search_status")
        self.db._sb_get.side_effect = [[{"result":{"next_msk":"pending"}}], self.db._sb_get.return_value]
        response = env["request_director_scan"](1)
        env["save"].assert_not_called()
        self.assertTrue(response["ok"])
        self.assertIn("15:22:32", response["message"])
        batch = {"last_selected_search":{"message":"Проверено 1. Пауза Telegram на 55105 с."}}
        self.assertEqual(env["_search_status"](batch, ""), "Проверено 1.")

    def test_draft_visible_both_actions_locked_only_during_wait(self):
        st = MagicMock()
        st.button.return_value = st.form_submit_button.return_value = False
        st.columns.return_value = (Mock(), Mock(button=Mock(return_value=False)))
        drafts, delivery = Mock(), Mock()
        drafts.dismissed_story_ids.return_value = set()
        drafts.daily_story_comment_totals.return_value = (0,0)
        drafts.present_story_selection.return_value = [{"telegram_id":2, "story_id":3, "draft":{"reply":"draft"}}]
        self.pilot.load_story_reply_topics = Mock(return_value={})
        env = dict(st=st, _story_rotation_history=Mock(), DAILY_STORY_TARGET=5, UTC=timezone.utc, datetime=datetime)
        load("telegram_stories_ui.py", env, "render_telegram_stories_radar")
        with patch.dict(sys.modules, {"neona_story_drafts":drafts, "neona_story_delivery":delivery}):
            for blocked in (True, False):
                env["render_telegram_stories_radar"](1)
                self.assertEqual(st.button.call_args.kwargs["disabled"], blocked)
                self.assertEqual(st.form_submit_button.call_args.kwargs["disabled"], blocked)
                self.assertEqual(st.text_area.call_args.kwargs["value"], "draft")
                self.now = self.until
            drafts.search_and_prepare_replies.assert_not_called()
            delivery.send_story_reply.assert_not_called()
