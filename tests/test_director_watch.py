"""Simulated Telegram and storage only. No API credentials or network."""
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo
from test_catalog_wait import extract, ROOT


class Watch(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 14, 22, 32, tzinfo=timezone.utc)
        self.db = Mock()
        self.db._sb_get.return_value = []
        self.pilot = ModuleType("neonia_pilot_daily")
        self.feed = Mock(return_value={"recommendations":[]})
        self.scan = Mock()
        self.watch = ModuleType("watch")
        self.pilot.PILOT_OWNER = 1
        self.pilot.datetime = datetime
        self.pilot.timezone = timezone
        self.pilot.BERLIN = ZoneInfo("Europe/Berlin")
        self.pilot.morning_access = Mock(return_value=True)
        self.pilot._run_filters = Mock(return_value={"id":"eq.1"})
        self.pilot._channel = Mock(side_effect=lambda _,run,*a,**k:run())
        self.pilot.load_story_reply_topics = self.feed
        extract("neonia_pilot_daily.py", {"TelegramSearchPaused","_director_morning_results"},vars(self.pilot))
        self.pilot._find_telegram_wait = Mock()
        self.lock = Mock(return_value=nullcontext())
        self.prepare = Mock(return_value={"ok":True, "complete":False, "queue":{"can_continue":True}})
        self.enterContext(patch.dict(sys.modules, {
            "telegram_scout_worker":self.db, "neonia_delegation_policy":self.pilot,
            "neonia_pilot_daily":self.pilot, "neonia_selected_source":SimpleNamespace(selected_search_lock=self.lock),
            "neona_story_drafts":SimpleNamespace(present_story_selection=lambda _,items:items, _scan_next_stories=self.scan),
            "stagirite_center":SimpleNamespace(ensure_weekly_candidates_for_neona=self.prepare)}))
        exec(compile((ROOT/"neonia_topup.py").read_text(), "neonia_topup.py", "exec"),vars(self.watch))

    def test_wait_preserves_manual_and_allows_other_owner(self):
        self.pilot._find_telegram_wait.side_effect=self.pilot.TelegramSearchPaused("wait",until=self.now)
        manual={"owner_telegram_id":1, "task_kind":self.watch.MANUAL}
        other=dict(manual,owner_telegram_id=2)
        self.db._sb_get.return_value=[manual,other]
        self.watch.process=Mock()
        self.watch.story_watch=Mock()
        self.watch.director_recovery=Mock()
        self.watch.director_tick()
        self.assertEqual(self.watch.process.call_count,1)
        self.assertEqual(self.watch.process.call_args.args[0],other)
        self.watch.story_watch.assert_not_called()
        self.watch.director_recovery.assert_not_called()
        self.db._sb_patch.assert_not_called()

    def test_pending_user_request_precedes_automatic(self):
        manual={"owner_telegram_id":1,"task_kind":self.watch.MANUAL}
        self.db._sb_get.side_effect=[[dict(manual,task_kind=self.watch.AUTO),manual],[],[]]
        self.watch.process=Mock()
        self.watch.story_watch=Mock()
        self.watch.director_recovery=Mock()
        self.watch.director_tick()
        self.assertEqual(self.watch.process.call_count,1)
        self.assertEqual(self.watch.process.call_args.args[0],manual)
        self.watch.story_watch.assert_not_called()
        self.watch.director_recovery.assert_not_called()

    def test_rate_limit_survives_restart(self):
        self.db._sb_get.side_effect=[[{"updated_at":self.now.isoformat()}]]*2 + [[]]
        self.assertFalse(self.watch.director_ready(self.now+timedelta(seconds=239)))
        self.assertTrue(self.watch.director_ready(self.now+timedelta(seconds=240)))

    def test_post_scan_readback(self):
        self.feed.side_effect=[{"day":"2026-12-18","next_state":"next"}, {"recommendations":[{"draft":{"reply":"a"}},{}]}]
        self.assertTrue(self.watch.story_watch(self.now))
        self.scan.assert_called_once_with(1, [], "next")
        self.assertEqual(self.feed.call_count,2)
        self.lock.assert_called_once_with(1,scope="stories")

    def test_no_duplicate_story_scan(self):
        self.db._sb_get.return_value=[{"id":"1"}]
        self.assertFalse(self.watch.story_watch(self.now))
        self.scan.assert_not_called()

    def test_five_already_stored(self):
        self.feed.return_value={"recommendations":[{}]*5}
        self.assertTrue(self.watch.story_watch(self.now))
        self.scan.assert_not_called()

    def test_batch_not_repeated(self):
        result=self.pilot._director_morning_results(owner_id=1)
        self.assertEqual(result["status"],"partial")
        self.assertTrue(result["partners"]["ok"])
        self.prepare.assert_called_once()

    def test_unavailable_storage_fails_closed(self):
        self.db._sb_get.side_effect=RuntimeError("storage unavailable")
        with self.assertRaises(RuntimeError):
            self.watch.director_tick()
        self.scan.assert_not_called()
        self.prepare.assert_not_called()

    def test_existing_search_keeps_manual_request_intact(self):
        manual = {"owner_telegram_id":1, "task_kind":self.watch.MANUAL}
        self.db._sb_get.side_effect = [[manual], [], [{"status":"В работе"}], [], [{"status":"В работе"}]]
        self.watch.process = Mock()
        self.watch.director_tick()
        self.watch.process.assert_not_called()
        self.scan.assert_not_called()
        self.db._sb_patch.assert_not_called()

    def test_background_rest_keeps_manual_request_intact(self):
        self.pilot._find_telegram_wait.return_value = self.now + timedelta(minutes=15)
        self.db._sb_get.return_value = [{"owner_telegram_id":1, "task_kind":self.watch.MANUAL}]
        self.watch.process = Mock()
        self.watch.director_tick()
        self.watch.process.assert_not_called()
        self.scan.assert_not_called()
        self.db._sb_patch.assert_not_called()

    def test_full_batch_does_not_trigger_extra_catalogue_reads(self):
        self.watch.run_due = Mock(return_value=False)
        self.watch.story_watch = Mock(return_value=False)
        self.watch.director_ready = Mock(return_value=True)
        self.db._sb_get.return_value = [{"batch":{"candidate_ids":[1,2,3,4,5]}}]
        with patch.dict(sys.modules, {"neonia_passes":self.pilot,"neonia_group_catalog":Mock()}) as modules:
            self.watch.director_tick()
            modules["neonia_group_catalog"].refresh.assert_not_called()
        self.prepare.assert_not_called()

    def test_old_manual_survives_until_deadline_then_runs_once(self):
        manual = {"owner_telegram_id":1, "task_kind":self.watch.MANUAL,
                  "id":self.watch.key(1,self.watch.MANUAL), "updated_at":"original",
                  "result":{"request":"one", "next_msk":"2026-12-18T14:18"}}
        self.db._sb_get.return_value = [manual]
        self.pilot._find_telegram_wait.side_effect = self.pilot.TelegramSearchPaused("wait", until=self.now)
        self.assertFalse(self.watch.run_due(self.now-timedelta(seconds=1)))
        self.db._sb_patch.assert_not_called()
        self.pilot._find_telegram_wait.side_effect = None
        self.pilot._find_telegram_wait.return_value = None
        self.db._sb_get.side_effect = [[manual],[],[],[manual],[]]
        self.assertTrue(self.watch.run_due(self.now))
        self.assertFalse(self.watch.run_due(self.now+timedelta(seconds=30)))
        self.prepare.assert_called_once()
        self.db._sb_patch.assert_called_once()
        self.assertIsNone(self.db._sb_patch.call_args.args[2]["result"]["next_msk"])
        self.assertEqual(self.pilot._channel.call_args.kwargs["slot"], "one")
        self.assertEqual(self.pilot._channel.call_args.args[0], "manual_topup")

    def test_saved_progress_is_verified_after_recovery(self):
        self.db._sb_get.side_effect = [
            [{"batch":{"last_selected_search":{"at":"a","remaining_groups":7}}}],
            [{"batch":{"last_selected_search":{"at":"b","remaining_groups":5}}}]]
        with patch("builtins.print") as log:
            self.watch.director_recovery(self.now)
        self.assertIn("advanced=True remaining=5", log.call_args.args[0])
