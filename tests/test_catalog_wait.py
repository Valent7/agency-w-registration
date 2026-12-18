"""Offline regression for eac830ad28cbf79f63e1c9b750a495731d64cdf5.
Run python -m unittest discover -s tests -p test_catalog_wait.py
"""
import ast
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def extract(filename, names, env):
    tree = ast.parse((ROOT / filename).read_text(encoding="utf-8"))
    tree.body = [node for node in tree.body if getattr(node, "name", "") in names]
    exec(compile(tree, filename, "exec"), env)


class CatalogWait(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 17, 23, 4, 6, tzinfo=timezone.utc)
        self.until = self.now + timedelta(seconds=55105)
        clock = Mock(wraps=datetime)
        clock.now.side_effect = lambda zone: self.now
        self.db = Mock()
        self.db._sb_get.return_value = [{"result": {"until": self.until.isoformat()}}]
        pilot = ModuleType("neonia_pilot_daily")
        vars(pilot).update(telegram=self.db, TASK_TABLE="tasks", datetime=clock,
                           BERLIN=timezone(timedelta(hours=1)), morning_access=lambda _: True,
                           _save_telegram_wait=Mock())
        extract("neonia_pilot_daily.py", {"TelegramSearchPaused", "_find_telegram_wait"}, vars(pilot))
        self.select_chat = Mock(return_value=None)
        modules = {"neonia_pilot_daily": pilot, "telegram_stories_ui": Mock(),
                   "neonia_daily_source": Mock(selected_chat_details=self.select_chat)}
        self.enterContext(patch.dict(sys.modules, modules))
        self.db._workspace_state.return_value = ({}, None)
        env = dict(db=self.db, PILOT_OWNER=1, datetime=clock, timezone=timezone,
                   timedelta=timedelta, load=Mock(return_value={}))
        extract("neonia_group_catalog.py", {"refresh"}, env)
        self.refresh = env["refresh"]

    def test_wait_then_recheck_extended_deadline(self):
        self.refresh()
        self.now = self.until - timedelta(seconds=1)
        self.refresh()
        self.db._sb_get.assert_called_once()
        extended = self.until + timedelta(minutes=5)
        self.db._sb_get.return_value = [{"result": {"until": extended.isoformat()}}]
        self.now = self.until
        self.refresh()
        self.select_chat.assert_not_called()
        self.db._sb_patch.assert_not_called()
        self.db._sb_post.assert_not_called()
        self.now = extended
        self.refresh()
        self.select_chat.assert_called_once()

    def test_database_failure_is_visible(self):
        self.db._sb_get.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.refresh()
        self.select_chat.assert_not_called()
