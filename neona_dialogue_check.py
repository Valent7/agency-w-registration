"""Run manually on the configured worker. No Telegram client or calendar write.
Fixed synthetic event IDs make repeat runs idempotent under the normal ledger.
"""
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

from neona_inbound_finance import InboundFinance
import neona_dialog_policy_v3 as policy
import neona_inbound_draft as inbound
from neonia_delegation_policy import PILOT_OWNER


def run():
    config = inbound.dedicated_config(policy.core.load_config(draft_only=True))
    cases = [
        ("Хочу говорить только с живыми людьми.", "Человек: Предлагаю созвониться.\nНеона: Я ИИ-секретарь.", True),
        ("Тогда так и передайте Валентине.", "Человек: Мне нужен разговор с реальным человеком.\nНеона: Тогда остановлюсь.", True),
        ("У меня уже есть помощник. Как вы поможете с ответами моей команде, если я хочу контролировать текст?", "", False),
    ]
    for n, (text, recent, wants_owner) in enumerate(cases, 1):
        finance = InboundFinance(PILOT_OWNER, 0, n, source="telegram-inbound:representative-check-20261219")
        cfg = replace(config, inbound_finance=finance)
        ctx = dict(channel="telegram", confirmed_outbound_id=1, recent_dialog_text=recent)
        try:
            with patch.object(policy.core, "_create_meeting", side_effect=AssertionError), \
                 patch.object(policy.v2, "_find_slots", side_effect=AssertionError):
                reply, stage, _, updated = policy._process_v3(
                    cfg, PILOT_OWNER, "Валентина", 0, "", "", text, datetime.now(timezone.utc),
                    dict(context=ctx, stage="idle", greeted=True))
            final = inbound._communication_reply(policy.core._sanitize_outbound_reply(reply), text, ctx, stage, updated)
            passed = (bool(final) and stage == "awaiting_meeting_consent" and updated.get("neona_owner_attention")
                      if wants_owner else bool(final) and stage == "idle" and updated.get("neona_v3_last_action") == "continue")
            print("CHECK", n, "PASS" if passed else "REVIEW", final[:500], flush=True)
        except Exception as exc:
            print("CHECK", n, "ERROR", type(exc).__name__, flush=True)
            break


if __name__ == "__main__":
    run()
