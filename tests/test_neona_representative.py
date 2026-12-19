"""No calls to Telegram, OpenAI, or the real calendar."""
import asyncio
import json
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock

import neona_dialog_policy_v3 as policy
import neona_inbound_draft as inbound
from neonia_delegation_policy import PILOT_OWNER
import neona_representative as rep

HUMAN = "Я готов вести диалог только с реальными людьми"
TELL = "Так и передайте Валентине"
INVITE = "Вы уже предложили созвониться. Подобрать время для разговора с Валентиной?"
CTX = dict(channel="telegram", confirmed_outbound_id=7, telegram_followup_mode="allowed")
NOW = datetime.now(timezone.utc)


def result(reply=INVITE, intent="human_contact", action="ask_meeting_consent"):
    return json.dumps(dict(reply=reply, intent=intent, action=action), ensure_ascii=False)


class Representative(unittest.TestCase):
    def run_turn(self, text, outputs, **changes):
        context = dict(CTX, **changes)
        with patch.object(policy, "_call_reasoning_model", side_effect=outputs) as api, \
                patch.object(policy.core, "_create_meeting", side_effect=AssertionError), \
                patch.object(policy.v2, "_find_slots", side_effect=AssertionError):
            reply, stage, _, updated = policy.core._process_message(
                SimpleNamespace(), PILOT_OWNER, "Валентина", 20, "Тест", "", text, NOW,
                dict(stage="idle", greeted=True, context=context))
            self.calls = api.call_count
            return inbound._communication_reply(reply, text, context, stage, updated), stage, updated

    def test_preference_and_calendar_consent(self):
        reply, stage, ctx = self.run_turn(HUMAN, [result()])
        self.assertEqual((reply, stage), (INVITE, "awaiting_meeting_consent"))
        self.assertTrue(ctx["neona_owner_attention"])
        with patch.object(policy.v2, "_find_slots", return_value=[NOW+timedelta(days=2)]), \
             patch.object(policy.core, "_create_meeting", side_effect=AssertionError):
            reply, next_stage, _, _ = policy._process_v3(None, PILOT_OWNER, "Валентина",
                20, "Тест", "", "Да", NOW, dict(context=ctx, stage=stage, greeted=True))
            self.assertEqual(next_stage, "awaiting_slot_choice")
            self.assertIn("МСК", reply)

    def test_false_close_is_reviewed_once(self):
        for text in [HUMAN, TELL]:
            reply, stage, ctx = self.run_turn(text, [result("Завершим.", "close", "close_gently"), result()],
                recent_dialog_text="Человек: "+HUMAN+"\nИсходящее сообщение: На этом остановлюсь.")
            self.assertEqual(self.calls, 2)
            self.assertEqual(reply, INVITE)
            self.assertEqual(stage, "awaiting_meeting_consent")

    def test_no_false_delivery(self):
        bad = result("Я уже передала просьбу.", "owner_note", "continue")
        reply, stage, ctx = self.run_turn(TELL,[bad,bad])
        self.assertEqual(reply,"")
        self.assertTrue(ctx["neona_owner_attention"])

    def test_no_double_invitation(self):
        reply, stage, ctx = self.run_turn(TELL,[result()], telegram_meeting_offered=True)
        self.assertNotIn("?",reply)
        self.assertEqual(stage,"idle")

    def test_objection_is_answered(self):
        line="Для начала вы можете проверить один черновик ответа и решить, стоит ли его использовать."
        reply, stage, ctx = self.run_turn("Не доверяю автоматическим ответам.",[result(line,"objection","continue")])
        self.assertEqual(reply,line)
        self.assertFalse(ctx.get("neona_owner_attention"))

    def test_explicit_stop_even_with_human_preference(self):
        for text in ["Не пишите мне больше", "Не хочу общаться с ИИ", "Не хочу общаться с ИИ, не пишите", "Стоп", "Оставьте меня в покое"]:
            self.assertTrue(inbound.stop_requested(text))
        self.assertFalse(inbound.stop_requested("Не хочу общаться с ИИ, соедините с человеком"))
        self.assertTrue(inbound.contact_excluded(dict(context=dict(CTX,contact_boundary="do_not_contact")),11))

    def test_no_offer_on_decline(self):
        reply,stage,ctx=self.run_turn("Не хочу встречу, как работает агентство?", [result()])
        self.assertNotIn("?",reply)
        self.assertNotEqual(stage,"awaiting_meeting_consent")

    def test_telegram_only(self):
        self.assertFalse(rep.active(dict(CTX,channel="vk")))
        self.assertFalse(rep.active(dict(CTX,channel="instagram")))
        self.assertIn("human_contact",policy._dialog_instructions("Валентина","",CTX,False))
        self.assertNotIn("human_contact",policy._dialog_instructions("Валентина","",{},False))

    def test_confirmed_astra(self):
        class Finance:
            event="telegram-inbound:mock"
            def request_text(self, config, model, instructions, text):
                assert model == "gpt-6-astra"
                return dict(model=model, output=[dict(type="message",content=[dict(type="output_text",text="ok")])])
        self.assertEqual("ok",policy._call_reasoning_model(SimpleNamespace(inbound_finance=Finance()),"",""))

    def test_saved_note_owner_only_once(self):
        client=AsyncMock()
        client.get_me.return_value=SimpleNamespace(id=PILOT_OWNER)
        client.send_message.return_value=SimpleNamespace(id=11)
        ctx={}
        with patch("telethon.utils.get_display_name",return_value="Тест"):
            for who in [PILOT_OWNER+1,PILOT_OWNER,PILOT_OWNER]:
                asyncio.run(rep.saved_notice(client,who,SimpleNamespace(id=20),22,ctx))
        self.assertEqual(client.send_message.await_count,1)
        self.assertEqual(client.send_message.await_args.args[0],"me")
        self.assertEqual(ctx["owner_notice_sent"],11)
