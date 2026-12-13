from contextlib import nullcontext
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
import pytest
import neonia_pilot_daily as daily
import neona_story_drafts as drafts


@pytest.mark.parametrize("hour,minute,slot", [(3,59,None),(4,0,0),(4,45,1),(5,30,2),(6,0,None)])
def test_isolated_slots(hour, minute, slot):
    now = datetime(2026,12,13,hour,minute,tzinfo=ZoneInfo("Europe/Moscow"))
    attempts = []
    def read(table, params):
        if table == daily.TASK_TABLE:
            return [{"owner_telegram_id": 25, "status": "Выполнено", "result": {"status":"completed"}},
                    {"owner_telegram_id": 26, "status": "В работе", "result": {}}]
        if table == "agency_members":
            return [{"telegram_id": i, "status": "'active'"} for i in [23,23,24,25,26,27]]
        if table == "partner_activations":
            return [{"status": "pending" if params["telegram_id"] == "eq.24" else "confirmed"}]
        assert table == "telegram_sessions"
        return [] if params["telegram_id"] == "eq.27" else [{}]
    def claim(name, action, day, *, owner_id, slot):
        attempts.append((owner_id, slot))
        result = action()
        if owner_id == 27:
            assert result["error"] == "telegram_session_missing"
        return result
    with patch.object(daily.telegram, "_sb_get", side_effect=read), patch.object(daily, "_channel", side_effect=claim), \
         patch.object(daily, "_director_morning_results", return_value={"status":"partial"}) as run:
        daily.morning_cycle(now)
    assert attempts == ([] if slot is None else [(daily.PILOT_OWNER,slot),(23,slot),(27,slot)])
    if attempts:
        assert [c.kwargs for c in run.call_args_list] == [
            {"owner_id":daily.PILOT_OWNER,"prepare_comments":True},{"owner_id":23,"prepare_comments":False}]
    assert len({daily._run_filters("director_morning", now.date(), owner, s)["id"]
                for owner in [23,24] for s in range(3)}) == 6


def test_free_partner_keeps_scanning_after_empty_page():
    items = [{"telegram_id": i, "draft": {}} for i in range(1,6)]
    with patch.object(daily, "morning_access", return_value=True), \
         patch("neonia_selected_source.selected_search_lock", return_value=nullcontext()), \
         patch.object(drafts,"load_story_reply_topics",side_effect=[{},{"recommendations":items}]), \
         patch.object(drafts,"present_story_selection",side_effect=lambda owner, rows: rows), \
         patch.object(drafts,"_scan_next_stories",side_effect=[
             {"recommendations":[], "next_state":"next"},{"recommendations":items,"next_state":None}]) as scan, \
         patch.object(drafts,"prepare_selected_replies",side_effect=AssertionError), \
         patch.object(drafts,"_reserve",side_effect=AssertionError):
        report = drafts.run_daily_stories(23, prepare_comments=True)
    assert [c.args[2] for c in scan.call_args_list] == [None,"next"]
    assert report["found"] == 5 and report["ready"] == 0


def test_partner_exclusions():
    with patch.object(drafts.storage,"_workspace_state",return_value=({"sent_log":[1]},None)), \
         patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite",return_value=[2]), \
         patch.object(drafts.storage,"_sb_get",return_value=[]):
        assert drafts._eligible_story_authors(23,[{"telegram_id":i,"story_id":9} for i in [1,2,3]]) == [
            {"telegram_id":3,"story_id":9}]
