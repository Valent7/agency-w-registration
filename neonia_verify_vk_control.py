"""Check saved VK qualification evidence without calling APIs or writing records."""

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

from neonia_delegation_policy import _current_evidence, _DATE_WINDOW, risk_signal


def check_citations(case, result, *, now, require_vk_author=False):
    if not isinstance(result, dict):
        return "missing_verdict"
    verdict = result.get("verdict")
    if verdict != "qualified":
        return verdict if verdict in ("review", "reject") else "invalid_verdict"

    profile_id = case["profile_id"]
    sources = {
        record["url"]: record
        for record in _current_evidence(case["material"], now, _DATE_WINDOW)
        if re.fullmatch(rf"https://vk\.com/wall{profile_id}_[1-9]\d*", record["url"])
        and (not require_vk_author or record.get("author_vk_id") == profile_id)
    }
    cited = {}
    for field in ("role", "process"):
        cited[field] = []
        urls = result.get(f"{field}_urls")
        quotes = result.get(f"{field}_quotes")
        if not isinstance(urls, list) or not isinstance(quotes, list) or not urls or len(urls) != len(quotes):
            return "invalid_citations"
        for url, quote in zip(urls, quotes):
            if not isinstance(url, str) or not isinstance(quote, str):
                return "invalid_citations"
            source = sources.get(url)
            if not source or not quote.strip() or quote not in source["text"]:
                return "invalid_citations"
            cited[field].append({**source, "quote": quote})

    return cited


def evidence_digest(cited):
    return sha256(json.dumps(cited, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def verify(case, result, *, now, assess=None, require_vk_author=False):
    """The assessor receives source passages and must independently apply v85."""
    cited = check_citations(case, result, now=now, require_vk_author=require_vk_author)
    if not isinstance(cited, dict):
        return cited
    if any(risk_signal(record.get("text")) for record in case["material"]):
        return "review_semantics"
    if assess is None or assess(cited) is not True:
        return "review_semantics"
    return "evidence_verified"


def assessed_vk_proof(candidate, snapshot, policy, *, now):
    """Revalidate a stored assessment against the current author's evidence."""
    if not isinstance(snapshot, dict) or not policy:
        return None
    if any(snapshot.get(key) != policy.get(key) for key in
           ("marketing_passport_version", "marketing_project_id")):
        return None
    attestation = snapshot.get("vk_verified_evidence")
    if not isinstance(attestation, dict) or attestation.get("semantic_verdict") != "qualified":
        return None
    if not str(attestation.get("semantic_basis") or "").strip():
        return None
    case = {
        "profile_id": candidate["vk_user_id"],
        "material": (candidate.get("raw_profile") or {}).get("public_professional_posts") or [],
    }
    cited = check_citations(case, attestation.get("citations"), now=now, require_vk_author=True)
    if (not isinstance(cited, dict) or attestation.get("digest") != evidence_digest(cited)
            or any(risk_signal(row.get("text")) for row in case["material"])):
        return None
    return {**cited["process"][0], "role_evidence_url": cited["role"][0]["url"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("response", type=Path)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    receipt = json.loads(args.response.read_text(encoding="utf-8"))
    if receipt.get("status") != "completed":
        parser.error("Expected a completed control response")
    outputs = [
        item["text"]
        for message in receipt["output"] if message["type"] == "message"
        for item in message["content"] if item["type"] == "output_text"
    ]
    if len(outputs) != 1:
        parser.error("Expected one qualification result")
    results = json.loads(outputs[0])
    if not isinstance(results, dict) or set(results) != {str(case["profile_id"]) for case in cases}:
        parser.error("Response profiles do not match the saved packet")
    now = datetime.fromtimestamp(receipt["completed_at"], timezone.utc)
    print(json.dumps({
        case["profile_id"]: verify(case, results[str(case["profile_id"])], now=now)
        for case in cases
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
