"""Offline regression: a calendar cancellation requires owner-scoped read-back."""
import ast
import re
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

def load_policy():
    path=Path(__file__).resolve().parents[1] / "neona_dialog_policy.py"
    tree=ast.parse(path.read_text(encoding="utf-8"))
    names=["_process_message_without_memory","_meeting_cancel_intent","_meeting_reschedule_intent","_meeting_cannot_attend_intent","_short_negative","_clear_meeting_context","_cancel_meeting_record"]
    funcs=[node for node in tree.body if isinstance(node,ast.FunctionDef) and node.name in names]
    assert set(node.name for node in funcs)==set(names)
    dummy=lambda *_: False
    ns={"re":re,"datetime":datetime,
        "requests":SimpleNamespace(patch=Mock()),
        "core":SimpleNamespace(UTC=timezone.utc,_headers=lambda *_: {},_is_simple_acknowledgement=dummy),
        "_update_ai_counterparty_context":lambda c,t:dict(c),
        "_scheduled_meeting_still_active":lambda *_:True,
        "_SCHEDULING_STAGES":{"scheduled","awaiting_confirmation"},
        "_is_ai_counterparty":dummy,"_self_contact_intent":dummy,"_commercial_intent":dummy,
        "objections":SimpleNamespace(classify_neona_reply=lambda *_:{})}
    exec(compile(ast.Module(body=funcs,type_ignores=[]),str(path),"exec"),ns)
    return ns

class CancelTest(unittest.TestCase):
    def setUp(self):
        self.ns=load_policy()
        self.req=self.ns["requests"].patch
        self.cfg=SimpleNamespace(supabase_url="https://synthetic.invalid",draft_only=False)
    def turn(self,text):
        return self.ns["_process_message_without_memory"](
            self.cfg, 42, "Synthetic owner", 123, "Synthetic contact", "",
            text, datetime.now(timezone.utc), {"stage":"scheduled","greeted":True,
                "context":{"meeting_id":"meeting-1","meeting_format":"Zoom"}})
    def valid(self):return {"id":"meeting-1","owner_telegram_id":42,"status":"Отменена"}
    def test_confirmed_cancel_is_scoped_and_only_then_clears(self):
        for text in ("отменить встречу","нет","не смогу"):
            self.req.reset_mock()
            response=Mock()
            response.json.return_value=[self.valid()]
            self.req.return_value=response
            reply,stage,greeted,context=self.turn(text)
            self.assertEqual(stage,"idle")
            self.assertNotIn("meeting_id",context)
            self.req.assert_called_once()
            self.assertEqual(self.req.call_args.kwargs["params"],{"id":"eq.meeting-1","owner_telegram_id":"eq.42"})
    def test_failure_empty_wrong_owner_or_status_keeps_meeting(self):
        for text in ("отменить встречу","нет","не смогу"):
            for mode in ("timeout","empty","wrong_owner","wrong_id","wrong_status"):
                self.req.reset_mock(side_effect=True,return_value=True)
                response=Mock()
                if mode=="timeout": response.raise_for_status.side_effect=TimeoutError()
                response.json.return_value={"empty":[],"wrong_owner":[{**self.valid(),"owner_telegram_id":43}],
                    "wrong_id":[{**self.valid(),"id":"different"}],"wrong_status":[{**self.valid(),"status":"Подтверждена"}]}.get(mode,[self.valid()])
                self.req.return_value=response
                reply,stage,greeted,context=self.turn(text)
                self.assertEqual(stage,"scheduled",(text,mode))
                self.assertEqual(context["meeting_id"],"meeting-1")
                self.assertIn("не удалось подтвердить отмену",reply)
                self.assertNotIn("meeting_cancelled_by_contact",context)
    def test_draft_never_writes(self):
        self.cfg.draft_only=True
        reply,stage,greeted,ctx=self.turn("отменить встречу")
        self.req.assert_not_called()
        self.assertEqual(stage,"scheduled")
        self.assertEqual(ctx["meeting_id"],"meeting-1")
