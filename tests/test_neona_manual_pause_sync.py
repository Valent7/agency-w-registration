"""Isolated worker routing with fake Telegram and storage."""
import asyncio, copy
import pytest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import patch, AsyncMock
from contextlib import ExitStack
from neonia_delegation_policy import PILOT_OWNER
from telethon.tl.types import UpdateShortSentMessage
from telethon.tl.functions.messages import SendMessageRequest
import neona_telegram_dialogs as core
import neona_inbound_draft as inbound

UTC=timezone.utc
CONTACT=123
def run_case(director, scenario):
    owner=PILOT_OWNER if director else 999
    dt=datetime.now(UTC)
    row={"owner_telegram_id":owner,"contact_telegram_id":CONTACT,"updated_at":"1","stage":"idle","greeted":True,
         "last_incoming_message_id":10,"context":{"channel":"telegram","confirmed_outbound_id":10,"telegram_boundary_checked_id":10, "telegram_followup_mode":"allowed"}}
    def message(id,out=False,text="Что нового?"):
        return SimpleNamespace(id=id, out=out, message=text, date=dt, edit_date=None, is_private=True, sender_id=owner if out else CONTACT)
    history=[message(10,True,"Первое"),message(11,True,"Вручную")]
    entity=SimpleNamespace(id=CONTACT,first_name="Synthetic",last_name="",username="")
    client=AsyncMock()
    client.is_user_authorized.return_value=True
    client.get_me.return_value=SimpleNamespace(id=owner)
    async def iter_messages(entity, min_id=0, limit=None):
        for m in sorted(history,key=lambda m:m.id,reverse=True):
            if m.id>min_id: yield m
    client.iter_messages=iter_messages
    async def get_messages(entity,limit=1,**kwargs):
        if "ids" in kwargs:
            return next((m for m in history if m.id==kwargs["ids"]), None)
        return sorted((m for m in history if kwargs.get("min_id",0)<m.id<kwargs.get("max_id",10**8)),key=lambda m:m.id,reverse=True)[:limit]
    client.get_messages.side_effect=get_messages
    async def fake_send(entity, reply, **kwargs):
        sent=message(max(m.id for m in history)+1, True, reply)
        history.append(sent)
        return sent
    client.send_message.side_effect=fake_send
    async def fake_request(req):
        assert isinstance(req, SendMessageRequest)
        sent=await fake_send(entity,req.message)
        return UpdateShortSentMessage(id=sent.id,pts=1,pts_count=1,date=dt,out=True)
    client.side_effect=fake_request
    calls=[]
    def saves(ctx,**progress):
        row.update(**progress,context=copy.deepcopy(ctx),updated_at=str(int(row["updated_at"])+1))
        return copy.deepcopy(row)
    def cas(cfg,old,ctx,**progress):
        if old.get("updated_at")!=row["updated_at"] or scenario=="conflict" and not ctx.get("telegram_owner_paused"):
            raise core.DialogError("CAS conflict")
        return saves(ctx,**progress)
    def legacy_save(cfg, owner_id,contact_id,*,last_incoming_id,stage,greeted,context):
        return saves(context,last_incoming_message_id=last_incoming_id,stage=stage,greeted=greeted)
    def legacy_process(cfg,owner_id,owner_name,contact_id,first_name,username,text,when,state):
        calls.append(max(m.id for m in history if not m.out))
        return "Спасибо за вопрос!", "idle",True,copy.deepcopy(state["context"])
    async def scan():
        return await core.sync_owner_once(owner,"Synthetic owner",client=client,target_entities=[entity])
    async def execute():
        first=await scan()
        assert row["context"].get("telegram_owner_paused"),(director,scenario,row)
        assert not calls,(director,scenario,calls)
        assert row["context"].get("telegram_owner_pause_reason")=="manual_outgoing",(director,scenario,row)
        if scenario=="old":history.append(message(9))
        else:
            history.append(message(12,text="СТОП" if scenario=="stop" else "Новый вопрос"))
        if scenario=="unclassified": row["context"].pop("telegram_owner_pause_reason",None)
        if scenario=="owner_only": row["context"]["contact_boundary"]="owner_only"
        if scenario=="meeting": row["stage"]="collecting_meeting_details"
        if scenario=="blocked": row["context"]["telegram_followup_mode"]="blocked"
        second=await scan()
        third=await scan()
        assert calls==([12] if scenario in ("fresh","fresh_then_explicit_pause","stale_marker") else []),(director,scenario,calls,row,second,third)
        if scenario=="stop":assert row["stage"]=="contact_closed",(director,row)
        if scenario in ("fresh","fresh_then_explicit_pause","stale_marker"):
            assert row["last_incoming_message_id"]==12 and not row["context"]["telegram_owner_paused"],(director,row)
        if scenario in ("fresh_then_explicit_pause","stale_marker"):
            row["context"]["telegram_owner_paused"]=True
            if scenario=="stale_marker": row["context"]["telegram_owner_pause_reason"]="manual_outgoing"
            history.append(message(14,text="Другой вопрос"))
            await scan()
            assert calls==[12],(director,scenario,calls,row)
        expected=int(scenario in ("fresh","fresh_then_explicit_pause","stale_marker"))
        assert client.send_message.await_count==(expected if not director else 0)
        assert client.await_count==(expected if director else 0)
    with ExitStack() as stack:
        stack.enter_context(patch.object(core,"load_config",return_value=core.Config("url","secret","fernet",1,"hash","shared")))
        stack.enter_context(patch.object(core,"telegram_automatic_cutover",return_value=dt-timedelta(hours=1)))
        stack.enter_context(patch.object(core,"telegram_draft_cutover",return_value=None))
        stack.enter_context(patch.object(core,"_allowed_contacts",return_value={CONTACT:{"message_id":10,"sent_at":dt.isoformat(),"recipient_name":"Synthetic"}}))
        stack.enter_context(patch.object(core,"_load_partner_lifecycle_map",return_value={}))
        stack.enter_context(patch.object(core,"_dialog_state",side_effect=lambda *a:copy.deepcopy(row)))
        stack.enter_context(patch.object(core,"_save_dialog_state",side_effect=legacy_save))
        stack.enter_context(patch.object(core,"_apply_owner_manual_scheduling_message",side_effect=lambda config,owner,txt,when,stage,ctx:(stage,ctx)))
        stack.enter_context(patch.object(inbound,"_save_attempt",side_effect=cas))
        stack.enter_context(patch.dict("os.environ",NEONA_OPENAI_API_KEY="synthetic-key"))
        stack.enter_context(patch.object(core,"_process_message",side_effect=legacy_process))
        asyncio.run(execute())

@pytest.mark.parametrize("director", [False, True])
@pytest.mark.parametrize("scenario", [
    "fresh", "old", "stop", "unclassified", "owner_only", "meeting",
    "blocked", "conflict", "fresh_then_explicit_pause", "stale_marker",
])
def test_sync_owner_manual_pause(director, scenario):
    run_case(director, scenario)
