import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from types import SimpleNamespace
import neona_time_window as window

QUESTION = "Когда вам удобно созвониться?"
ANSWER = "Добрый день,завтра после 16:15"
STAMP = datetime.fromisoformat("2031-02-10T22:58:00+01:00")


def context(text=ANSWER, question=QUESTION):
    return dict(channel="telegram", telegram_followup_mode="allowed",
                confirmed_outbound_id=100, activated_by="agency_w_first_message",
                recent_dialog_text=f"Исходящее сообщение: {question}\nЧеловек: {text}")


def turn(text=ANSWER, stage="idle", free=None, **changes):
    return window.respond({**context(text), **changes}, stage, text, STAMP,
                          free=free or (lambda _: True), now=STAMP)


class WindowTests(unittest.TestCase):
    def test_adjacent_answer(self):
        for stage in ("idle", "awaiting_meeting_consent", "collecting_meeting_details", "awaiting_confirmation"):
            free = Mock()
            reply, next_stage, _, ctx = turn(stage=stage, free=free, proposed_start_at="old",
                                              meeting_confirmation_pending=True)
            self.assertIn("После 16:15", reply)
            self.assertIn("по Москве", reply)
            self.assertNotIn("proposed_start_at", ctx)
            self.assertNotIn("meeting_confirmation_pending", ctx)
            self.assertEqual(next_stage, "collecting_meeting_details")
            free.assert_not_called()

    def test_no_invitation(self):
        self.assertIsNone(turn(recent_dialog_text=context(question="Когда доставка?")["recent_dialog_text"]))
        self.assertIsNone(turn(recent_dialog_text=context()["recent_dialog_text"]+"\nЧеловек: Нет"))
        self.assertIsNone(turn(stage="scheduled"))

    def test_boundaries(self):
        for key, value in (("telegram_owner_paused", True), ("channel","other"), ("contact_boundary","owner_only"),
                           ("telegram_followup_mode","closed"),("confirmed_outbound_id",0),("meeting_id", 1)):
            self.assertIsNone(turn(**{key:value}))

    def test_other_intents(self):
        for text in ("После 16:15 я не могу", "Завтра после 19:00 отправлю чек",
                     "Завтра в 19:00","после 25:00", "нет", "не пишите", "после 19:99"):
            self.assertIsNone(turn(text))

    def test_zone_and_calendar(self):
        free = Mock(side_effect=[False, True, True])
        reply, stage, _, ctx = turn("Завтра после 18:00 по Берлину",free=free)
        self.assertEqual(stage, "awaiting_slot_choice")
        self.assertIn("11.02 в 21:00",reply)
        self.assertNotIn("20:30",reply)
        self.assertEqual(len(ctx["offered_slots"]),2)
        self.assertIn("12.02 в 19:30",turn("завтра после 19 мск")[0])

    def test_busy_or_unavailable(self):
        for free in (Mock(return_value=False),Mock(side_effect=RuntimeError)):
            self.assertNotIn("offered_slots",turn("завтра после 19 мск",free=free)[3])
        self.assertNotIn("offered_slots",turn("завтра после 23:45 мск")[3])

    def test_policy_route(self):
        import neona_dialog_policy_v3 as policy
        from neona_inbound_draft import _communication_reply
        policy.apply_policy()
        with patch.object(policy,"_reasoned_turn") as ai, patch.object(policy.v2,"_create_meeting") as booking:
            response = policy.core._process_message(
                SimpleNamespace(draft_only=True),policy.PILOT_OWNER,"Директор",7,"Имя","",
                ANSWER, STAMP, {"stage":"idle","context":context()})
            reply, stage = response[:2]
            self.assertEqual(stage,"collecting_meeting_details")
            self.assertEqual(_communication_reply(reply,ANSWER,context(),stage), reply)
            self.assertIn("После 16:15",reply)
            ai.assert_not_called()
            booking.assert_not_called()
