"""One finite queue per Berlin business day. No outgoing or AI calls."""
from contextvars import ContextVar
from zoneinfo import ZoneInfo

request = ContextVar("director_topup", default="")
BERLIN = ZoneInfo("Europe/Berlin")


def target(batch, count):
    goal = max(5, int(batch.get("telegram_target", 5)))
    token = request.get()
    if token and token != batch.get("telegram_request"):
        batch["telegram_request"] = token
        if count >= goal:
            goal = count + 5
    batch["telegram_target"] = goal
    return goal


def pending(point, groups, day, prior=()):
    queue = point.get("telegram_queue", {})
    if queue.get("day") != day:
        legacy = point.get("first_groups", []) if point.get("business_groups_day") == day else []
        # Reset the daily goal, not the last successfully read post.
        active = {str(g["chat_id"]) for g in groups}
        latest = {k:v for k,v in queue.get("latest",{}).items() if k in active}
        queue = {"day":day,"done":sorted(set(legacy) | set(prior)),"failures":{},"latest":latest}
    done = set(map(int,queue["done"]))
    token = request.get()
    if token and queue.get("request") != token:
        queue["request"] = token
        if all(int(g["chat_id"]) in done for g in groups):
            # An explicit new sweep reads only newer posts from completed groups.
            done = {i for i in done if not queue["latest"].get(str(i))}
            queue["done"] = sorted(done)
    point["telegram_queue"] = queue
    remaining = {}
    for group in groups:
        gid = int(group["chat_id"])
        if gid not in done and gid not in remaining:
            remaining[gid] = dict(group, min_post=queue["latest"].get(str(gid),0))
    return list(remaining.values())


def record(point, stats, groups):
    queue = point["telegram_queue"]
    done = set(map(int,queue["done"]))
    for row in stats.get("group_results", []):
        key = str(row["chat_id"])
        if row.get("paused"):
            continue
        if row.get("failed"):
            failures = queue["failures"]
            failures[key] = failures.get(key,0)+1
            if failures[key] < 2:
                continue
        if not row.get("failed") and row.get("latest"):
            queue["latest"][key] = max(queue["latest"].get(key,0), row["latest"])
        done.add(int(key))
    queue["done"] = sorted(done)
    return len({int(g["chat_id"]) for g in groups} - done)


def reuse_peers(point, batch):
    """Use only the current owner's encrypted source checkpoint."""
    peers = point.get("public_peers", {})
    for group in batch:
        group["_remember_peer"] = True
        group.pop("_verified_peer", None)
        value = peers.get(str(group["chat_id"]))
        if isinstance(value, int) and value:
            group["_verified_peer"] = value


def remember_peers(point, batch, stats, pool):
    # Never include peer references in the catalogue, reports or logs.
    active = {str(g["chat_id"]) for g in pool}
    peers = {k:v for k,v in point.get("public_peers", {}).items() if k in active}
    attempts = {str(g["chat_id"]):g for g in batch}
    for result in stats.get("group_results", ()):
        key = str(result["chat_id"])
        if result.get("paused"):
            continue
        value = attempts.get(key, {}).get("_verified_peer")
        if result.get("failed"):
            peers.pop(key, None)
        elif value:
            peers[key] = value
    point["public_peers"] = peers
