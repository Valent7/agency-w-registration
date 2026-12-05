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
