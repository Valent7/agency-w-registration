"""No Telegram network, real credentials or writes. Exercise the Streamlit panel."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from streamlit.testing.v1 import AppTest
import telegram_reconnect as tg


def sandbox():
    import streamlit as st
    import telegram_reconnect as tg
    s = st.session_state
    async def request(number):
        s["requests"] = s.get("requests", 0) + 1
        if s.get("throttle"):
            raise tg.FloodWaitError(None, capture=120)
        return {"pending_session":"temp", "phone_code_hash":"opaque",
                "delivery_type":"SentCodeTypeApp", "next_type":"sms", "timeout":30}
    async def check(phone, code, pending, hash_value):
        if code == "expired":
            raise tg.PhoneCodeExpiredError(None)
        if code == "wrong":
            raise tg.PhoneCodeInvalidError(None)
        if code == "2fa":
            return dict(needs_password=True, pending_session="encrypted")
        return {"telegram_id": 88 if code=="other" else 77, "session_string":"new"}
    async def password(pending, pw):
        if pw == "bad":
            raise tg.PasswordHashInvalidError(None)
        return {"telegram_id":77, "session_string":"new"}
    def save(uid, raw):
        if s.get("fail_write"):
            raise OSError("private detail")
        s["saved"] = raw
        return True
    s["ok"] = tg.render_work_telegram(77, request=request, code=check, password=password,
        encrypt=lambda value:"locked-"+value, decrypt=lambda value:value[7:],
        delivery=lambda ty:"код отправлен в Telegram", unavailable=lambda exc:False,
        load=lambda uid:s.get("saved","old"),save=save)


class Panel(unittest.TestCase):
    def setUp(self):
        self.a=AppTest.from_function(sandbox, default_timeout=10).run()
        self.assertFalse(self.a.exception)
        self.assertFalse(self.a.success)
        self.assertFalse(self.a.session_state["ok"])
        self.click("Подключить Telegram заново")

    def click(self, label):
        btn=next(b for b in self.a.button if b.label==label)
        btn.click().run()
        self.assertFalse(self.a.exception)

    def phone(self):
        self.a.text_input[0].set_value("+49 (123) 456-7890")
        self.click("Получить код")
        self.assertEqual(self.a.text_input[0].label,"Код подтверждения")

    def code(self, value):
        self.a.text_input[0].set_value(value)
        self.click("Подтвердить код")

    def test_desktop(self):
        async def scan(uid, api, draw):
            draw(tg._qr_image("tg://login?token=demo"))
            return dict(telegram_id=uid, session_string="new")
        with patch.object(tg, "_scan", side_effect=scan):
            self.click("Показать QR-код для входа с компьютера")
        self.assertTrue(self.a.success)
        self.assertNotIn("requests", self.a.session_state)

    def test_desktop_password(self):
        with patch.object(tg, "_scan", return_value=dict(needs_password=True, pending_session="opaque")):
            self.click("Показать QR-код для входа с компьютера")
        self.assertEqual(self.a.text_input[0].label,"Пароль Telegram")
        self.a.text_input[0].set_value("ok")
        self.click("Завершить подключение")
        self.assertTrue(self.a.success)
        self.assertNotIn("requests",self.a.session_state)

    def test_mobile(self):
        self.phone()
        self.code("valid")
        self.assertEqual(self.a.session_state["saved"], "new")
        self.assertTrue(self.a.session_state["ok"])
        self.assertTrue(self.a.success)
        self.assertEqual(self.a.session_state["requests"],1)
        self.a.run()
        self.assertFalse(self.a.success)

    def test_two_factor(self):
        self.phone()
        self.code("2fa")
        self.assertEqual(self.a.text_input[0].label,"Пароль Telegram")
        self.a.text_input[0].set_value("bad")
        self.click("Завершить подключение")
        self.assertTrue(self.a.warning)
        self.a.text_input[0].set_value("ok")
        self.click("Завершить подключение")
        self.assertTrue(self.a.success)
        self.assertEqual(self.a.session_state["requests"],1)

    def test_wrong_code(self):
        self.phone()
        self.code("wrong")
        self.assertTrue(self.a.warning)
        self.code("valid")
        self.assertTrue(self.a.success)

    def test_expired_code(self):
        self.phone()
        self.code("expired")
        self.assertTrue(self.a.warning)
        self.assertFalse(self.a.text_input)
        self.assertNotIn("saved",self.a.session_state)

    def test_wrong_account(self):
        self.phone()
        self.code("other")
        self.assertIn("другой аккаунт", self.a.warning[0].value)
        self.assertNotIn("saved",self.a.session_state)

    def test_cancel_does_not_reset_deadline(self):
        self.phone()
        self.click("Отменить")
        self.assertNotIn("saved",self.a.session_state)
        self.click("Подключить Telegram заново")
        self.assertFalse(self.a.text_input)
        self.assertNotIn("pending",self.a.session_state["work_telegram_77"])

    def test_no_second_code_on_write_error(self):
        self.phone()
        self.a.session_state["fail_write"]=True
        self.code("valid")
        self.assertNotIn("private detail", self.a.warning[0].value)
        self.a.session_state["fail_write"]=False
        self.click("Повторить сохранение")
        self.assertTrue(self.a.success)
        self.assertEqual(self.a.session_state["requests"],1)

    def test_flood(self):
        self.a.session_state["throttle"]=True
        self.a.text_input[0].set_value("+491234567890")
        self.click("Получить код")
        self.assertFalse(self.a.text_input)
        self.assertTrue(self.a.warning)

    def test_invalid_number(self):
        self.a.text_input[0].set_value("123")
        self.click("Получить код")
        self.assertTrue(self.a.warning)
        self.assertNotIn("requests",self.a.session_state)


class QR(unittest.IsolatedAsyncioTestCase):
    async def scan(self, result):
        self.c=AsyncMock()
        self.c.session=Mock()
        self.c.session.save.return_value="new"
        self.ready=False
        async def wait():
            self.ready=True
            await asyncio.sleep(.01)
            if isinstance(result,Exception):
                raise result
            return result
        self.c.qr_login.return_value=SimpleNamespace(url="tg://login?token=test",wait=wait)
        def draw(image):
            self.assertTrue(self.ready)
            self.assertTrue(image.startswith("data:image/png;base64,"))
        with patch.object(tg,"TelegramClient",return_value=self.c):
            return await tg._scan(77,SimpleNamespace(credentials=lambda:(123,"test"),
                     encrypt=lambda s:"encrypted"),draw)

    async def test_scan(self):
        self.assertEqual((await self.scan(SimpleNamespace(id=77)))["telegram_id"],77)
        self.c.disconnect.assert_awaited_once()

    async def test_mismatch(self):
        self.assertTrue((await self.scan(SimpleNamespace(id=88)))["mismatch"])
        self.c.log_out.assert_awaited_once()
        self.c.disconnect.assert_awaited_once()

    async def test_password(self):
        self.assertEqual((await self.scan(tg.SessionPasswordNeededError(None)))["pending_session"], "encrypted")

    async def test_timeout(self):
        with self.assertRaises(asyncio.TimeoutError):
            await self.scan(asyncio.TimeoutError())
        self.c.disconnect.assert_awaited_once()


class Storage(unittest.TestCase):
    def test_expired_save(self):
        api=Mock()
        flow={"step":"save","expires":0}
        tg._save(77,api,flow)
        api.save.assert_not_called()

    def test_no_confirmation_without_readback(self):
        api=Mock()
        api.encrypt.return_value="opaque"
        api.save.return_value=True
        api.load.return_value="old"
        api.decrypt.return_value="fresh"
        flow={}
        tg._finish(77,api,flow,dict(telegram_id=77,session_string="fresh"))
        self.assertEqual(flow["step"],"save")
        self.assertFalse(flow.get("success"))

    def test_phone_format(self):
        self.assertEqual(tg.normalize_phone("0049 123-456 7890"),"+491234567890")
        with self.assertRaises(ValueError):
            tg.normalize_phone("0049-abcd")

    def test_password_after_request(self):
        flow={}
        tg._remember_code(flow,dict(needs_password=True,pending_session="opaque"),"+491234567890")
        self.assertEqual(flow["step"],"password")
        self.assertNotIn("phone",flow)
