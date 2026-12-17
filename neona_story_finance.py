"""Reconcile bounded Story calls from provider-reported usage without rounding per call."""
from contextlib import contextmanager
import logging
import re

import requests

import telegram_scout_worker as storage
from marketing_audience_chat import marketing_project_id

logger = logging.getLogger(__name__)


def _tokens(value):
    if type(value) is not int or value < 0:
        raise ValueError("Missing or invalid billed token count")
    return value


def usage_cost_nusd(kind, data):
    usage = data["usage"]
    inputs, outputs = _tokens(usage["input_tokens"]), _tokens(usage["output_tokens"])
    if kind == "text":
        if not re.fullmatch(r"gpt-5\.4-mini(?:-\d{4}-\d{2}-\d{2})?", data["model"]):
            raise ValueError("Unknown text model tariff")
        if data.get("service_tier", "default") not in {"default", "standard"}:
            raise ValueError("Unknown service tier")
        cached = _tokens(usage["input_tokens_details"]["cached_tokens"])
        return _tokens(inputs-cached)*750 + cached*75 + outputs*4500
    if usage["type"] != "tokens":
        raise ValueError("Unknown transcription billing unit")
    details = usage["input_token_details"]
    audio, text = _tokens(details["audio_tokens"]), _tokens(details["text_tokens"])
    if audio != inputs or text != 0:
        raise ValueError("Transcription token breakdown mismatch")
    return audio*1250 + outputs*5000


def _rpc(name, owner_id, operation_id, **kwargs):
    response = requests.post(
        f"{storage._supabase_url()}/rest/v1/rpc/{name}", headers=storage._headers(),
        json={"p_owner": owner_id, "p_project": marketing_project_id(owner_id),
              "p_operation": operation_id, **kwargs}, timeout=15,
    )
    response.raise_for_status()
    return response.json()


def reserve_neona(owner_id, operation_id, kind, estimate_cents):
    return _rpc("marketing_reserve_neona", owner_id, operation_id,
                p_kind=kind, p_estimate=estimate_cents)


def reserve_story(owner_id, operation_id):
    return _rpc("marketing_reserve_story", owner_id, operation_id)


class StoryUsage:
    def __init__(self):
        self.calls = []

    def request(self, kind, url, *, price=None, **kwargs):
        call = {"kind": kind, "actual_nusd": None}
        self.calls.append(call)
        response = requests.post(url, **kwargs)
        call["request_id"] = response.headers.get("x-request-id")
        call["http_status"] = response.status_code
        if response.status_code == 429 and kind == "text":
            try:
                error = response.json()["error"]
                retry = error.get("code") == "rate_limit_exceeded"
                delay = int(response.headers.get("Retry-After", "0"))
            except (TypeError, KeyError, ValueError, AttributeError):
                retry, delay = False, 0
            if retry and 0 < delay <= 10 and not getattr(self, "_retried", False):
                import time
                self._retried = True
                call["actual_nusd"] = 0
                time.sleep(delay)
                return self.request(kind, url, price=price, **kwargs)
        response.raise_for_status()
        data = response.json()
        try:
            actual = price(data) if price is not None else usage_cost_nusd(kind, data)
        except (KeyError, TypeError, ValueError):
            return data
        call["actual_nusd"] = actual
        call["usage"] = data["usage"]
        return data

    def settle(self, owner_id, operation_id):
        unknown = any(call["actual_nusd"] is None for call in self.calls)
        total = sum(call["actual_nusd"] or 0 for call in self.calls)
        if _rpc("marketing_settle_story", owner_id, operation_id,
                p_actual_nusd=total, p_unknown=unknown, p_requests=self.calls) is not True:
            raise RuntimeError("Story settlement was not confirmed")


@contextmanager
def account_story(owner_id, operation_id):
    usage = StoryUsage()
    try:
        yield usage
    finally:
        try:
            usage.settle(owner_id, operation_id)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            # The existing reservation remains in force. A saved draft survives accounting failures.
            logger.warning("Story settlement not confirmed for %s (%s)", operation_id, type(exc).__name__)
