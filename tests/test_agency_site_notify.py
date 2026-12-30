"""Полностью локальные проверки отправителя. Запросы перехватываются до импорта."""

import importlib.util
import io
import os
import sys
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

transport = types.ModuleType("requests")
transport.post = Mock()
spec = importlib.util.spec_from_file_location(
    "isolated_notifier", Path(__file__).resolve().parents[1] / "agency_site_notify.py"
)
notify = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {"requests": transport, spec.name: notify}):
    spec.loader.exec_module(notify)


def response(status: int, data: object) -> Mock:
    return Mock(status_code=status, json=Mock(return_value=data))


class NotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = {
            "AGENCY_ORDERS_DIRECTOR_ID": "123",
            "SUPABASE_URL": "https://fixture.supabase.co/",
            "SUPABASE_SECRET_KEY": "fixture-key",
            "TELEGRAM_BOT_TOKEN": "11:fixture",
            "AGENCY_W_PUBLISHER_BOT_TOKEN": "22:reserve",
        }
        with patch.dict(os.environ, self.env, clear=True):
            self.cfg = notify._Settings.load()
        self.row = {
            "test": False, "lease": "ffb8efd5-6d3e-4128-835c-e5e59702a24d", "number": 7,
            "partner_name": "Анна   Тест", "domain": "partner.example",
            "contact": "secret-contact", "message": "secret-message", "chat_id": 666,
        }
        self.sent = response(200, {"ok": True, "result": {"chat": {"id": 123}}})
        self.post = transport.post
        self.post.reset_mock(side_effect=True)

    def simulate(self, *steps: object) -> int:
        self.post.side_effect = [response(200, self.row), *steps, response(200, True)]
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            delay = notify.process_one(self.cfg)
        for fragment in ("secret", "fixture", "reserve", "Анна", "partner.example"):
            self.assertNotIn(fragment, stdout.getvalue())
        for call in self.post.call_args_list:
            self.assertIs(call.kwargs["allow_redirects"], False)
        return delay

    def state(self) -> str:
        self.assertTrue(self.post.call_args.args[0].endswith("/aw_site_notice_done"))
        ack = self.post.call_args.kwargs["json"]
        self.assertEqual(ack["p_director"], 123)
        self.assertEqual(ack["p_lease"], self.row["lease"])
        self.assertEqual(ack["p_number"], 7)
        return ack["p_state"]

    def test_owner_only_no_contact_or_message(self) -> None:
        self.simulate(self.sent)
        self.assertEqual(self.state(), "sent")
        self.assertEqual(self.post.call_count, 3)
        first, sent, _ = self.post.call_args_list
        self.assertEqual(first.kwargs["json"], {"p_director": 123})
        self.assertEqual(first.kwargs["headers"]["apikey"], "fixture-key")
        payload = sent.kwargs["json"]
        self.assertEqual(payload["chat_id"], 123)
        self.assertNotIn("parse_mode", payload)
        self.assertNotIn("secret", payload["text"])
        self.assertTrue(payload["text"].endswith("https://agency-w-web.onrender.com/?site_orders=1"))
        self.assertTrue(payload["link_preview_options"]["is_disabled"])
        for word in ("№ 7", "Анна Тест", "partner.example", "20 %", "?site_orders=1"):
            self.assertIn(word, payload["text"])

    def test_test_flag(self) -> None:
        self.row["test"] = True
        self.simulate(self.sent)
        text = self.post.call_args_list[1].kwargs["json"]["text"]
        self.assertIn("Без начислений", text)
        self.assertTrue(text.endswith("https://agency-w-web.onrender.com/?site_orders=1&site_order_mode=test"))

    def test_empty(self) -> None:
        self.row = {}
        self.simulate()
        self.assertEqual(self.post.call_count, 1)

    def test_bad_source(self) -> None:
        self.row["domain"] = "partner.example/fake"
        self.simulate()
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.state(), "uncertain")

    def test_known_rejection_uses_only_same_recipient(self) -> None:
        for code, reason in ((400, "Bad Request: chat not found"), (401, "Unauthorized"),
                             (403, "Forbidden: bot was blocked by the user")):
            with self.subTest(code=code):
                self.post.reset_mock()
                self.simulate(response(code, {"ok": False, "error_code": code, "description": reason}), self.sent)
                self.assertEqual(self.state(), "sent")
                self.assertEqual(self.post.call_count, 4)
                self.assertIn("22:reserve", self.post.call_args_list[2].args[0])
                self.assertEqual(self.post.call_args_list[2].kwargs["json"]["chat_id"], 123)

    def test_unsure_never_retry(self) -> None:
        for step in (TimeoutError("fixture"), response(503, {"ok": False, "error_code": 503}),
                     response(200, {}), response(302, {"ok": False}),
                     response(200, {"ok": True, "result": {"chat": {"id": 666}}})):
            self.post.reset_mock()
            self.simulate(step)
            self.assertEqual(self.state(), "uncertain")
            self.assertEqual(self.post.call_count, 3)

    def test_ack_loss_not_a_second_send(self) -> None:
        self.simulate(self.sent, TimeoutError("fixture"))
        self.assertEqual(self.post.call_args_list[2], self.post.call_args_list[3])
        self.assertEqual(self.state(), "sent")
        self.assertEqual(self.post.call_count, 4)

    def test_explicit_rate_limit(self) -> None:
        delay = self.simulate(response(429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 73}}))
        self.assertEqual(delay, 73)
        self.assertEqual(self.state(), "retry")
        self.assertEqual(self.post.call_count, 3)

    def test_invalid_config(self) -> None:
        for key, value in (("AGENCY_ORDERS_DIRECTOR_ID", "-1"), ("SUPABASE_URL", "https://bad.example"),
                           ("TELEGRAM_BOT_TOKEN", "foo/path"), ("SUPABASE_SECRET_KEY", "")):
            with self.subTest(key=key), patch.dict(os.environ, {**self.env, key: value}, clear=True):
                with self.assertRaises(ValueError):
                    notify._Settings.load()
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
