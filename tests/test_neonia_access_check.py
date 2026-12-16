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
