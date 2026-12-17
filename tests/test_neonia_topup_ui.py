from datetime import time
from unittest.mock import patch
from streamlit.testing.v1 import AppTest
import neonia_topup as top


def test_time_manual_request_and_disable_are_independent():
    rows = {}
    def store(table,row,**kw):
        assert row["owner_telegram_id"] == 11
        rows[row["task_kind"]] = row
        return [row]
    app = AppTest.from_string("import streamlit as st\nfrom neonia_topup import render\nrender(st,11,'neona')")
    with patch("neonia_pilot_daily.morning_access",return_value=True), \
         patch.object(top.db, "_sb_get", side_effect=lambda *a:list(rows.values())), \
         patch.object(top.db, "_sb_post",side_effect=store):
        app.run()
        assert not app.exception and not rows
        app.checkbox[0].check()
        app.time_input[0].set_value(time(18,37))
        app.button[0].click().run()
        assert rows[top.AUTO]["result"]["time"] == "18:37"
        app.button[1].click().run()
        assert app.button[1].disabled and rows[top.MANUAL]["result"]["request"]
        app.checkbox[0].uncheck()
        app.button[0].click().run()
        assert rows[top.AUTO]["result"]["next_msk"] is None
        assert rows[top.MANUAL]["result"]["next_msk"]


def test_director_health_and_candidate_preview_without_sending():
    from neonia_delegation_policy import PILOT_OWNER
    report = {"result":{"channel":"access_check", "status":"checked",
        "vk":{"wall.get":"ok","wall.getComments":"ok","oauth_expiry":"2026-01-01T10:00:00+00:00"},
        "instagram":{"identity":True,"radar":False},"models":{"catalog_http":200}}}
    app = AppTest.from_string("""
import streamlit as st
from neonia_topup import render_director_health
from neonia_delegation_policy import PILOT_OWNER
from neonia_selected_source import render_candidate_card
render_director_health(st, PILOT_OWNER)
render_candidate_card(st,dict(source_type='telegram_chat', first_name='Анна', name='Анна',
    username='test_example', audience_segment='Сетевой бизнес',
    business_evidence=['https://t.me/test_example/10']),owner_name='Валентина')
""")
    with patch.object(top.db, "_sb_get",return_value=[report]) as get:
        app.run()
        assert get.call_args.args[1]["owner_telegram_id"] == f"eq.{PILOT_OWNER}"
    assert not app.exception
    assert "Поиск Instagram" in app.warning[0].value
    assert any("Анна, здравствуйте!" in el.value for el in app.text)
    assert not app.button


def test_recover_only_missing_owner_cards_and_skip_sent():
    cards = {1:{"name":"kept"}}
    state = {"candidates":[{"telegram_id":i} for i in range(1,7)]}
    with patch.object(top.db,"_workspace_state",return_value=(state,"version")), \
         patch.object(top.db,"_blocked_ids",return_value={2}), patch.object(top.db,"_sent_ids",return_value={4}):
        top.recover_daily_cards(17,{"candidate_ids":[1,2,3,4,5]},cards,{3})
    assert cards == {1:{"name":"kept"},5:{"telegram_id":5}}


def test_catalog_is_director_only_and_requests_coalesce():
    from neonia_delegation_policy import PILOT_OWNER
    from neona_telegram_contact_boundaries import excluded_telegram_contacts
    assert 55 in excluded_telegram_contacts(PILOT_OWNER,lambda *a:[dict(contact_telegram_id=55,stage="contact_closed")])
    with patch.object(top.db, "_sb_get",return_value=[{"result":{"next_msk":"pending"}}]) as get, patch.object(top,"save") as save:
        top.render_catalog(None,11)
        get.assert_not_called()
        assert top.request_director_scan(PILOT_OWNER)["ok"]
        save.assert_not_called()


def test_director_extra_five_visible_after_daily_goal():
    from neonia_delegation_policy import PILOT_OWNER
    app = AppTest.from_string("import streamlit as st\nfrom neonia_topup import render\nrender(st,"+str(PILOT_OWNER)+",'neona')")
    with patch.object(top,'render_catalog'), patch.object(top,'current_batch',return_value={'candidate_ids':[1,2,3,4,5]}), patch.object(top.db,'_sb_get',return_value=[]), patch.object(top,'request_director_scan',return_value={'ok':True,'message':'OK'}) as send:
        app.run()
        assert not app.exception
        assert app.button[0].label == '🔄 Добрать ещё 5'
        app.button[0].click().run()
        send.assert_called_once_with(PILOT_OWNER)
