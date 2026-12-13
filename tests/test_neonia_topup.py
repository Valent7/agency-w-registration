from datetime import datetime
from unittest.mock import patch
import pytest
import neonia_topup as top
import neonia_pilot_daily as daily

now = datetime(2026, 12, 13, 17, 24, tzinfo=top.MSK)


def test_separate_schedule_and_button():
    assert len({top.key(o,k) for o in (11,12) for k in (top.AUTO,top.MANUAL)}) == 4
    with patch.object(daily,"morning_access",return_value=True), patch.object(
            top.db,"_sb_post",side_effect=lambda table,row,**kw:[row]):
        assert top.save(11, top.AUTO, "12:01")["time"] == "12:01"
        assert top.save(11, top.AUTO)["next_msk"] is None
        assert top.save(11, top.MANUAL)["request"]


def test_next_local_time():
    assert top.next_time(now,"17:25") == "2026-12-13T17:25"
    assert top.next_time(now,"17:24") == "2026-12-14T17:24"
    assert top.next_time(now,"00:01") == "2026-12-14T00:01"


@pytest.mark.parametrize("kind,when,enabled,changed,expected",[
    (top.AUTO,"17:25",True,False,False),(top.AUTO,"17:24",True,False,True),
    (top.AUTO,"17:24",True,True,False),(top.AUTO,"17:23",False,False,False),
    (top.MANUAL,"17:23",True,False,True),(top.MANUAL,"16:01",True,False,False)])
def test_run_only_current_due_request(kind,when,enabled,changed,expected):
    row = {"id":top.key(11,kind),"owner_telegram_id":11,"task_kind":kind,"updated_at":"v1",
           "result":{"time":when,"request":"test","next_msk":"2026-12-13T"+when}}
    with patch.object(top.db,"_sb_get",return_value=[] if changed else [row]), \
         patch.object(top.db,"_sb_patch") as save, patch.object(daily,"morning_access",return_value=enabled), \
         patch.object(daily,"_channel",side_effect=lambda name,action,*a,**kw:action()) as claim, \
         patch.object(daily,"_director_morning_results",return_value={
             "partners":{"ok":True,"candidate_ids":[1,2]},"stories":{"found":4}}) as run:
        top.process(row,now)
    assert run.called == expected
    if expected:
        run.assert_called_once_with(owner_id=11)
        assert claim.call_args.kwargs["slot"] == (0 if kind == top.AUTO else "test")
        assert save.call_args.args[1]["updated_at"] == "eq.v1"
        result = save.call_args.args[2]["result"]
        assert "stories" not in result["last"] and result["last"]["people"] == 2
        assert result["next_msk"] == ("2026-12-14T17:24" if kind == top.AUTO else None)
