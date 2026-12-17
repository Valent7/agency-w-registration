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
        queue = {"day":day,"done":sorted(set(legacy) | set(prior)),"failures":{},"latest":{}}
    done = set(map(int,queue["done"]))
    token = request.get()
    if token and queue.get("request") != token:
        queue["request"] = token
        if all(int(g["chat_id"]) in done for g in groups):
            # An explicit new sweep reads only newer posts from completed groups.
            done = {i for i in done if not queue["latest"].get(str(i))}
            queue["done"] = sorted(done)
    point["telegram_queue"] = queue
    return [dict(g, min_post=queue["latest"].get(str(g["chat_id"]),0)) for g in groups
            if int(g["chat_id"]) not in done]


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
        if row.get("latest"):
            queue["latest"][key] = row["latest"]
        done.add(int(key))
    queue["done"] = sorted(done)
    return sum(int(g["chat_id"]) not in done for g in groups)
