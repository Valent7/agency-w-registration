"""Offline regression: never use live clients, accounts, or message recipients."""
import asyncio
from datetime import datetime, timezone, timedelta
import importlib
from types import SimpleNamespace as Obj
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import partner_story_confirmation as checks


class Peer(Obj): pass
class Post(Obj): pass
class Short(Obj): pass
class Send(Obj): pass
class Read(Obj): pass
class Wait(Exception): seconds = 9


async def history(entries):
    for entry in entries:
        yield entry


class PartnerDelivery(unittest.TestCase):
    def setUp(self):
        mocks = {name: MagicMock() for name in (
            "streamlit cryptography.fernet PIL imageio_ffmpeg telethon telethon.errors "
            "telethon.sessions telethon.tl.functions.stories neonia_delegation_policy "
            "workspace_persistence telegram_scout_worker neonia_pilot_daily agency_core "
            "neona_telegram_dialogs telethon.tl.types telethon.tl.functions.messages "
            "neona_telegram_contact_boundaries neona_story_drafts").split()}
        modules = patch.dict(sys.modules, mocks)
        modules.start()
        self.addCleanup(modules.stop)
        for name in ("telegram_stories_ui", "neona_story_delivery"):
            sys.modules.pop(name, None)
        types = mocks["telethon.tl.types"]
        types.InputPeerUser, types.InputReplyToStory, types.UpdateShortSentMessage = Peer, Obj, Short
        types.StoryItem = Post
        mocks["telethon.tl.functions.stories"].GetStoriesByIDRequest = Read
        mocks["telethon.tl.functions.messages"].SendMessageRequest = Send
        mocks["telethon.errors"].FloodWaitError = Wait
        mocks["neona_telegram_contact_boundaries"].contact_excluded.return_value = False
        mocks["neonia_delegation_policy"].PILOT_OWNER = -1
        self.pilot = mocks["neonia_pilot_daily"]
        self.pilot.TelegramSearchPaused = type("Paused", (Exception,), {})
        self.db = mocks["telegram_scout_worker"]
        self.db._workspace_state.return_value = ({"story_rotation_history": []}, "saved")
        self.db._blocked_ids.return_value = set()
        self.db._sb_get.return_value = []
        self.db._sb_post.return_value = [{}]
        self.db._sb_patch.return_value = [{}]
        self.db._encrypt_json.return_value = "sealed"
        self.dialog = mocks["neona_telegram_dialogs"]
        self.dialog._dialog_state.return_value = None
        self.delivery = importlib.import_module("neona_story_delivery")
        ui = self.ui = importlib.import_module("telegram_stories_ui")
        ui.st.session_state = {}
        ui._load_session = MagicMock(return_value="")
        ui._api_credentials = MagicMock(return_value=(0,""))
        self.now = datetime.now(timezone.utc)
        self.end = self.now + timedelta(hours=2)
        self.item = dict(telegram_id=2, story_id=3, _peer_hash=991, date=self.now.isoformat(),
                         expire_date=self.end.isoformat(), reply="draft")
        self.client = AsyncMock()
        self.client.get_me.return_value = Obj(id=1)
        self.client.is_user_authorized.return_value = True
        self.client.iter_messages = MagicMock(side_effect=lambda *a, **k: history([]))
        self.delivery.TelegramClient.return_value = self.client
        self.sent = []
        self.expiry = self.end
        def rpc(request):
            if isinstance(request, Read):
                return Obj(stories=[Post(id=request.id[0], expire_date=self.expiry)])
            self.assertIsInstance(request, Send)
            self.sent.append(request)
            return Short(id=89)
        self.client.side_effect = rpc

    def send(self):
        return asyncio.run(self.delivery.send_partner_reply(1, self.item, " edited ", "", (0, "")))

    def test_exact_reply_without_username_and_double_click(self):
        self.db._sb_post.side_effect = [[{}], []]
        self.assertEqual(self.send()["message_id"], 89)
        with self.assertRaises(self.delivery.DeliveryUncertain):
            self.send()
        req, = self.sent
        self.assertEqual((req.peer.user_id, req.reply_to.peer, req.reply_to.story_id, req.message),
                         (2, req.peer, 3, "edited"))
        self.db._encrypt_json.assert_called_with({"text": "edited"})
        self.client.get_input_entity.assert_not_awaited()

    def test_identity_expiry_exclusions_and_paused_state(self):
        self.client.get_me.return_value = Obj(id=5)
        with self.assertRaises(checks.ConfirmationProblem): self.send()
        self.client.get_me.return_value = Obj(id=1)
        self.expiry = self.now
        with self.assertRaises(checks.ConfirmationProblem): self.send()
        self.expiry = self.end
        self.db._blocked_ids.return_value = {2}
        with self.assertRaises(checks.ConfirmationProblem): self.send()
        self.db._blocked_ids.return_value = set()
        self.dialog._dialog_state.side_effect = [None, {"stage": "paused"}]
        with self.assertRaises(checks.ConfirmationProblem): self.send()
        self.pilot.morning_access.return_value = False
        with self.assertRaises(checks.ConfirmationProblem): self.send()
        self.db._sb_post.assert_not_called()
        self.assertFalse(self.sent)

    def test_manual_reply_even_if_edited(self):
        msg = Obj(out=True, reply_to=Obj(story_id=3, peer=Peer(user_id=2)), message="other")
        self.client.iter_messages.side_effect = lambda *a, **k: history([msg])
        with self.assertRaises(checks.ConfirmationProblem): self.send()
        self.db._sb_post.assert_not_called()
        self.assertFalse(self.sent)

    def test_failed_receipt_no_false_success(self):
        self.db._sb_patch.return_value = []
        with self.assertRaises(self.delivery.DeliveryUncertain): self.send()
        self.db._sb_get.return_value = [dict(id=self.db._sb_post.call_args.args[1]["id"],status="В работе")]
        with self.assertRaises(self.delivery.DeliveryUncertain): self.send()
        self.assertEqual(len(self.sent),1)

    def test_flood_before_claim(self):
        self.client.side_effect = Wait
        with self.assertRaises(Wait): self.send()
        self.pilot._save_telegram_wait.assert_called_once_with(1, 9)
        self.db._sb_post.assert_not_called()

    def test_verification_never_sends(self):
        self.ui.st.form_submit_button.side_effect = [False, True]
        self.ui._confirm_manual_story = MagicMock()
        self.ui._partner_card(1, self.item, "field", {})
        self.ui._confirm_manual_story.assert_called_once()
        self.client.connect.assert_not_awaited()
        self.assertFalse(self.sent)

    def test_five_independent_card_submits(self):
        ui = self.ui
        ui._render_recent_story_reply_history = MagicMock()
        ui.st.columns.side_effect = lambda shape: [MagicMock(**{"button.return_value": False}) for _ in range(
            shape if isinstance(shape, int) else len(shape))]
        ui.st.button.return_value = False
        ui.st.text_area.side_effect = lambda *a, key, **kw: ui.st.session_state[key] + "!"
        items = [dict(self.item, telegram_id=i, story_id=i+10, reply=str(i)) for i in range(2,7)]
        ui.st.session_state["telegram_stories_radar_1"] = {"recommendations": items}
        ui.st.form_submit_button.return_value = False
        ui.render_telegram_stories_radar(1)
        self.assertEqual(ui.st.form_submit_button.call_count,10)
        self.assertFalse(self.sent)
        for index in range(5):
            ui.st.form_submit_button.side_effect = iter([True,False]+[False,False]*(4-index))
            ui.render_telegram_stories_radar(1)
            self.assertEqual(len(self.sent),index+1)
        self.assertEqual([(r.peer.user_id, r.reply_to.story_id, r.message) for r in self.sent],
                         [(i, i+10, str(i)+"!") for i in range(2,7)])
        self.assertEqual(self.dialog.register_confirmed_telegram_touch.call_count, 5)
        self.assertEqual(len(ui.st.session_state["neona_first_message_sent_log_1"]),5)
        self.dialog.initialize_dialog_after_story_reply.assert_not_called()

    def test_recover_exact_shown_only(self):
        ui = self.ui
        ui._append_story_rotation_event(1, self.item, "shown")
        ui.st.button.return_value = True
        ui.read_owner_policy.return_value = None
        ui.fetch_telegram_story_feed = AsyncMock(return_value={"stories":[dict(self.item,story_id=5),self.item]})
        ui._restore_partner_cards(1, "cards")
        self.assertEqual(ui.st.session_state["cards"]["recommendations"],[self.item])
        self.assertEqual(ui.fetch_telegram_story_feed.await_args.kwargs["restore_pairs"],{(2,3)})
        self.assertFalse(self.sent)
