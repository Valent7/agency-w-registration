from __future__ import annotations

"""Quality gate for Agency W daily VK candidates.

The legacy VK queue can discover people quickly, but a daily working card is
allowed only after Neonia has scored that same profile against the owner's
saved target-audience portrait. This module does not send messages.
"""

from datetime import date, datetime, timezone
from typing import Any

from vk_scout import (
    ACTIVE_ASSIGNMENT_STATUSES,
    VKScoutError,
    _daily_vk_professional_proof,
    _vk_contact_ready,
    vk_excluded_profession,
    _vk_recent_activity,
    _deterministic_public_work_signals,
    _owner_processed_vk_ids,
    _partner_vk_ids,
    _sb_get,
    _sb_patch,
    _sb_post,
    _used_vk_ids,
    _vk_owner_pages,
    load_today_vk_assignments,
    load_vk_sources,
    save_vk_candidates,
)

from neonia_delegation_policy import PILOT_CORE_VERSION, PILOT_OWNER, require_pilot_core
from neonia_verify_vk_control import check_citations, evidence_digest, verify
from neonia_network_proof import network_only, vk_network_proof

UTC = timezone.utc


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _qualified_scores(
    owner_id: int, min_score: int, passport_version=None, marketing_project_id=None,
    candidate_id=None,
) -> list[dict[str, Any]]:
    filters = {
        "score": f"gte.{int(min_score)}",
        "select": "vk_user_id,score,fit_summary,positive_signals,weak_fit_signals,analyzed_at,target_profile_snapshot",
        "order": "score.desc,analyzed_at.desc,vk_user_id.asc",
    }
    if passport_version is not None:
        if not marketing_project_id:
            raise ValueError("Marketing project is required for versioned VK scores")
        filters["target_profile_snapshot->>marketing_project_id"] = f"eq.{marketing_project_id}"
        filters["target_profile_snapshot->>marketing_passport_version"] = f"eq.{passport_version}"
        filters["target_profile_snapshot->>marketing_segment_matched"] = "eq.true"
    if candidate_id is not None:
        filters["vk_user_id"] = f"eq.{candidate_id}"
    return _vk_owner_pages("agency_vk_candidate_scores", owner_id, filters)


def _candidate_rows(ids: list[int], *, include_unconfirmed=False) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    for start in range(0, len(ids), 200):
        chunk = ids[start : start + 200]
        if not chunk:
            continue
        rows = _sb_get(
            "agency_vk_candidates",
            {
                "vk_user_id": "in.(" + ",".join(str(x) for x in chunk) + ")",
                **({} if include_unconfirmed else {"can_write_private_message": "eq.true"}),
                "select": "*",
                "limit": len(chunk),
            },
        )
        for row in rows:
            uid = _int(row.get("vk_user_id"))
            if uid > 0:
                result[uid] = row
    return result


def _today_raw(owner_id: int) -> list[dict[str, Any]]:
    return _sb_get(
        "agency_vk_assignments",
        {
            "owner_telegram_id": f"eq.{int(owner_id)}",
            "assignment_date": f"eq.{date.today().isoformat()}",
            "daily_position": "not.is.null",
            "select": "*",
            "order": "daily_position.asc,id.asc",
            "limit": 100,
        },
    )


def ensure_quality_vk_assignments(
    owner_id: int,
    member_code: str,
    *,
    limit: int = 5,
    min_score: int = 50,
    passport_version: int | None = None,
    marketing_project_id: str | None = None,
    expanded: bool = False,
    candidate_id: int | None = None,
) -> dict[str, Any]:
    """Keep up to five daily VK cards, all with Neonia score >= min_score."""
    owner_id = int(owner_id)
    limit = max(1, min(5, int(limit)))
    min_score = max(0, min(100, int(min_score)))

    policy = ({"marketing_passport_version": passport_version, "marketing_project_id": marketing_project_id}
              if expanded and owner_id == PILOT_OWNER and passport_version == PILOT_CORE_VERSION else None)
    if candidate_id is not None:
        policy = require_pilot_core(owner_id)
        if (passport_version != PILOT_CORE_VERSION
                or marketing_project_id != policy["marketing_project_id"]
                or not expanded):
            raise ValueError("Expected the Director's approved VK v85 pilot")
    if candidate_id is not None and (type(candidate_id) is not int or candidate_id <= 0):
        raise ValueError("Expected one positive VK ID")

    sources = load_vk_sources(owner_id)
    source_ids = {
        abs(_int(source.get("community_id")))
        for source in sources
        if abs(_int(source.get("community_id"))) > 0
    }
    if not source_ids:
        return {
            "ok": True,
            "assignments": [],
            "complete": False,
            "created": 0,
            "message": "Нет активных VK-источников для качественного отбора.",
        }

    score_rows = (
        _qualified_scores(owner_id, min_score) if passport_version is None
        else _qualified_scores(owner_id, min_score, passport_version, marketing_project_id,
                               **({"candidate_id": candidate_id} if candidate_id is not None else {}))
    )
    score_by_id: dict[int, dict[str, Any]] = {}
    ordered_ids: list[int] = []
    for row in score_rows:
        uid = _int(row.get("vk_user_id"))
        if uid <= 0 or uid in score_by_id:
            continue
        score_by_id[uid] = row
        ordered_ids.append(uid)

    candidates = _candidate_rows(ordered_ids, include_unconfirmed=True) if policy else _candidate_rows(ordered_ids)
    strict_network = network_only(owner_id) and not expanded
    evidence_ids = {
        uid
        for uid, candidate in candidates.items()
        if abs(_int(candidate.get("source_community_id"))) in source_ids
        and _vk_recent_activity(candidate)["active"]
        and (not strict_network or vk_network_proof(candidate))
        and (not expanded or (
            (candidate_id is None or (score_by_id[uid].get("target_profile_snapshot") or {}).get("vk_verified_evidence"))
            and _daily_vk_professional_proof(candidate, score_by_id[uid].get("target_profile_snapshot") or {}, policy)
        ))
        and not vk_excluded_profession(candidate, str(score_by_id[uid].get("fit_summary") or ""))
    }

    qualified_ids = {
        uid for uid in evidence_ids
        if not policy or _vk_contact_ready(score_by_id[uid].get("target_profile_snapshot"), owner_id, uid)
    }

    def _has_network_evidence(uid: int) -> bool:
        if expanded:
            return False
        candidate = candidates.get(uid) or {}
        score_row = score_by_id.get(uid) or {}
        if strict_network:
            return bool(vk_network_proof(candidate))
        if _deterministic_public_work_signals(candidate).get("network_business_signal"):
            return True
        signals = score_row.get("positive_signals")
        if not isinstance(signals, list):
            signals = []
        evidence = " ".join(str(item) for item in signals).casefold()
        return "основной сегмент: подтверждён сетевой бизнес" in evidence

    # Normalize legacy scores to the current audience segments before ranking.
    for uid in ordered_ids:
        old_score = _int(score_by_id[uid].get("score"))
        score_by_id[uid]["score"] = old_score if expanded else (max(60, old_score) if _has_network_evidence(uid) else min(59, old_score))

    # Network marketers come first; freshness and score order candidates within each segment.
    def _activity_order(uid: int) -> tuple[int, int, int, int]:
        activity = _vk_recent_activity(candidates.get(uid) or {})
        age_hours = activity.get("age_hours")
        freshness = int(age_hours) if age_hours is not None else 10**6
        segment = 0 if _has_network_evidence(uid) else 1
        return (segment, freshness, -_int(score_by_id[uid].get("score")), uid)

    ordered_ids.sort(key=_activity_order)

    # Keep the daily queue aligned with the primary audience. If fresh,
    # eligible network marketers are waiting, secondary cards yield the slot.
    # Their assignment history and any prepared draft remain intact.
    today_rows = _today_raw(owner_id)
    today_ids = {_int(row.get("vk_user_id")) for row in today_rows}
    processed = _owner_processed_vk_ids(owner_id)
    global_used = _used_vk_ids()
    partner_ids = _partner_vk_ids()
    network_waitlist = [
        uid for uid in ordered_ids
        if _has_network_evidence(uid)
        and uid in qualified_ids
        and uid not in today_ids
        and uid not in processed
        and uid not in global_used
        and uid not in partner_ids
    ]

    # Old sequential cards are not allowed to occupy today's working slots
    # unless they have actually passed Neonia's quality gate.
    now_iso = datetime.now(UTC).isoformat()
    for row in today_rows:
        assignment_id = _int(row.get("id"))
        uid = _int(row.get("vk_user_id"))
        if assignment_id <= 0 or candidate_id is not None:
            continue
        if row.get("status") in {"released", "skipped", "blocked", "not_fit"}:
            _sb_patch(
                "agency_vk_assignments",
                {"id": f"eq.{assignment_id}", "owner_telegram_id": f"eq.{owner_id}",
                 "status": f"eq.{row['status']}"},
                {"daily_position": None, "updated_at": now_iso},
            )
            continue
        if row.get("invited_at") or row.get("status") in {"invited", "dialogue", "meeting", "partner"}:
            # Keep contacted people and their dialogue status in history, but
            # never count them as fresh candidates in today's recommendation five.
            _sb_patch(
                "agency_vk_assignments",
                {"id": f"eq.{assignment_id}", "owner_telegram_id": f"eq.{owner_id}"},
                {
                    "daily_position": None,
                    "updated_at": now_iso,
                },
            )
            continue
        if policy and uid in evidence_ids and uid not in qualified_ids:
            # Keep today's reservation available for a renewed permissions check.
            continue
        if uid in qualified_ids:
            if not _has_network_evidence(uid) and network_waitlist:
                # Remove only the current-day slot. Keep status, draft text and
                # history so the secondary profile can be reviewed later.
                _sb_patch(
                    "agency_vk_assignments",
                    {"id": f"eq.{assignment_id}", "owner_telegram_id": f"eq.{owner_id}"},
                    {"daily_position": None, "updated_at": now_iso},
                )
                today_ids.discard(uid)
                network_waitlist.pop(0)
                continue
            _sb_patch(
                "agency_vk_assignments",
                {"id": f"eq.{assignment_id}", "owner_telegram_id": f"eq.{owner_id}"},
                {
                    "score": _int(score_by_id[uid].get("score")),
                    "updated_at": now_iso,
                },
            )
            continue
        _sb_patch(
            "agency_vk_assignments",
            {"id": f"eq.{assignment_id}", "owner_telegram_id": f"eq.{owner_id}"},
            {
                "daily_position": None,
                "status": "not_fit",
                "released_at": now_iso,
                "updated_at": now_iso,
            },
        )

    active_today = _today_raw(owner_id)
    active_ids = {_int(row.get("vk_user_id")) for row in active_today}
    used_positions = {
        _int(row.get("daily_position"))
        for row in active_today
        if _int(row.get("daily_position")) > 0
    }
    free_positions = [p for p in range(1, limit + 1) if p not in used_positions]
    if candidate_id is not None:
        free_positions = free_positions[:1]

    created = 0
    skipped_not_qualified = 0
    skipped_active = 0
    skipped_processed = 0
    skipped_global_used = 0
    skipped_partner = 0
    insert_errors = 0
    lost_races = 0
    eligible_attempts = 0
    created_ids: list[int] = []

    for uid in ordered_ids:
        if not free_positions:
            break
        if uid not in qualified_ids:
            skipped_not_qualified += 1
            continue
        if uid in active_ids:
            skipped_active += 1
            continue
        if uid in processed:
            skipped_processed += 1
            continue
        if uid in global_used:
            skipped_global_used += 1
            continue
        if uid in partner_ids:
            skipped_partner += 1
            continue

        eligible_attempts += 1
        candidate = candidates.get(uid) or {}
        score_row = score_by_id.get(uid) or {}
        position = free_positions[0]
        payload = {
            "vk_user_id": uid,
            "owner_telegram_id": owner_id,
            "owner_member_code": str(member_code or "").strip() or None,
            "assignment_date": date.today().isoformat(),
            "daily_position": position,
            "status": "reserved",
            "score": _int(score_row.get("score")),
            "fit_summary": str(score_row.get("fit_summary") or "").strip() or None,
            "reserved_at": now_iso,
            "reservation_until": None,
            "created_at": now_iso,
            "updated_at": now_iso,
        }
        try:
            rows = _sb_post("agency_vk_assignments", payload)
        except Exception as exc:
            print(f"[VK_STAGE] owner={owner_id} stage=assignment_insert_failed error_type={type(exc).__name__}", flush=True)
            insert_errors += 1
            break
        created_row = rows[0] if rows else payload

        # One VK person must never be assigned to two Agency W partners.
        active = _sb_get(
            "agency_vk_assignments",
            {
                "vk_user_id": f"eq.{uid}",
                "status": "in.(" + ",".join(ACTIVE_ASSIGNMENT_STATUSES) + ")",
                "select": "id,owner_telegram_id",
                "order": "id.asc",
                "limit": 20,
            },
        )
        winner = active[0] if active else created_row
        if _int(winner.get("owner_telegram_id")) != owner_id:
            created_id = _int(created_row.get("id"))
            if created_id > 0:
                _sb_patch(
                    "agency_vk_assignments",
                    {"id": f"eq.{created_id}"},
                    {
                        "status": "released",
                        "daily_position": None,
                        "released_at": now_iso,
                        "updated_at": now_iso,
                    },
                )
            global_used.add(uid)
            lost_races += 1
            continue

        created += 1
        created_ids.append(uid)
        active_ids.add(uid)
        processed.add(uid)
        global_used.add(uid)
        free_positions.pop(0)

    final_rows = load_today_vk_assignments(owner_id)[:limit]
    count = len(final_rows)
    final_ids = [_int(row.get("vk_user_id")) for row in final_rows]
    network_count = sum(1 for uid in final_ids if _has_network_evidence(uid))
    return {
        "ok": True,
        "assignments": final_rows,
        "count": count,
        "created": created,
        "complete": count >= limit,
        "qualified_pool": len(qualified_ids),
        "network_qualified_pool": sum(1 for uid in qualified_ids if _has_network_evidence(uid)),
        "network_count": network_count,
        "secondary_count": count - network_count,
        "diagnostics": {
            "scores_gte_min": len(ordered_ids),
            "qualified_source_pool": len(qualified_ids),
            "awaiting_contact_confirmation": len(evidence_ids - qualified_ids),
            "processed_count": len(processed),
            "global_used_count": len(global_used),
            "partner_count": len(partner_ids),
            "skipped_not_qualified": skipped_not_qualified,
            "skipped_active": skipped_active,
            "skipped_processed": skipped_processed,
            "skipped_global_used": skipped_global_used,
            "skipped_partner": skipped_partner,
            "insert_errors": insert_errors,
            "lost_races": lost_races,
            "eligible_attempts": eligible_attempts,
            "created": created,
            "created_ids": created_ids[:10],
            "final_count": count,
            "final_ids": final_ids[:10],
        },
        "message": (
            f"VK-пятёрка Неонии: {count}/{limit}. "
            f"Все показанные кандидаты имеют оценку ЦА не ниже {min_score}."
        ),
    }


def qualify_vk_pilot_candidate(owner_id, candidate, citations, *, assess, contact=None):
    """Persist one score via the same table consumed by automatic VK delivery.

    The trusted assessor independently applies the approved core and returns
    a reason for qualification, or None when the evidence is insufficient.
    """
    policy = require_pilot_core(owner_id)
    uid = candidate["vk_user_id"]
    source_id = candidate.get("source_community_id")
    if (type(uid) is not int or uid <= 0
            or source_id not in {_int(row.get("community_id")) for row in load_vk_sources(owner_id)}
            or not _vk_recent_activity(candidate)["active"]
            or vk_excluded_profession(candidate)
            or uid in _owner_processed_vk_ids(owner_id)
            or uid in _used_vk_ids()
            or uid in _partner_vk_ids()):
        return "ineligible"

    case = {
        "profile_id": uid,
        "material": (candidate.get("raw_profile") or {}).get("public_professional_posts") or [],
    }
    basis = ""
    digest = ""

    def evaluate(evidence):
        nonlocal basis, digest
        digest = evidence_digest(evidence)
        decision = assess(policy, evidence)
        basis = decision.strip() if isinstance(decision, str) else ""
        return bool(basis)

    now = datetime.now(UTC)
    outcome = verify(case, citations, now=now, assess=evaluate, require_vk_author=True)
    if outcome != "evidence_verified":
        return outcome
    rows = _candidate_rows([uid], include_unconfirmed=True)
    if not rows:
        save_vk_candidates([{**candidate, "can_write_private_message": None}], insert_only=True)
        rows = _candidate_rows([uid], include_unconfirmed=True)
    stored = rows.get(uid)
    if not stored or stored.get("source_community_id") != source_id:
        return "candidate_not_staged"
    stored_case = {
        "profile_id": uid,
        "material": (stored.get("raw_profile") or {}).get("public_professional_posts") or [],
    }
    stored_evidence = check_citations(stored_case, citations, now=now, require_vk_author=True)
    if (not isinstance(stored_evidence, dict) or evidence_digest(stored_evidence) != digest
            or not _vk_recent_activity(stored)["active"]):
        previous = stored.get("last_enriched_at")
        current = candidate.get("last_enriched_at")
        try:
            newer = datetime.fromisoformat(current) > datetime.fromisoformat(previous)
        except (TypeError, ValueError):
            newer = False
        if not newer:
            return "candidate_evidence_changed"
        updated = _sb_patch(
            "agency_vk_candidates",
            {"vk_user_id": f"eq.{uid}", "source_community_id": f"eq.{source_id}",
             "last_enriched_at": f"eq.{previous}"},
            {key: candidate[key] for key in ("first_name", "last_name", "domain", "status_text",
                                             "last_enriched_at", "raw_profile")
             if key in candidate},
            return_rows=True,
        )
        if not updated:
            return "candidate_evidence_changed"
    _sb_post("agency_vk_candidate_scores", {
        "owner_telegram_id": int(owner_id),
        "vk_user_id": uid,
        "score": 50,
        "fit_summary": basis,
        "target_profile_snapshot": {
            "marketing_passport_version": PILOT_CORE_VERSION,
            "marketing_project_id": policy["marketing_project_id"],
            "marketing_segment_matched": True,
            "vk_contact": contact if isinstance(contact, dict)
            and contact.get("owner_id") == int(owner_id) and contact.get("vk_user_id") == uid
            else {"private_message": "unknown", "comment": "unknown"},
            "vk_draft_task": {
                "id": f"vk-pilot:{owner_id}:{uid}",
                "assignee": "neona",
                "channel": "vk",
                "vk_user_id": uid,
                "status": "awaiting_contact",
                "instruction": "Подготовить персональный черновик по подтверждённым публикациям после проверки канала связи.",
            },
            "vk_verified_evidence": {
                "citations": citations,
                "semantic_verdict": "qualified",
                "semantic_basis": basis,
                "digest": digest,
                "checked_at": now.isoformat(),
            },
        },
        "analyzed_at": now.isoformat(),
    }, on_conflict="owner_telegram_id,vk_user_id")
    return outcome


def load_pending_vk_pilot_cards(owner_id, *, excluded_ids=()):
    """Read qualified cards for the Director without placing them in the daily five."""
    if int(owner_id) != PILOT_OWNER:
        return []
    policy = require_pilot_core(owner_id)
    scores = _sb_get("agency_vk_candidate_scores", {
        "owner_telegram_id": f"eq.{int(owner_id)}",
        "target_profile_snapshot->>marketing_project_id": f"eq.{policy['marketing_project_id']}",
        "target_profile_snapshot->>marketing_passport_version": f"eq.{PILOT_CORE_VERSION}",
        "target_profile_snapshot->>marketing_segment_matched": "eq.true",
        "target_profile_snapshot->vk_draft_task->>assignee": "eq.neona",
        "select": "vk_user_id,fit_summary,target_profile_snapshot",
        "order": "analyzed_at.desc", "limit": 5,
    })
    excluded = set(excluded_ids)
    candidates = _candidate_rows([int(row["vk_user_id"]) for row in scores
                                  if int(row["vk_user_id"]) not in excluded],
                                 include_unconfirmed=True)
    cards = []
    for row in scores:
        uid = int(row["vk_user_id"])
        candidate = candidates.get(uid)
        snapshot = row.get("target_profile_snapshot") or {}
        task = snapshot.get("vk_draft_task") or {}
        if (not candidate or uid in excluded or task.get("id") != f"vk-pilot:{owner_id}:{uid}"
                or vk_excluded_profession(candidate)):
            continue
        proof = _daily_vk_professional_proof(candidate, snapshot, policy)
        if proof and snapshot.get("vk_verified_evidence"):
            cards.append({
                **candidate, "proof": proof, "fit_summary": row.get("fit_summary"),
                "activity_confirmed": _vk_recent_activity(candidate)["active"],
                "contact": snapshot.get("vk_contact") or {}, "neona_draft_task": task,
            })
    return cards


def inspect_vk_pilot_candidate(owner_id, vk_user_id, post_id, *, owner_token):
    """Read one VK profile, its public posts and one comment permission."""
    from vk_scout import (_vk_api, _vk_request_token, _vk_owner_user_id,
                          _read_vk_professional_posts, enrich_vk_profiles)

    if int(owner_id) != PILOT_OWNER or not str(owner_token or "").strip():
        raise ValueError("An existing Director VK user token is required")
    if any(type(value) is not int or value <= 0 for value in (vk_user_id, post_id)):
        raise ValueError("Expected positive VK profile and post IDs")
    scope = _vk_request_token.set(owner_token.strip())
    try:
        actor = _vk_api("users.get")
        if not isinstance(actor, list) or not actor or actor[0].get("id") != _vk_owner_user_id(owner_id):
            raise VKScoutError("VK credential does not belong to the Director")
        profiles = enrich_vk_profiles([vk_user_id])
        if len(profiles) != 1 or profiles[0]["vk_user_id"] != vk_user_id:
            return {"profile": None}
        profile = profiles[0]
        posts = _read_vk_professional_posts(vk_user_id, expanded=True)
        try:
            comments = _vk_api("wall.getComments", owner_id=vk_user_id, post_id=post_id, count=1)
        except VKScoutError:
            comments = None
    finally:
        _vk_request_token.reset(scope)
    can_post = comments.get("can_post") if isinstance(comments, dict) else None
    private_message = profile.get("can_write_private_message")
    can_comment = can_post in (1, "1") if can_post in (0, 1, "0", "1") else None
    status = {True: "available", False: "unavailable", None: "unknown"}
    return {
        "profile": profile,
        "activity": _vk_recent_activity(profile),
        "public_posts": posts,
        "can_write_private_message": private_message,
        "can_comment": can_comment,
        "contact": {
            "owner_id": int(owner_id), "vk_user_id": vk_user_id,
            "private_message": status[private_message], "comment": status[can_comment],
            "comment_post_id": post_id, "checked_at": datetime.now(UTC).isoformat(),
        },
        "known_vk_id": (vk_user_id in _owner_processed_vk_ids(owner_id)
                        or vk_user_id in _used_vk_ids() or vk_user_id in _partner_vk_ids()),
    }



def refresh_vk_pilot_contact(owner_id, vk_user_id, post_id, *, owner_token):
    """Update an owner's contact evidence without repeating qualification."""
    policy = require_pilot_core(owner_id)
    observation = inspect_vk_pilot_candidate(owner_id, vk_user_id, post_id, owner_token=owner_token)
    if "contact" not in observation:
        return observation
    filters = {"owner_telegram_id": f"eq.{int(owner_id)}", "vk_user_id": f"eq.{vk_user_id}"}
    rows = _sb_get("agency_vk_candidate_scores", {**filters, "select": "target_profile_snapshot,analyzed_at"})
    if not rows:
        return {**observation, "contact_saved": False}
    snapshot = rows[0].get("target_profile_snapshot") or {}
    if (snapshot.get("marketing_passport_version") != PILOT_CORE_VERSION
            or snapshot.get("marketing_project_id") != policy["marketing_project_id"]
            or not snapshot.get("vk_verified_evidence")):
        return {**observation, "contact_saved": False}
    updated = _sb_patch(
        "agency_vk_candidate_scores",
        {**filters, "analyzed_at": f"eq.{rows[0]['analyzed_at']}"},
        {"target_profile_snapshot": {**snapshot, "vk_contact": observation["contact"]},
         "analyzed_at": datetime.now(UTC).isoformat()},
        return_rows=True,
    )
    return {**observation, "contact_saved": bool(updated)}
