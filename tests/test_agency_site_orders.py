"""Локальная проверка логики кабинета. Без соединения с сервисом или с ботом."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
import sys


class OrdersTest(TestCase):
    def setUp(self):
        self.st = MagicMock()
        self.st.session_state = {}
        self.st.query_params = {}
        self.st.button.return_value = False
        self.st.checkbox.side_effect = lambda name, **kw: kw.get("value", name == "История и запись операций")
        self.st.form_submit_button.return_value = False
        self.st.radio.return_value = "payment"
        self.http = MagicMock()
        self.http.exceptions.RequestException = TimeoutError
        with patch.dict(sys.modules, {"streamlit": self.st, "requests": self.http}):
            spec = spec_from_file_location("orders_test", Path(__file__).resolve().parents[1] / "agency_site_orders.py")
            self.app = module_from_spec(spec)
            spec.loader.exec_module(self.app)
        self.secret = {"AGENCY_ORDERS_DIRECTOR_ID": "50", "SUPABASE_URL": "https://example.supabase.co/",
                       "SUPABASE_SECRET_KEY": "test-key"}
        self.row = dict(number=4, partner_name="Партнёр", domain="partner.example", client_name="**input**",
                        contact="test@example.org", message="<b>X</b>", notified=False,
                        paid_cents=5000, commission_cents=1000, settled_cents=0,
                        revision=2, test=False, created_at="2026-12-30T14:00:00Z", events=[])

    def serve(self, *answers):
        self.http.post.side_effect = [
            payload if isinstance(payload, Exception) else SimpleNamespace(status_code=200, json=lambda d=payload: d)
            for payload in answers
        ]
        self.app.render_site_orders(50, self.secret.get, lambda n: n == 50)

    def test_exact_cents(self):
        for raw, expected in (("1000000,00", 100000000), ("0.01", 1), ("25,3", 2530), ("123", 12300)):
            self.assertEqual(self.app._amount(raw), expected)
        for raw in ("1000000.01", "0", "1.465", "0,001", "1,", "-1", "1e2", "NaN", "1 5", "1_0"):
            self.assertRaises(ValueError, self.app._amount, raw)
        self.assertEqual(self.app._eur(1), "0,01 €")

    def test_authorization_and_origin(self):
        for actor, owner in ((50, False), (20, True), ("5a", True)):
            self.app.render_site_orders(actor, self.secret.get, lambda n: owner)
        self.secret["SUPABASE_URL"] = "https://example.supabase.co.attacker.invalid"
        self.serve([])
        self.http.post.assert_not_called()

    def test_list_safe_rendering_and_overpaid(self):
        self.serve([dict(self.row, settled_cents=1700)])
        self.http.post.assert_called_once_with(
            "https://example.supabase.co/rest/v1/rpc/aw_site_orders",
            headers={"apikey":"test-key","Content-Type":"application/json"},
            json={"p_director":50, "p_test":False, "p_offset":0},timeout=(5,15),allow_redirects=False)
        self.assertNotIn("**input**", str(self.st.markdown.call_args_list))
        self.assertNotIn("<b>X</b>", str(self.st.markdown.call_args_list))
        self.assertIn("Переплата партнёру — 7,00 €", str(self.st.markdown.call_args_list))
        self.assertIn("**input**", str(self.st.text.call_args_list))
        self.assertNotIn("Удалить", str(self.st.form_submit_button.call_args_list))

    def test_entry(self):
        self.st.text_input.side_effect = ["20,55", "ref-100"]
        self.st.form_submit_button.return_value = True
        self.st.checkbox.side_effect = lambda name, **kw: name != "Пробные заявки"
        self.st.radio.return_value = "refund"
        self.serve([self.row], {"result":"duplicate"})
        self.assertEqual(self.http.post.call_args.kwargs["json"], {
            "p_director":50, "p_test":False, "p_revision":2, "p_number":4,
            "p_cents":2055, "p_kind":"refund", "p_ref":"ref-100"})
        self.st.rerun.assert_called_once()

    def test_without_confirmation(self):
        self.st.text_input.side_effect = ["5", "ref-100"]
        self.st.form_submit_button.return_value = True
        self.serve([self.row])
        self.assertEqual(self.http.post.call_count, 1)
        self.st.warning.assert_called_once()

    def test_telegram_test_link(self):
        self.st.query_params["site_order_mode"] = "test"
        self.st.checkbox.side_effect = lambda name, **kw: kw.get("value", True)
        self.st.form_submit_button.side_effect = [False, True]
        self.serve([dict(self.row, test=True)], {"result":"ok"})
        self.assertTrue(self.http.post.call_args_list[0].kwargs["json"]["p_test"])
        self.assertTrue(self.http.post.call_args.args[0].endswith("/aw_site_test_clear"))
        self.st.rerun.assert_called_once()

    def test_unknown_state(self):
        self.st.text_input.side_effect = ["10", "ref-100"]
        self.st.form_submit_button.return_value = True
        self.st.checkbox.side_effect = lambda name, **kw: name != "Пробные заявки"
        self.serve([self.row], TimeoutError("do not display"))
        self.assertEqual(self.http.post.call_count, 2)
        self.assertNotIn("do not display", str(self.st.error.call_args_list))
        self.st.error.assert_called_once()
        self.st.rerun.assert_not_called()
