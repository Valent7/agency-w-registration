from unittest.mock import patch, Mock

import pytest
import requests

import neona_inbound_finance as finance


@pytest.mark.parametrize("source,code,expected", [
    ("director-cabinet", "project_spend_limit_exceeded", "лимит расходов"),
    ("director-cabinet", "rate_limit_exceeded", "частоту"),
    ("director-cabinet", "insufficient_quota", "квоты"),
    ("director-cabinet", "unknown", None),
    ("telegram-inbound", "project_spend_limit_exceeded", None),
])
def test_error_and_reservation(source, code, expected):
    response = Mock(status_code=429, headers={})
    response.json.return_value = {"error": {"code": code, "message": "private details"}}
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    with patch.object(finance, "reserve_neona", return_value="reserved"), \
            patch("neona_story_finance.requests.post", return_value=response) as post, \
            patch("neona_story_finance._rpc", return_value=True) as settle:
        with pytest.raises(finance.InboundFinanceError if expected else requests.HTTPError) as error:
            finance.InboundFinance(1, 0, "text", source=source).request_text(
                Mock(openai_api_key="test"), "gpt-5.4-mini", "system", "test")
        post.assert_called_once()
        settle.assert_called_once()
        record = settle.call_args.kwargs
        assert record["p_unknown"] is True
        assert "private details" not in str(record) + str(error.value)
        if expected:
            assert expected in str(error.value)
            assert record["p_requests"][0]["provider_code"] == code
