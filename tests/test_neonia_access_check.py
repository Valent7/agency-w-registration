from unittest.mock import patch, Mock
import neonia_pilot_daily as daily
import requests


def test_restricted_vk_and_expiring_instagram_do_not_expose_tokens(monkeypatch):
    monkeypatch.setenv("VK_SERVICE_TOKEN", "test-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "test-secret")
    def read(table, params):
        assert params["owner_telegram_id"] == f"eq.{daily.PILOT_OWNER}"
        return {"agency_vk_sources":[{"community_id":12}],
                "agency_instagram_connections":[{"instagram_account_id":"42", "token_expires_at":"soon",
                                                  "access_token_encrypted":"encrypted"}]}.get(table, [])
    wall, denied = Mock(), Mock()
    wall.json.return_value = {"response":{"items":[{"id":99}]}}
    denied.json.return_value = {"error":{"error_code":1051}}
    with patch.object(daily.telegram, "_sb_get", side_effect=read), \
         patch.object(daily.telegram, "_decrypt_text", return_value="test-secret"), \
         patch("instagram_auth_tools.fetch_instagram_profile", return_value={"id":"13","user_id":"42"}), \
         patch("requests.post", side_effect=[requests.Timeout(), wall, denied]) as post, \
         patch("requests.get", return_value=Mock(status_code=200)), patch("time.sleep"):
        report = daily._director_access_check()
    assert report["vk"]["wall.getComments"] == "1051" and post.call_count == 3
    assert report["instagram"] == {"identity":True,"radar":False,"expires":"soon"}
    assert report["models"]["catalog_http"] == 200 and "test-secret" not in str(report)


def test_local_vk_uses_configured_sources_only_and_does_not_send():
    from neonia_delegation_policy import POLICY_MARKER
    profile = {"approved_marketing_core":POLICY_MARKER, "marketing_passport_version":85,
               "marketing_project_id":"test"}
    with patch("vk_scout_worker._load_target_profiles",return_value={daily.PILOT_OWNER:profile}), \
         patch.object(daily.telegram,"_sb_get",return_value=[{"member_code":"demo","first_name":"Тест"}]), \
         patch("vk_scout.scan_vk_delegation_sources",return_value={"sources_checked":2}) as scan, \
         patch("vk_scout.score_vk_candidates",return_value={}) as score, \
         patch("vk_quality_daily.ensure_quality_vk_assignments",return_value={}), \
         patch("vk_scout.load_today_vk_assignments",return_value=[]):
        assert daily._run_vk()["status"] == "shortfall"
        assert scan.call_args.kwargs["configured_only"]
        assert score.call_args.kwargs["local_delegation"]
        assert score.call_args.kwargs["ask_openai_fn"] is None


def test_additional_groups_require_public_attributable_evidence_and_exclude_history():
    import asyncio
    import neonia_selected_source as selected
    groups = [{"chat_id":1,"public_username":"first"},{"chat_id":2,"public_username":"other","title":"Other"}]
    import time
    authors = [{"telegram_id":i, "name":"Name", "username":f"name{i}", "source_chat_id":2,
                "professional_messages":[{"text":text,"timestamp":int(time.time()),"url":f"https://t.me/other/{i}"}]}
               for i,text in [(11,"Лидер команды сетевого бизнеса"),(12,"Спасибо"),(13,"Лидер команды сетевого бизнеса")]]
    with patch.object(selected.storage,"_discover_public_business_groups",return_value=groups), \
         patch.object(selected.storage,"_telegram_api_credentials",return_value=(1,"test")), \
         patch("neonia_chat_daily_worker._read_active_group_authors",return_value=(authors,3)) as read:
        cards, stats = asyncio.run(selected._additional_public_cards("test",1,{"summary":"Сетевой бизнес"},{11},set(),5))
    assert read.await_count == 1 and read.call_args.kwargs["public_only"]
    assert stats["additional_found"] == 1 and cards[0]["telegram_id"] == 13
    assert cards[0]["business_evidence"] == ["https://t.me/other/13"]


def test_public_wall_fallback_skips_closed_and_assigned():
    import time
    import vk_scout as vk
    people = [{"vk_user_id":n,"source_community_id":12,"can_write_private_message":True,
               "raw_profile":{"is_closed":n==2}} for n in (1,2,3)]
    post = {"url":"https://vk.com/wall3_5","text":"Я руководитель отдела. Обучаю новых партнёров.",
            "timestamp":int(time.time())}
    with patch.object(vk,"load_vk_sources",return_value=[{"community_id":12}]), \
         patch.object(vk,"_sb_get",return_value=[]), patch.object(vk,"_used_vk_ids",return_value={1}), \
         patch.object(vk,"_owner_processed_vk_ids",return_value=set()), \
         patch.object(vk,"fetch_vk_active_commenters",return_value={"members":people}), \
         patch.object(vk,"_read_vk_professional_posts",return_value=[post]) as read, \
         patch.object(vk,"save_vk_candidates",return_value=1), patch("time.sleep"):
        result = vk.scan_vk_delegation_sources(daily.PILOT_OWNER, configured_only=True)
    read.assert_called_once_with(3,expanded=True)
    assert result["active_context_ids"] == [3]


def test_wall_read_retries_transient_only():
    import vk_scout as vk
    with patch.object(vk,"_read_vk_professional_posts",side_effect=[vk.VKScoutError("VK API wall.get: 6 — slow"),[1]]) as read, patch("time.sleep"):
        assert vk._public_post_read(1) == ([1], "")
        assert read.call_count == 2
    for code, result in [(15,"private"), (5,"wall_5")]:
        with patch.object(vk,"_read_vk_professional_posts",side_effect=vk.VKScoutError(f"VK API wall.get: {code} — details")) as read:
            assert vk._public_post_read(1) == ([],result)
            assert read.call_count == 1


def test_followup_skips_first_groups_and_requires_public_message():
    import asyncio
    import neonia_selected_source as selected
    groups=[{"chat_id":n,"public_username":"group","title":"Business"} for n in (1,2,3)]
    authors=[{"telegram_id":42,"name":"Name","username":"public_name","source_chat_id":3,
              "author_bio":"Лидер команды сетевого бизнеса","professional_messages":[]}]
    with patch.object(selected.storage,"_discover_public_business_groups",return_value=groups), \
         patch.object(selected.storage,"_telegram_api_credentials",return_value=(1,"test")), \
         patch("neonia_chat_daily_worker._read_active_group_authors",return_value=(authors,1)) as read:
        cards, stats = asyncio.run(selected._additional_public_cards("test",1,{"summary":"Сетевой бизнес"},set(),set(),5,followup=True,previous=[2]))
    assert read.await_count==1 and stats["checked_group_ids"]==[3] and not cards


def test_recovery_checks_durable_count_after_attempt(monkeypatch):
    from datetime import datetime, timezone
    import neonia_topup as top
    now=datetime(2026,12,17,6,tzinfo=timezone.utc)
    batch={"batch":{"candidate_ids":[1]}}
    complete={"batch":{"candidate_ids":[1,2,3,4,5]}}
    with patch.object(daily,"morning_access",return_value=True), patch.object(top,"paused",return_value=False), \
         patch.object(top.db,"_sb_get",side_effect=[[],[batch],[complete]]), \
         patch.object(top.db,"_workspace_state",return_value=({"candidates":[{"telegram_id":1,"business_evidence":["link"]}]},"v")), \
         patch.object(daily,"_director_morning_results",return_value={}) as run, \
         patch.object(daily,"_channel",side_effect=lambda name,func,*args,**kw:func()) as claim:
        top.director_recovery(now.replace(hour=21))
        top.director_recovery(now.replace(hour=22))
        assert run.call_count==claim.call_count==1


def test_director_checks_age_author_and_link():
    import neonia_selected_source as src
    now = src.datetime.now(src.timezone.utc)
    card = dict(telegram_id=9, publication_author=9, publication_timestamp=now.timestamp()-172800,
                business_evidence=["https://t.me/example/21"])
    assert src._recent_evidence(card, now)
    for change in (dict(publication_author=8),dict(publication_timestamp=now.timestamp()-172801),
                   dict(publication_timestamp=now.timestamp()+1),dict(business_evidence=["https://t.me/example"])):
        assert not src._recent_evidence({**card,**change},now)


def test_network_claim_not_quote_question_or_negation():
    import neonia_selected_source as src
    acts=src._approved_activities({"summary":"Сетевой бизнес"})
    assert src._attributed_activity(acts,"Я строю сетевую команду.")
    for text in ("Я работаю в сетевом бизнесе?", "«Я работаю в сетевом бизнесе»",
                 "Я не работаю в сетевом бизнесе","Цитата. Я развиваю сетевой бизнес."):
        assert not src._attributed_activity(acts,text)
