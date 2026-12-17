"""One selected Telegram conversation. No transport for sending messages."""
from datetime import datetime, timedelta, timezone
from neona_time_window import preview


def handoff_status(state):
    ctx = (state or {}).get("context") or {}
    if ((state or {}).get("stage") == "contact_closed" or ctx.get("contact_dialog_closed")
            or ctx.get("contact_boundary") in {"do_not_contact", "owner_only"}
            or ctx.get("telegram_followup_mode") == "closed"):
        return "closed"
    if ctx.get("telegram_owner_paused"):
        return "paused"
    if (ctx.get("channel") != "telegram" or ctx.get("telegram_followup_mode") != "allowed"
            or not ctx.get("confirmed_outbound_id")):
        return "unlinked"
    attempts = ctx.get("inbound_draft_attempts") or {}
    latest = max((int(k) for k in attempts if str(k).isdecimal()), default=0)
    if latest and latest >= int((state or {}).get("last_incoming_message_id") or 0):
        status = attempts[str(latest)].get("status")
        if status in {"attempted", "sending", "ready", "draft", "no_reply"}:
            return status
    return "linked"


LABEL = {
    "closed": "Сопровождение запрещено.",
    "paused": "Неона на паузе после вашего ручного сообщения.",
    "unlinked": "Сопровождение не подключено. Откройте «Продолжить диалог».",
    "attempted": "Обработка начата, результата пока нет. Проверьте переписку.",
    "sending": "Отправка не подтверждена. Проверьте Telegram перед повтором.",
    "ready": "Ответ подготовлен, отправка не подтверждена.",
    "draft": "Подготовлен черновик без отправки.",
    "no_reply": "Неона обработала входящее без ответа.",
    "linked": "Сопровождение разрешено.",
}


def attach(core, owner, peer, history, latest, name, now):
    """Explicit opt-in after a fresh owner message. Never replay a backlog."""
    from neonia_delegation_policy import PILOT_OWNER
    if owner != PILOT_OWNER or owner == peer or not history or not latest:
        raise ValueError("Недоступно")
    outgoing = latest[-1]
    if (history[-1] != outgoing or outgoing.get("direction") != "от владельца"
            or not outgoing.get("text") or int(outgoing.get("message_id") or 0) <= 0):
        raise ValueError("Переписка изменилась")
    stamp = datetime.fromisoformat(outgoing["date"])
    if not stamp.tzinfo or not timedelta(0) <= now - stamp <= timedelta(hours=48):
        raise ValueError("Нужно свежее исходящее")
    config = core.telegram_state_config()
    state = core._dialog_state(config, owner, peer)
    # Do not reset even a legacy boundary or an owner's takeover.
    if state is not None:
        raise ValueError("Уже есть состояние")
    core.register_confirmed_telegram_touch(
        owner, peer, outgoing["message_id"], outgoing["date"],
        {"first_message_sent_at": outgoing["date"], "recipient_name": name,
         "activated_by": "director_selected_dialog"}, new_only=True,
    )


def render(st, owner, peer, history, name, reload_selected):
    from neonia_delegation_policy import PILOT_OWNER
    if owner != PILOT_OWNER or not history:
        return
    import neona_telegram_dialogs as core
    try:
        state = core._dialog_state(core.telegram_state_config(), owner, peer)
    except Exception:
        st.warning("Не удалось проверить подключение диалога.")
        return
    status = handoff_status(state)
    st.caption(LABEL[status])
    if status == "closed" or core._telegram_followup_closed(state):
        return
    if status in {"unlinked", "paused"}:
        suggestion = preview(history)
        if suggestion:
            st.info("Черновик для вас. Ничего не отправлено.")
            st.code(suggestion, language=None)
    if state is not None:
        return
    if history[-1].get("direction") != "от владельца" or not history[-1].get("text"):
        st.caption("Чтобы передать следующие ответы Неоне, сначала ответьте сами и заново откройте диалог.")
        return
    st.caption("Только этот чат. Неона сможет автоматически отвечать на будущие сообщения. Старые ответы не отправятся.")
    if st.button("Подключить Неону к новым ответам в этом чате",
                 key=f"neona_attach_{owner}_{peer}_{history[-1]['message_id']}"):
        try:
            attach(core, owner, peer, history, reload_selected(), name, datetime.now(timezone.utc))
        except Exception:
            st.warning("Подключение не подтверждено. Проверьте последнее сообщение и откройте диалог заново.")
        else:
            st.success("Диалог передан Неоне для следующих ответов. Сообщений сейчас не отправлено.")
