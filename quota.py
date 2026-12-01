"""Only positive evidence from the ChatGPT quota endpoint opens the queue."""
import math
import re

IDLE_REFRESH = 900
UNKNOWN_REFRESH = 900
RESET_GRACE = 25


def nonempty_string(value):
    return value if isinstance(value, str) and value else None


def window(key, data):
    used = data.get("usedPercent")
    if not isinstance(used, (int, float)) or isinstance(used, bool) or not math.isfinite(used):
        return None
    return {
        "key": key, "minutes": data.get("windowDurationMins"),
        "used": max(0, used), "reset": data.get("resetsAt"),
    }


def snapshot(data, now):
    buckets = {}
    for key, bucket in (data.get("rateLimitsByLimitId") or {}).items():
        if isinstance(bucket, dict):
            buckets[bucket.get("limitId") or key] = bucket
    if base := data.get("rateLimits"):
        buckets.setdefault(base.get("limitId") or "codex", base)
    sanitized = {}
    for key, bucket in buckets.items():
        windows = [item for side in ("primary", "secondary")
                   if (item := window(side, bucket.get(side) or {}))]
        if individual := bucket.get("individualLimit"):
            remaining = individual.get("remainingPercent")
            if isinstance(remaining, int):
                windows.append({"key": "individual", "minutes": None,
                                "used": 100 - remaining, "reset": individual.get("resetsAt")})
        sanitized[key] = {
            "name": nonempty_string(bucket.get("limitName")), "model": nonempty_string(bucket.get("normalModelSlug")),
            "reached": nonempty_string(bucket.get("rateLimitReachedType")),
            "spend": bucket.get("spendControlReached") is True, "windows": windows,
        }
    return {"at": now, "allowed": data.get("ordinaryUsageAllowed"), "buckets": sanitized}


def normalized(value):
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def applicable_buckets(state, model, bound_buckets=()):
    buckets = state["buckets"]
    applicable = {"codex", *bound_buckets}
    model_key = normalized(model)
    for key, bucket in buckets.items():
        if model_key and model_key in (normalized(key), normalized(bucket["model"]),
                                       normalized(bucket["name"])):
            applicable.add(key)
    return applicable


def last_reset(windows):
    resets = [window["reset"] for window in windows]
    return max(resets) if all(isinstance(r, (int, float)) and r > 0 for r in resets) else None


def blockers(state, model, bound_buckets=()):
    buckets = state["buckets"]
    blocked = {}
    for key in applicable_buckets(state, model, bound_buckets):
        bucket = buckets.get(key)
        if not bucket or not bucket["windows"]:
            blocked[key] = None
            continue
        limits = [w for w in bucket["windows"] if w["used"] >= 100]
        if limits:
            blocked[key] = last_reset(limits)
        elif bucket["reached"] or bucket["spend"]:
            future = [w["reset"] for w in bucket["windows"] if isinstance(w["reset"], (int, float))
                      and w["reset"] > state["at"]]
            blocked[key] = min(future, default=None)
    if state["allowed"] is False and not blocked:
        blocked["account"] = None
    return blocked


def reserve_blockers(state, model, bound_buckets, reserve):
    blocked = {}
    if reserve == 0:
        return blocked
    for key in applicable_buckets(state, model, bound_buckets):
        windows = state["buckets"].get(key, {}).get("windows", [])
        at_reserve = [window for window in windows if window["used"] >= 100 - reserve]
        if at_reserve:
            blocked[key] = last_reset(at_reserve)
    return blocked


def next_check(blocked, now):
    if not blocked or None in blocked.values():
        return now + UNKNOWN_REFRESH
    latest = max(blocked.values())
    return latest + RESET_GRACE if latest > now else now + 120


def fresh_deadline(state):
    now = state["at"]
    if blocked := blockers(state, None):
        return next_check(blocked, now)
    resets = [window["reset"] + RESET_GRACE for bucket in state["buckets"].values()
              for window in bucket["windows"] if isinstance(window["reset"], (int, float))
              and window["reset"] > now]
    return min([now + IDLE_REFRESH, *resets])


def next_visible_reset(state, model, bound_buckets):
    candidates = []
    for key in applicable_buckets(state, model, bound_buckets):
        for item in state["buckets"].get(key, {}).get("windows", []):
            reset = item.get("reset")
            if isinstance(reset, (int, float)) and reset > state["at"]:
                candidates.append((reset, key, item["key"]))
    return min(candidates, default=None)


def observed_reset(state, previous):
    reset, key, name = previous
    windows = state["buckets"].get(key, {}).get("windows", [])
    return state["at"] >= reset and any(
        item["key"] == name and item["used"] < 100 and isinstance(item["reset"], (int, float))
        and item["reset"] > reset + 60 for item in windows
    )
