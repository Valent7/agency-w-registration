"""Small, privacy-safe diagnostics for Telegram workers."""


def record_dialog_error(stats):
    stats["errors"] += 1
    stats["dialog_errors"] = stats.get("dialog_errors", 0) + 1


def account_scan_failed(stats):
    # Unknown errors must still gate the listener. Only local, handled failures
    # are exempt. Authorization, lifecycle, connection and flood checks stand.
    return stats["errors"] != stats.get("dialog_errors", 0)


def provider_failure(exc):
    response = getattr(exc, "response", None)
    if response is None or getattr(response, "status_code", None) != 429:
        return ""
    if not str(getattr(response, "url", "")).startswith("https://api.openai.com/"):
        return "http_429"
    try:
        error = response.json().get("error") or {}
        codes = {str(error.get(k, "")).lower() for k in ("code", "type")}
    except (ValueError, AttributeError, TypeError):
        codes = set()
    if codes & {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active",
                "project_spend_limit_exceeded", "organization_spend_limit_exceeded",
                "api_key_spend_limit_exceeded", "credit_balance_exhausted",
                "organization_usage_limit_exceeded"}:
        return "openai_429_quota"
    if "rate_limit_exceeded" in codes:
        return "openai_429_rate"
    return "openai_429_unknown"
