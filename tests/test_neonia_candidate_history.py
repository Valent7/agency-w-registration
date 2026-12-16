from unittest.mock import patch

import stagirite_center as stagirite
import telegram_scout_worker as storage


def test_candidate_history_filters_unrelated_tasks_and_follows_next_page():
    first = [{"id": str(i), "result": {}} for i in range(100)]
    earlier = {
        "id": "older-batch",
        "result": {"weekly_goal": {"daily_batches": {
            "2026-12-10": {"candidate_ids": [123], "approved_ids": [456]},
            "2026-12-11": {"candidate_ids": [789]},
        }}},
    }
    with patch.object(stagirite, "_db_available", return_value=True), \
         patch.object(storage, "_sb_get", side_effect=[first, [earlier]]) as read:
        result = stagirite._shown_candidate_ids_for_stagirite(
            1, exclude_day="2026-12-11",
        )

    assert result == {123, 456}
    assert read.call_args_list[0].args[1]["task_kind"] == "in.(daily_candidates,meetings)"
    assert read.call_args_list[1].args[1]["id"] == "gt.99"


def test_mixed_daily_batch_keeps_only_new_ids_without_erasing_approvals():
    from datetime import datetime

    day = datetime.now(stagirite.BERLIN).date().isoformat()
    result = {"daily_candidate_feed": {"daily_batches": {
        day: {"source": "neonia_sequential_queue", "source_mode": "chats",
              "source_chat_id": 321, "source_signature": stagirite.source_signature("chats", 321),
              "candidate_ids": [123, 123, 456], "approved_ids": [123, 456]},
    }}}
    with patch.object(stagirite, "_active_weekly_meeting_task", return_value={"id": "test", "result": result}), \
         patch.object(stagirite, "_shown_candidate_ids_for_stagirite", return_value={123}):
        batch = stagirite._ensure_weekly_candidates_for_neona(
            1, saved_preference=("chats", 321),
        )

    assert batch["candidate_ids"] == [456]
    assert batch["approved_ids"] == [123, 456]
    assert not batch["complete"]


def test_today_feed_precedes_empty_duplicate_and_unrelated_panel_tasks():
    row = {"id": "saved", "task_kind": "daily_candidates", "result": {}}
    with patch.object(stagirite, "_db_available", return_value=True), \
         patch.object(stagirite, "_load_tasks", side_effect=AssertionError), \
         patch.object(stagirite, "_save_task", side_effect=AssertionError), \
         patch.object(storage, "_sb_get", return_value=[row]) as read:
        assert stagirite._daily_candidate_task(17) == row
        params = read.call_args.args[1]
        assert params["owner_telegram_id"] == "eq.17"
        assert params["task_kind"] == "eq.daily_candidates"
        assert any("daily_batches->" in key for key in params)
        assert stagirite._candidate_task_rows(17, "saved") == [row]
        assert read.call_args.args[1]["id"] == "eq.saved"


def test_reuse_prior_feed_and_do_not_create_when_read_fails():
    row = {"id": "prior", "task_kind": "daily_candidates"}
    with patch.object(stagirite, "_db_available", return_value=True), \
         patch.object(stagirite, "_save_task", side_effect=AssertionError), \
         patch.object(storage, "_sb_get", side_effect=[[], [row], stagirite.requests.Timeout()]):
        assert stagirite._daily_candidate_task(1) == row
        assert stagirite._daily_candidate_task(1) is None
