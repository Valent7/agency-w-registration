import unittest
from unittest.mock import patch

from neona_telegram_contact_boundaries import DialogError, check_telegram_outreach_allowed
from neonia_pilot_daily import _exclude_closed_story_authors


class TelegramCabinetBoundaries(unittest.TestCase):
    def test_sending_checks_current_state_for_exact_owner_and_recipient(self):
        with patch("telegram_scout_worker._sb_get", return_value=[
            {"stage": "contact_closed", "context": {"contact_boundary": "do_not_contact"}},
        ]) as read:
            with self.assertRaises(DialogError):
                check_telegram_outreach_allowed(11, 22, read)
            self.assertEqual(read.call_args.args[1]["owner_telegram_id"], "eq.11")
            self.assertEqual(read.call_args.args[1]["contact_telegram_id"], "eq.22")

    def test_prepared_story_recommendations_filter_closed_contacts(self):
        with patch("telegram_scout_worker._sb_get", return_value=[
            {"contact_telegram_id": 22, "stage": "contact_closed", "context": {}},
        ]):
            result = _exclude_closed_story_authors(11, {
                "recommendations": [{"telegram_id": 22}, {"telegram_id": 33}],
                "manual_review": [{"telegram_id": 22}],
            })
        self.assertEqual(result["recommendations"], [{"telegram_id": 33}])
        self.assertEqual(result["manual_review"], [])


def test_radar_delete_removes_only_the_selected_story_and_survives_rerun():
    from streamlit.testing.v1 import AppTest
    from neona_story_drafts import _eligible_story_authors
    from neonia_delegation_policy import PILOT_OWNER
    from telegram_stories_ui import _story_rotation_key

    owner = PILOT_OWNER
    first = {"telegram_id": 25, "story_id": 60, "name": "Убрать", "draft": {"reply": "Спасибо за историю!"}}
    second = {**first, "story_id": 61, "name": "Сохранить"}
    app = AppTest.from_string(
        "from telegram_stories_ui import render_telegram_stories_radar\n"
        f"render_telegram_stories_radar({owner})"
    )
    with patch("neonia_pilot_daily.load_story_reply_topics", return_value={
        "recommendations": [first, second],
    }), patch("neona_story_drafts.present_story_selection", side_effect=lambda owner, items: items), \
         patch("neona_story_drafts.daily_story_comment_totals", return_value=(0, 0)), \
         patch("telegram_stories_ui.persist_workspace_if_changed", return_value=True) as persist:
        app.run()
        app.button(key=f"telegram_story_reply_{owner}_25_60_dismiss").click().run()
        assert not app.exception
        assert [button.key for button in app.button if button.label == "Удалить"] == [
            f"telegram_story_reply_{owner}_25_61_dismiss",
        ]
        persist.assert_called_once_with(owner, force=True)
        history = app.session_state[_story_rotation_key(owner)]
        app.run()
        assert len([button for button in app.button if button.label == "Удалить"]) == 1

    with patch("telegram_scout_worker._workspace_state", return_value=({
        "story_rotation_history": history,
    }, "")), patch("stagirite_center.get_all_shown_candidate_ids_for_stagirite", return_value=[]), \
         patch("telegram_scout_worker._sb_get", return_value=[]):
        assert _eligible_story_authors(owner, [first, second]) == [second]


def test_stale_workspace_write_keeps_saved_story_dismissal():
    from workspace_persistence import QUEUE_FIELDS, _merge_search_queue

    tombstone = {"telegram_id": 25, "story_id": 60, "action": "dismissed", "at": "2026-12-08"}
    baseline = dict.fromkeys(QUEUE_FIELDS)
    local = {**baseline, "story_rotation_history": []}
    durable = {**baseline, "story_rotation_history": [tombstone]}
    assert _merge_search_queue(local, baseline, durable)["story_rotation_history"] == [tombstone]
