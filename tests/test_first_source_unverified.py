"""Offline regression for manual first messages. Never connect to Telegram."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import neona_first_message_editor as editor


def first_transport(client):
    source = Path(__file__).resolve().parents[1] / "streamlit_app.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {"_resolve_first_outreach_entity", "send_telegram_first_message"}
    functions = [node for node in tree.body
                 if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
    assert {node.name for node in functions} == names
    ns = {
        "TelegramClient": lambda *_: client, "StringSession": lambda _: None,
        "load_telegram_session_from_supabase": lambda _: True,
        "get_telegram_api_credentials": lambda: (None, None),
        "_check_telegram_outreach_allowed": Mock(),
    }
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"), ns)
    return ns["send_telegram_first_message"]


class SourceCheckTests(unittest.TestCase):
    def setUp(self):
        self.row = {"state": "ready", "revision": 1, "hash": "old"}
        self.transition = Mock(return_value=True)
        self.claim = Mock()
        for obj, key, value in (
            (editor, "_get", Mock(return_value=None)),
            (editor.storage, "_encrypt_json", Mock(return_value="sealed")),
            (editor, "_transition", self.transition), (editor, "claim", self.claim),
        ):
            context = patch.object(obj, key, value)
            context.start()
            self.addCleanup(context.stop)

    def test_missing_group_is_terminal_without_dispatch_or_link(self):
        async def dialogs(*, limit):
            self.assertEqual(limit, 500)
            yield SimpleNamespace(is_group=False, entity=SimpleNamespace(id=3))
            yield SimpleNamespace(is_group=True, entity=SimpleNamespace(id=4))

        client = SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(), iter_dialogs=dialogs,
            is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(id=1)),
            get_entity=AsyncMock(), send_message=AsyncMock(),
        )
        send = first_transport(client)

        def transport(text):
            return asyncio.run(send(1, 2, "sample", text, 3, 5, preserve_text=True))

        with self.assertRaises(editor.SourceGroupUnverified):
            editor.send_reviewed(1, 2, self.row, "Пример?", transport)
        client.send_message.assert_not_called()
        client.get_entity.assert_not_called()
        client.disconnect.assert_awaited_once()
        self.assertEqual(self.transition.call_count, 2)
        _, _, intent, blocked = self.transition.call_args.args
        self.assertEqual(intent["state"], "sending")
        self.assertEqual(blocked["state"], "source_unverified")
        self.assertEqual(blocked["encrypted"], "sealed")
        self.assertNotIn("dispatched_at", blocked)
        self.assertNotIn("message_id", blocked)
        retry = Mock()
        with self.assertRaises(RuntimeError):
            editor.send_reviewed(1, 2, blocked, "Пример?", retry)
        retry.assert_not_called()
        self.claim.assert_called_once_with(1, 2, "send")

    def test_unknown_result_stays_locked_even_with_identical_error_text(self):
        for error in (TimeoutError(), RuntimeError(str(editor.SourceGroupUnverified()))):
            self.transition.reset_mock()
            with self.assertRaises(type(error)):
                editor.send_reviewed(1, 2, self.row, "Пример?", Mock(side_effect=error))
            self.transition.assert_called_once()
            self.assertEqual(self.transition.call_args.args[-1]["state"], "sending")

    def test_concurrent_change_never_forces_a_second_write(self):
        self.transition.side_effect = [True, False]
        transport = Mock(side_effect=editor.SourceGroupUnverified())
        with self.assertRaisesRegex(RuntimeError, "Повтор заблокирован"):
            editor.send_reviewed(1, 2, self.row, "Пример?", transport)
        transport.assert_called_once()
        self.assertEqual(self.transition.call_count, 2)

    def test_reopening_blocked_card_cannot_send(self):
        ui = Mock(session_state={})
        with patch.object(editor, "st", ui), patch.object(
            editor, "load_editor", return_value={**self.row, "state": "source_unverified",
                                                "encrypted": "sealed"}
        ), patch.object(editor.storage, "_decrypt_json", return_value={"text": "Пример?"}):
            transport = Mock()
            on_sent = Mock()
            editor.render_editor(1, 2, {}, Mock(), Mock(), Mock(), transport, on_sent)
        ui.warning.assert_called_once_with(str(editor.SourceGroupUnverified()))
        ui.form.assert_not_called()
        transport.assert_not_called()
        on_sent.assert_not_called()
