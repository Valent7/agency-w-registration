from unittest.mock import Mock, patch

import neona_first_message_editor as editor
from test_neona_first_message_quality import load_editor_functions


def test_single_control_attempt_does_not_retry_invalid_provider_output():
    context = load_editor_functions()
    provider = Mock(return_value="")
    context.update(ask_neona_draft=provider, build_neona_first_message_system_prompt=lambda _: "core",
                   choose_neona_magnet=lambda _: "", finalize_neona_first_message=lambda *args: "")
    # Rebind because the loader returns the original function namespace.
    try:
        context["generate_neona_first_message"]("Директор", {}, {"telegram_id": 1}, single_call=True)
    except RuntimeError as exc:
        assert "Автоповтор отключён" in str(exc)
    else:
        raise AssertionError("an empty response must fail")
    provider.assert_called_once()
    assert provider.call_args.kwargs["max_output_tokens"] == 700


def test_same_action_cannot_claim_twice():
    with patch.object(editor.storage, "_sb_post", side_effect=[[{}], []]) as reserve:
        editor.claim(1, 2, "initial")
        try:
            editor.claim(1, 2, "initial")
        except RuntimeError as exc:
            assert "Повторный запрос заблокирован" in str(exc)
        else:
            raise AssertionError("duplicate claim was accepted")
        assert reserve.call_args_list[0] == reserve.call_args_list[1]


def test_stale_send_cannot_reach_transport():
    transport = Mock()
    row = {"state": "ready", "revision": 4, "hash": "old"}
    with patch.object(editor, "_get", return_value=None), patch.object(
        editor, "_transition", return_value=[]
    ), patch.object(editor.storage, "_encrypt_json", return_value="encrypted"):
        try:
            editor.send_reviewed(1, 2, row, "Старая версия", transport)
        except RuntimeError as exc:
            assert "устаревшая редакция" in str(exc)
        else:
            raise AssertionError("an old revision cannot be sent")
    transport.assert_not_called()


def test_explicit_send_transmits_exact_form_text_and_persists_receipt():
    transport = Mock(return_value={"message_id": 1212, "sent_at": "2026-12-05T12:00:00Z"})
    text = "Проверенный текст  \n  с пробелами."
    row = {"state": "ready", "revision": 4, "hash": "saved"}
    with patch.object(editor, "_get", return_value=None), patch.object(
        editor, "_transition", return_value=[{}]
    ) as update, patch.object(editor, "claim"), patch.object(
        editor.storage, "_encrypt_json", side_effect=lambda data: data
    ):
        result = editor.send_reviewed(1, 2, row, text, transport)
    assert result["message_id"] == 1212
    transport.assert_called_once_with(text)
    assert update.call_args_list[0].args[3]["encrypted"]["text"] == text
    assert update.call_args_list[1].args[3]["state"] == "sent"


def test_edit_form_never_calls_transport_and_blocks_send_with_pending_instruction():
    from streamlit.testing.v1 import AppTest
    app = AppTest.from_string("""
from neona_first_message_editor import render_editor
from unittest.mock import Mock
def revise(original, instruction):
    return original + " " + instruction
render_editor(1, 2, {"message":"Исходное сообщение"}, lambda *args,**kwargs: None, revise,
              lambda text: None, Mock(side_effect=AssertionError("transport called")), lambda *args: None)
""")
    row = {"state": "ready", "revision": 1, "hash": "test", "encrypted": {"text": "Исходное сообщение"}}
    with patch.object(editor, "load_editor", side_effect=lambda *args: row), patch.object(
        editor.storage, "_decrypt_json", side_effect=lambda data: data
    ), patch.object(editor, "claim"), patch.object(editor, "send_reviewed") as send, patch.object(
        editor, "save_revision", side_effect=lambda _,__,old,text: row.update(
            revision=old["revision"]+1, encrypted={"text":text}) or row
    ):
        app.run()
        app.text_area[1].set_value("Уточнить")
        app.button[1].click().run()
        assert "Сообщение не отправлено" in app.warning[0].value
        app.button[0].click().run()
        assert app.text_area[0].value == "Исходное сообщение Уточнить"
        app.run()
        send.assert_not_called()
        assert not app.exception


def test_voice_wishes_are_saved_without_accessing_send_transport():
    from types import SimpleNamespace
    from streamlit.testing.v1 import AppTest
    app = AppTest.from_string("""
from neona_first_message_editor import render_owner_chat
render_owner_chat(1, None, None)
""")
    audio = SimpleNamespace(getvalue=lambda: b"synthetic audio", type="audio/wav")
    with patch.object(editor, "read_wishes", return_value="Доброжелательный тон."), patch.object(
        editor, "save_wishes", return_value=[{}]
    ) as save, patch.object(editor, "claim") as claim, patch.object(
        editor.st, "audio_input", return_value=audio
    ), patch.object(editor, "send_reviewed") as send, patch.object(
        editor, "transcribe_instruction", return_value="Писать коротко."
    ) as transcribe:
        app.run()
        assert not save.called
        assert app.button[0].label == "Отправить задание Неоне"
        app.checkbox[0].check()
        app.button[0].click().run()
        transcribe.assert_called_once_with(b"synthetic audio", "audio/wav")
        claim.assert_called_once()
        save.assert_called_once_with(1, "Доброжелательный тон.\nПисать коротко.")
        send.assert_not_called()
        assert not app.exception


def test_chat_answers_written_task_with_wishes_without_overwriting_them():
    from streamlit.testing.v1 import AppTest
    app = AppTest.from_string("""
from neona_first_message_editor import render_owner_chat
def reply(system, context, *, project_key_env):
    assert project_key_env == "NEONA_OPENAI_API_KEY"
    assert "Доброжелательный тон." in context
    assert "Подготовь план." in context
    return "План готов."
render_owner_chat(1, reply, lambda *args: None)
""")
    with patch.object(editor, "read_wishes", return_value="Доброжелательный тон."), patch.object(
        editor, "save_wishes"
    ) as save, patch.object(editor, "send_reviewed") as send:
        app.run()
        app.text_area[0].set_value("Подготовь план.")
        app.button[0].click().run()
        assert app.chat_message[1].markdown[0].value == "План готов."
        save.assert_not_called()
        send.assert_not_called()
        assert not app.exception


def test_confirmed_legacy_send_blocks_all_retries():
    transport = Mock()
    with patch.object(editor, "_get", return_value={"action": "send"}):
        try:
            editor.send_reviewed(1, 2, {"state": "ready"}, "Любой текст", transport)
        except RuntimeError as exc:
            assert "Повтор заблокирован" in str(exc)
        else:
            raise AssertionError("a previous send was not recognized")
    transport.assert_not_called()
