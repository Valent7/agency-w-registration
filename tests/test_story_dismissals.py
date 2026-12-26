"""Exercise both the UI and worker filters with no Telegram or paid calls."""
from pathlib import Path
import sys
import os
import unittest
from unittest.mock import MagicMock, patch
from story_dismissals import dismissed_authors, retain_history, stored_dismissals

OLD = {"action": "dismissed", "telegram_id": "42", "story_id": 1, "at": "2021-01-01"}
HISTORY = {"story_rotation_history": [OLD]}
EMPTY = {"story_rotation_history": []}
ITEM = {"telegram_id": 42, "story_id": 99, "username": "fixture",
        "caption": "fixture", "expire_date": "2099-01-01T00:00:00+00:00"}


class StoryDismissals(unittest.TestCase):
    def setUp(self):
        names = ("telethon telethon.errors telethon.sessions telethon.tl.functions.stories "
                 "telethon.tl.types telegram_scout_worker neona_story_quality neona_story_finance "
                 "neona_story_delivery neonia_delegation_policy neonia_daily_source "
                 "stagirite_center telegram_stories_ui neona_telegram_contact_boundaries "
                 "neona_inbound_draft streamlit").split()
        mocks = {name: MagicMock() for name in names}
        modules = patch.dict(sys.modules, mocks)
        modules.start()
        self.addCleanup(modules.stop)
        for name in ("neona_story_drafts", "neonia_pilot_daily", "workspace_persistence"):
            sys.modules.pop(name, None)
        self.storage = mocks["telegram_scout_worker"]
        self.storage._workspace_state.return_value = (HISTORY, "version")
        self.storage._sb_get.return_value = []
        self.storage._blocked_ids.return_value = set()
        self.storage._sent_ids.return_value = set()
        mocks["telegram_stories_ui"].AUTHOR_COOLDOWN_DAYS = 30
        mocks["neona_telegram_contact_boundaries"].contact_excluded.return_value = False
        for name in ("neona_telegram_contact_boundaries", "neona_inbound_draft"):
            mocks[name].excluded_telegram_contacts.return_value = set()
        mocks["neona_story_delivery"].reply_state.return_value = None
        mocks["neona_story_quality"].is_ad_only_caption.return_value = False
        import neona_story_drafts as drafts
        self.d = drafts
        drafts._find_telegram_wait = MagicMock()
        drafts._project_paused = lambda owner: False
        drafts.load_prepared_replies = MagicMock(return_value={})
        drafts._reserve = MagicMock(return_value="already_reserved")
        env = patch.dict(os.environ, {"NEONA_STORY_PREPARE_APPROVED_OWNER": "7",
            "NEONA_OPENAI_API_KEY": "fixture", "NEONA_TRANSCRIPTION_OPENAI_API_KEY": "fixture2"})
        env.start()
        self.addCleanup(env.stop)

    def test_refill_with_new_authors_only(self):
        others = [dict(ITEM, telegram_id=i) for i in range(10, 15)]
        items = [ITEM, dict(ITEM, story_id=1), *others]
        self.assertEqual(self.d._eligible_story_authors(7, items), others)
        self.d.load_prepared_replies.return_value = {
            self.d._draft_id(7, item): {"reply": "fixture"} for item in items}
        self.assertEqual([x["telegram_id"] for x in self.d.working_story_replies(7, items)], list(range(10, 15)))
        import neonia_pilot_daily as pilot
        self.assertEqual(pilot._exclude_closed_story_authors(7, {"recommendations": items})["recommendations"], others)

    def test_no_reservation_for_old_or_new_story(self):
        self.d.prepare_selected_replies(7, items=[ITEM, dict(ITEM, story_id=1)])
        self.d._reserve.assert_not_called()

    def test_dismissed_in_other_tab_before_payment(self):
        self.storage._workspace_state.side_effect = [(EMPTY, "a"), (HISTORY, "b")]
        self.d.prepare_selected_replies(7, items=[ITEM])
        self.d._reserve.assert_not_called()

    def test_other_owner_can_still_select(self):
        self.storage._workspace_state.side_effect = lambda owner: (HISTORY if owner == 7 else EMPTY, "v")
        self.assertEqual(stored_dismissals(7), {42})
        self.assertEqual(self.d._eligible_story_authors(8, [ITEM]), [ITEM])

    def test_history_rollover(self):
        events = [OLD] + [dict(OLD, action="shown", story_id=i) for i in range(1, 2020)]
        result = retain_history(events)
        self.assertEqual(len(result), 2001)
        self.assertEqual(dismissed_authors(result), {42})
        if (Path(__file__).resolve().parents[1] / "workspace_persistence.py").exists():
            import workspace_persistence as ws
            if hasattr(ws, "_merge_search_queue"):
                remote = ws._normalize_workspace_state({"story_rotation_history": events})
                local = ws._normalize_workspace_state(EMPTY)
                merged = ws._merge_search_queue(local, local, remote)
                self.assertEqual(dismissed_authors(merged["story_rotation_history"]), {42})

    def test_unavailable_state_stops_payment(self):
        self.storage._workspace_state.side_effect = [(EMPTY, "a"), ({}, "")]
        with self.assertRaises(RuntimeError):
            self.d.prepare_selected_replies(7, items=[ITEM])
        self.d._reserve.assert_not_called()
