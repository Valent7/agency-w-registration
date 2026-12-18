"""Offline Telegram integration tests. No network or provider calls."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch
import requests

import neona_dialog_policy_v3 as policy
import neona_inbound_draft as draft
import neona_telegram_dialogs as core
from neona_scan_health import account_scan_failed, provider_failure, record_dialog_error
from neonia_delegation_policy import PILOT_OWNER


def rejected(code):
    response = Mock(text="", status_code=429, url="https://api.openai.com/v1/responses", ok=False)
    response.json.return_value = {"error": {"code": code, "message": "sensitive"}}
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    return response


class ScanHealth(IsolatedAsyncioTestCase):
    def test_account_gate(self):
        stats = {"errors": 0}
        for _ in range(4):
            record_dialog_error(stats)
            self.assertFalse(account_scan_failed(stats))
        stats["errors"] += 1
        self.assertTrue(account_scan_failed(stats))
        self.assertTrue(account_scan_failed({"errors": 1}))

    def test_stop_phrases(self):
        for text in ("СТОП!", "Неона, ты со мной не должна разговаривать.",
                     "Вы не должны общаться со мной", "Не разговаривай со мной"):
            self.assertTrue(draft.stop_requested(text), text)
        for text in ("Стоп-кадр", "Он сказал стоп", "Она не должна со мной общаться",
                     "Ты со мной не должна разговаривать?", "Мы можем общаться?"):
            self.assertFalse(draft.stop_requested(text), text)

    def test_no_model_fanout(self):
        with patch.object(policy, "_pilot_selected", return_value=False), \
                patch.object(policy, "_pilot_model_candidates", return_value=["a", "b"]), \
                patch.object(policy.requests, "post", return_value=rejected("insufficient_quota")) as post:
            with self.assertRaises(requests.HTTPError) as caught:
                policy._call_reasoning_model(NS(openai_api_key="test"), "", "")
            self.assertEqual(provider_failure(caught.exception), "openai_429_quota")
            post.assert_called_once()
        for code, kind in [("project_spend_limit_exceeded", "quota"),
                           ("rate_limit_exceeded", "rate"), ("sensitive", "unknown")]:
            self.assertEqual(provider_failure(requests.HTTPError(response=rejected(code))), "openai_429_"+kind)

    def test_stop_has_exact_selection(self):
        with patch.object(draft.requests, "patch") as update:
            update.return_value.json.return_value = [{}]
            draft.save_stop(self.config, self.rows[1], {}, 21)
            self.assertEqual(update.call_args.kwargs["params"], {
                "owner_telegram_id": f"eq.{PILOT_OWNER}", "contact_telegram_id":"eq.1", "updated_at":"eq.1"})
            self.assertEqual(update.call_args.kwargs["json"]["context"]["contact_boundary"], "do_not_contact")

    def setUp(self):
        self.config = core.Config("https://invalid.invalid", "test", "", 0, "", "test")
        self.now = datetime.now(timezone.utc)
        self.rows = {}
        self.entities = []
        self.messages = {}
        for peer, source in enumerate(("agency_w_first_message", "telegram_story_reply",
                                      "agency_w_first_message", "telegram_story_reply"), 1):
            self.entities.append(NS(id=peer, first_name="Test"))
            self.messages[peer] = NS(id=21, sender_id=peer, date=self.now, is_private=True,
                                     out=False, message="Стоп!" if peer == 1 else "Есть вопрос")
            self.rows[peer] = dict(owner_telegram_id=PILOT_OWNER, contact_telegram_id=peer, updated_at="1",
                                   stage="idle", context=dict(channel="telegram", activated_by=source,
                                   telegram_followup_mode="allowed", confirmed_outbound_id=20))
        self.client = AsyncMock()
        self.client.is_user_authorized.return_value = True
        self.client.get_me.return_value = NS(id=PILOT_OWNER)
        self.client.get_messages.side_effect = lambda entity, **kw: [self.messages[entity.id]]

        async def messages(entity, **kw):
            if kw.get("min_id", 0) < 21:
                yield self.messages[entity.id]
        self.client.iter_messages = messages

    async def test_partner_first_scan_stop(self):
        owner = 777
        self.client.get_me.return_value = NS(id=owner)
        with patch.object(policy.legacy, "_refresh_manual_story_warmups", new=AsyncMock()), \
                patch.object(core, "load_config", return_value=self.config), \
                patch.object(core, "_allowed_contacts", return_value={1:{}}), \
                patch.object(core, "_dialog_state", return_value=None), \
                patch.object(core, "_load_partner_lifecycle_map", return_value={}), \
                patch.object(core, "_save_dialog_state") as save:
            stats = await core.sync_owner_once(owner, "", client=self.client, target_entities=self.entities[:1])
            save.assert_called_once()
            self.assertEqual(save.call_args.args[1:], (owner, 1))
            self.assertEqual(save.call_args.kwargs["stage"], "contact_closed")
            self.assertEqual(stats["replied"], 0)

    async def test_stop_and_429_leave_other_first_and_story_turns_working(self):
        def save(config, row, context, **progress):
            peer = row["contact_telegram_id"]
            self.assertEqual(row["updated_at"], self.rows[peer]["updated_at"])
            self.rows[peer] = {**row, **progress, "context":context, "updated_at":str(int(row["updated_at"])+1)}
            return self.rows[peer]

        def respond(config, owner, name, peer, *args):
            if peer == 2:
                raise requests.HTTPError(response=rejected("rate_limit_exceeded"))
            self.assertIn(peer, (3, 4))
            return "Какой у вас вопрос?", "idle", True, {}

        class Receipt:
            id = 22

        self.client.return_value = Receipt()
        with ExitStack() as stack:
            stack.enter_context(patch.dict("sys.modules", {"neona_inbound_finance":NS(InboundFinance=Mock())}))
            def stub(module, name, **kwargs):
                return stack.enter_context(patch.object(module, name, **kwargs))
            for name, result in dict(load_config=self.config, telegram_automatic_cutover=self.now-timedelta(hours=1),
                    telegram_draft_cutover=None, _allowed_contacts={k:{} for k in self.rows},
                    _load_partner_lifecycle_map={}, _verified_sent_message=True).items():
                stub(core, name, return_value=result)
            stub(core, "_dialog_state", side_effect=lambda config, owner, peer:self.rows[peer])
            stub(core, "_process_message", side_effect=respond)
            stub(core, "_incoming_message_text", return_value="Есть вопрос")
            stub(draft, "_save_attempt", side_effect=save)
            stub(draft, "_recent_context", return_value="")
            stub(draft, "dedicated_config", return_value=self.config)
            stack.enter_context(patch("telethon.tl.types.UpdateShortSentMessage", Receipt))
            stack.enter_context(patch("telethon.tl.functions.messages.SendMessageRequest", NS))
            for count in (2, 0):
                stats = await core.sync_owner_once(PILOT_OWNER, "", client=self.client, target_entities=self.entities)
                self.assertEqual(stats["replied"], count)
                self.assertFalse(account_scan_failed(stats))
                self.assertEqual(stats["errors"], int(count > 0))
            self.assertEqual(self.client.await_count, 2)
            self.assertEqual(self.rows[1]["context"]["contact_boundary"], "do_not_contact")
            self.assertEqual(self.rows[2]["context"]["inbound_draft_attempts"]["21"],
                             {"status":"generation_failed", "reason":"openai_429_rate"})
            for peer in (3,4):
                self.assertEqual(self.rows[peer]["context"]["last_reply_id"], 22)

    async def test_partner_one_stop_one_quota_one_live_one_owner_pause(self):
        owner = 777
        self.client.get_me.return_value = NS(id=owner)
        self.client.send_message.return_value = NS(id=22)
        for row in self.rows.values():
            row["owner_telegram_id"] = owner
        self.rows[4]["context"]["telegram_owner_paused"] = True

        def respond(config, account, name, peer, *args):
            if peer == 2:
                raise requests.HTTPError(response=rejected("insufficient_quota"))
            self.assertEqual(peer, 3)
            return "Какой у вас вопрос?", "idle", True, {}

        with ExitStack() as stack:
            stack.enter_context(patch.object(policy.legacy, "_refresh_manual_story_warmups", new=AsyncMock()))
            for name, result in dict(load_config=self.config, _allowed_contacts={k:{"message_id":20} for k in self.rows},
                    _load_partner_lifecycle_map={}, _verified_sent_message=True).items():
                stack.enter_context(patch.object(core, name, return_value=result))
            stack.enter_context(patch.object(core, "_dialog_state", side_effect=lambda config, account, peer:self.rows[peer]))
            stack.enter_context(patch.object(core, "_process_message", side_effect=respond))
            stop = stack.enter_context(patch.object(draft, "_save_attempt"))
            saved = stack.enter_context(patch.object(core, "_save_dialog_state"))
            stats = await core.sync_owner_once(owner, "", client=self.client, target_entities=self.entities)
            stop.assert_called_once()
            self.assertEqual(stop.call_args.args[1]["contact_telegram_id"], 1)
            self.assertEqual(stop.call_args.args[2]["contact_boundary"], "do_not_contact")
            self.assertTrue(any(c.args[2] == 2 and c.kwargs["context"].get("last_processing_error") ==
                                "openai_429_quota" for c in saved.call_args_list))
            self.assertFalse(account_scan_failed(stats))
            self.assertEqual(stats["errors"], 1)
            self.assertEqual(stats["replied"], 1)
            self.client.send_message.assert_awaited_once()
            self.assertEqual(self.client.send_message.await_args.args[0].id, 3)
