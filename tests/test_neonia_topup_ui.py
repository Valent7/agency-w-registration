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
