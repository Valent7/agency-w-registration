from contextlib import nullcontext
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo
import pytest
import neonia_pilot_daily as daily
import neona_story_drafts as drafts


@pytest.mark.parametrize("hour,minute,slot", [(3,59,None),(4,0,0),(4,45,0),(5,30,0),(6,0,None)])
def test_isolated_slots(hour, minute, slot):
    now = datetime(2026,12,13,hour,minute,tzinfo=ZoneInfo("Europe/Moscow"))
    attempts = []
    def read(table, params):
        if table == daily.TASK_TABLE:
            return [{"owner_telegram_id": 28, "status": "Выполнено", "result": {"status":"partial"}},
                    {"owner_telegram_id": 25, "status": "Выполнено", "result": {"status":"completed"}},
                    {"owner_telegram_id": 26, "status": "В работе", "result": {}}]
        if table == "agency_members":
            return [{"telegram_id": i, "status": "'active'"} for i in [23,23,24,25,26,27,28]]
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
            {"owner_id":daily.PILOT_OWNER},{"owner_id":23}]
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


def test_public_handles_skip_prior_ids_and_renamed_duplicates():
    from neonia_selected_source import _public_handles
    state = {"candidates": [{"telegram_id":1, "username":"old_name"}],
             "contacts": [{"telegram_id":i, "is_owner_contact":True, "username":name}
                          for i,name in enumerate(["first","old_name","OLD_NAME","","fresh_name","@Fresh_Name"],1)]}
    assert _public_handles(state, {1}) == [(5,"fresh_name")]


@pytest.mark.parametrize("mode,chat", [("contacts",None), ("chats",12)])
def test_respects_owner_source(mode, chat):
    import stagirite_center as center
    import neonia_selected_source as source
    with patch.object(daily.telegram, "_workspace_state", return_value=(
            {"daily_source_mode":mode,"selected_source_chat":chat}, "version")), \
         patch.object(source,"selected_search_lock",return_value=nullcontext()), \
         patch.object(center,"_ensure_weekly_candidates_for_neona") as run:
        center.ensure_weekly_candidates_for_neona(23, force_prepare=True, morning=True)
        assert run.call_args.args[1] == (source.prepare_saved_chat if chat else source.prepare_public_contacts)
        assert run.call_args.kwargs["saved_preference"] == (mode,chat)


def test_contact_verifies_id_before_reading_bio_and_ignores_empty_profile():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from telethon.tl.types import User, UserStatusRecently
    import neonia_selected_source as src
    client = AsyncMock()
    client.get_me.return_value = SimpleNamespace(id=23)
    client.get_entity.side_effect = [User(id=i, username=name, first_name="Test", status=UserStatusRecently())
                                     for i,name in [(99,"renamed"),(2,"empty"),(3,"found")]]
    client.side_effect = [SimpleNamespace(full_user=SimpleNamespace(about=bio)) for bio in
                          ["", "Я предприниматель, владелец бизнеса по обучению партнёров"]]
    with patch.object(src, "TelegramClient", return_value=client), patch.object(src, "StringSession"), \
         patch.object(src.storage,"_telegram_api_credentials",return_value=(0,"")):
        cards, cursor = asyncio.run(src._public_contact_cards(23,"",[(1,"renamed"),(2,"empty"),(3,"found")],
                                    src._approved_activities({"summary":"владелец бизнеса"}),5))
    assert cursor == 3 and client.await_count == 2
    assert [card["telegram_id"] for card in cards] == [3]
    assert cards[0]["business_evidence"] == ["https://t.me/found"]


def test_morning_never_reads_stories_even_on_telegram_failure():
    with patch.object(daily.telegram, "_workspace_state",side_effect=RuntimeError), \
         patch.object(drafts,"run_daily_stories",side_effect=AssertionError) as radar:
        result = daily._director_morning_results()
        radar.assert_not_called()
        assert "stories" not in result and "stories" not in daily.CHANNELS
