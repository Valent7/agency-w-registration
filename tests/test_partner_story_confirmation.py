"""Offline, synthetic receipts only. All clients and persistence are mocked."""
from datetime import datetime, timedelta, timezone
import importlib
import sys
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import partner_story_confirmation as manual


async def stream(items):
    for item in items:
        yield item


class StoryConfirmationTests(unittest.TestCase):
    def setUp(self):
        mocked = {name: MagicMock() for name in (
            "streamlit cryptography.fernet PIL imageio_ffmpeg telethon telethon.errors "
            "telethon.sessions telethon.tl.functions.stories neonia_delegation_policy "
            "workspace_persistence telegram_scout_worker neonia_pilot_daily agency_core "
            "neona_farewell_gift").split()}
        modules = patch.dict(sys.modules, mocked)
        modules.start()
        self.addCleanup(modules.stop)
        for name in ("telegram_stories_ui", "neona_telegram_dialogs", "neona_telegram_contact_boundaries"):
            sys.modules.pop(name, None)
        class Flood(Exception):
            seconds = 27
        mocked["telethon.errors"].FloodWaitError = Flood
        self.ui = ui = importlib.import_module("telegram_stories_ui")
        self.core = importlib.import_module("neona_telegram_dialogs")
        self.pilot = mocked["neonia_pilot_daily"]
        self.storage = mocked["telegram_scout_worker"]
        self.storage._workspace_state.return_value = ({"story_rotation_history": []}, "v")
        self.storage._blocked_ids.return_value = set()
        self.core._dialog_state = MagicMock(return_value=None)
        self.core.load_config = MagicMock()
        self.core.requests = MagicMock()
        self.core.requests.post.return_value.json.side_effect = lambda: [self.core.requests.post.call_args.kwargs["json"]]
        ui.st.session_state = {}
        ui._load_session = MagicMock()
        ui._api_credentials = MagicMock(return_value=(0, ""))
        self.now = datetime.now(timezone.utc)
        self.since = self.now - timedelta(minutes=10)
        self.item = dict(telegram_id=2, story_id=3, date=self.since.isoformat(), username="fixture")
        self.peer = Obj(user_id=2)
        self.msg = Obj(id=80, out=True, peer_id=self.peer, message="test", date=self.now,
                       reply_to=Obj(peer=self.peer, story_id=3))
        self.history = [self.msg]
        self.client = MagicMock()
        for method in ("connect", "disconnect", "is_user_authorized", "get_me", "get_input_entity"):
            setattr(self.client, method, AsyncMock())
        self.client.get_me.return_value = Obj(id=1)
        self.client.is_user_authorized.return_value = True
        self.client.get_input_entity.return_value = self.peer
        self.client.iter_messages.side_effect = lambda *a, **k: stream(self.history)
        self.client.iter_dialogs.side_effect = lambda **k: stream([
            Obj(is_user=False, id=2), Obj(is_user=True, id=2, input_entity=self.peer)])
        ui.TelegramClient.return_value = self.client

    def tearDown(self):
        self.client.send_message.assert_not_called()
        self.client.assert_not_called()

    def register(self):
        self.ui._register_story_reply_for_neona(1, self.item, manual_text="test")

    def blocked(self):
        with self.assertRaises(manual.ConfirmationProblem):
            self.register()
        self.core.requests.post.assert_not_called()
        self.core.requests.patch.assert_not_called()
        self.ui.persist_workspace_if_changed.assert_not_called()

    def test_mismatched_database_receipt_is_not_success(self):
        self.core.requests.post.return_value.json.side_effect = lambda: [{"contact_telegram_id": 9}]
        with self.assertRaises(self.core.DialogError):
            self.register()
        self.ui.persist_workspace_if_changed.assert_not_called()

    def test_receipt_uses_telegram_time_and_fence(self):
        self.history.insert(0, Obj(id=81, out=False))
        self.register()
        row = self.core.requests.post.call_args.kwargs["json"]
        self.assertEqual((row["owner_telegram_id"], row["contact_telegram_id"]), (1, 2))
        self.assertEqual(row["last_incoming_message_id"], 80)
        self.assertEqual(row["context"]["confirmed_outbound_id"], 80)
        self.assertEqual(row["context"]["story_reply_sent_at"], self.now.isoformat())
        self.assertEqual(self.ui.st.session_state["neona_first_message_sent_log_1"][0]["message_id"], 80)
        self.core._dialog_state.return_value = row
        self.register()
        self.core.requests.post.assert_called_once()
        self.assertEqual(len(self.ui.st.session_state["neona_first_message_sent_log_1"]), 1)

    def test_cold_cache_resolves_from_private_dialog(self):
        self.item.pop("username")
        self.register()
        self.client.get_input_entity.assert_not_awaited()
        self.client.iter_messages.assert_called_once_with(self.peer, limit=100)

    def test_changed_username_never_reads_wrong_chat(self):
        self.client.get_input_entity.return_value = Obj(user_id=4)
        self.client.iter_dialogs.side_effect = lambda **k: stream([])
        self.blocked()
        self.client.iter_messages.assert_not_called()

    def test_wrong_owner(self):
        self.client.get_me.return_value = Obj(id=2)
        self.blocked()
        self.client.iter_messages.assert_not_called()

    def test_ordinary_message(self):
        self.msg.reply_to = None
        self.blocked()

    def test_wrong_story_author(self):
        self.msg.reply_to.peer = Obj(user_id=9)
        self.blocked()

    def test_wrong_story_same_text(self):
        self.msg.reply_to.story_id = 4
        self.blocked()

    def test_wrong_chat(self):
        self.msg.peer_id = Obj(user_id=9)
        self.blocked()

    def test_text_must_match(self):
        self.msg.message = "test?"
        self.blocked()

    def test_old_reply(self):
        self.msg.date = self.since - timedelta(seconds=1)
        self.blocked()

    def test_ambiguous(self):
        self.history.append(self.msg)
        self.blocked()

    def test_subsequent_owner_message(self):
        self.history.append(Obj(id=81, out=True, peer_id=self.peer, date=self.now, reply_to=None))
        self.blocked()

    def test_unconfirmed(self):
        self.history.clear()
        self.blocked()

    def test_no_access_to_excluded_contacts(self):
        self.storage._blocked_ids.return_value = {2}
        self.blocked()
        self.client.connect.assert_not_awaited()

    def test_recheck_on_pause_during_lookup(self):
        self.core._dialog_state.side_effect = [None, {"context": {"telegram_owner_paused": True}}]
        self.blocked()

    def test_no_reopening_protected_conversations(self):
        for ctx in ({"telegram_followup_mode": "blocked"}, {"telegram_followup_mode": "closed"},
                    {"contact_boundary": "owner_only"}, {"contact_dialog_closed": True},
                    {"owner_outgoing_fence_id": 60}, {"personal": True}):
            self.core._dialog_state.return_value = {"context": ctx}
            self.blocked()
        self.client.connect.assert_not_awaited()

    def test_pause_no_telegram(self):
        self.pilot._find_telegram_wait.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            self.register()
        self.client.connect.assert_not_awaited()

    def test_flood_recorded_once(self):
        self.client.get_me.side_effect = self.ui.FloodWaitError
        with self.assertRaises(self.ui.FloodWaitError):
            self.register()
        self.pilot._save_telegram_wait.assert_called_once_with(1, 27)
        self.client.disconnect.assert_awaited_once()

    def test_stale_write_stops_without_retry(self):
        self.core._dialog_state.return_value = {"context": {}, "updated_at": "version"}
        self.core.requests.patch.return_value.json.return_value = []
        with self.assertRaises(self.core.DialogError):
            self.register()
        self.core.requests.patch.assert_called_once()
        self.ui.persist_workspace_if_changed.assert_not_called()

    def test_history_only_recent_shown(self):
        row = dict(telegram_id=2, story_id=3, at=self.since.isoformat(), action="shown")
        choices = manual.recent_choices([row, row, dict(row, story_id=4, action="scanned"),
            dict(row, story_id=5, at=(self.now - timedelta(days=2)).isoformat())], [], self.now)
        self.assertEqual(len(choices), 1)
        self.assertFalse(manual.recent_choices([row, dict(row, action="dismissed")], [], self.now))
        self.assertFalse(manual.recent_choices([row], [dict(row, kind="story_reply")], self.now))
