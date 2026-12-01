"""Read the official thread view and, when needed, persisted Codex lifecycle metadata."""
import json
from pathlib import Path
import re


QUOTA_ERRORS = {"usageLimitExceeded", "usage_limit_exceeded", "UsageLimitExceeded"}
TRANSPORT_ERRORS = {
    "httpConnectionFailed", "responseStreamConnectionFailed", "responseStreamDisconnected",
    "responseTooManyFailedAttempts", "http_connection_failed", "response_stream_connection_failed",
    "response_stream_disconnected", "response_too_many_failed_attempts",
}


def quota_error(error):
    if not isinstance(error, dict):
        return False
    code = error.get("codexErrorInfo", error.get("codex_error_info"))
    return isinstance(code, str) and code in QUOTA_ERRORS


def network_error(error):
    if not isinstance(error, dict):
        return False
    code = error.get("codexErrorInfo", error.get("codex_error_info"))
    if not isinstance(code, dict):
        return False
    return any(
        key in TRANSPORT_ERRORS and isinstance(detail, dict)
        and detail.get("httpStatusCode", detail.get("http_status_code")) is None
        for key, detail in code.items()
    )


def disk_path(thread, codex_home):
    raw = thread.get("path")
    if not raw:
        return None
    try:
        path = Path(raw).resolve(strict=True)
    except OSError:
        return None
    if not path.is_relative_to(codex_home / "sessions") or not path.name.startswith("rollout-"):
        return None
    if not re.search(rf"-{re.escape(thread['id'])}(?:_[a-f0-9-]+)?\.jsonl$", path.name) or not path.is_file():
        return None
    return path


def tail_lines(path):
    # Lifecycle and context for the newest turn normally live near the end of large journals.
    with path.open("rb") as journal:
        end = journal.seek(0, 2)
        offset = max(0, end - 8 * 1024 * 1024)
        journal.seek(offset)
        if offset:
            journal.readline()
        return journal.readlines()


def shape(thread, turn, codex_home):
    status = turn["status"] if turn else "none"
    error = (turn or {}).get("error")
    result = {"status": status, "quota": quota_error(error), "network": network_error(error), "context": {},
              "terminal": status in {"completed", "failed"}, "manual_abort": False, "buckets": set()}
    path = disk_path(thread, codex_home)
    if not turn or not path:
        return result
    turn_id = turn["id"]
    active = False
    for raw in tail_lines(path):
        # Skip message and tool payloads entirely.
        if not any(tag in raw[:140] for tag in (b'"event_msg"', b'"turn_context"')):
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        payload = row.get("payload") or {}
        kind = payload.get("type")
        if kind == "thread_settings_applied":
            metadata = payload.get("thread_settings", {})
            if active and metadata.get("service_tier") is not None:
                result["context"].setdefault("service_tier", metadata["service_tier"])
        if kind in {"task_started", "turn_started"}:
            active = payload.get("turn_id") == turn_id
        attached = payload.get("turn_id") == turn_id or (not payload.get("turn_id") and active)
        if not attached:
            continue
        if row.get("type") == "turn_context":
            result["context"].update({key: payload[key] for key in (
                "cwd", "model", "effort", "service_tier", "sandbox_policy",
                "active_permission_profile", "disabled_plugin_ids", "collaboration_mode", "approval_policy",
            ) if key in payload})
            mode = result["context"].get("collaboration_mode")
            if isinstance(mode, dict):
                result["context"]["collaboration_mode"] = mode.get("mode")
            continue
        if kind == "token_count" and isinstance(payload.get("rate_limits"), dict):
            limits = payload["rate_limits"]
            limit_id = limits.get("limit_id")
            windows = [(limits.get(key) or {}).get("used_percent") for key in ("primary", "secondary")]
            if isinstance(limit_id, str) and limit_id and (
                limits.get("rate_limit_reached_type") or limits.get("spend_control_reached") is True
                or any(isinstance(used, (int, float)) and used >= 100 for used in windows)
            ):
                result["buckets"].add(limit_id)
        if kind in {"error", "turn_error", "task_failed", "turn_failed", "task_complete", "turn_completed"}:
            error = payload.get("error") or payload
            if quota_error(error):
                result["quota"] = True
            if network_error(error) and kind != "error":
                result["network"] = True
        if kind in {"turn_aborted", "task_aborted"}:
            result["terminal"] = True
            # A manually interrupted turn is terminal even when an earlier event hit quota.
            result["manual_abort"] = payload.get("reason") not in {"interruptedByQuota", "quota"}
            active = False
        if kind in {"task_complete", "turn_completed", "task_failed", "turn_failed"}:
            result["terminal"] = True
            active = False
    if result["manual_abort"]:
        result["status"] = "interrupted"
        result["quota"] = False
        result["network"] = False
    elif result["terminal"] and (result["quota"] or result["network"]):
        result["status"] = "failed"
    return result


def sandbox_for(context):
    policy = (context.get("sandbox_policy") or {}).get("type")
    profile = (context.get("active_permission_profile") or {}).get("id")
    workspace = policy in {"workspace-write", "workspaceWrite"} and profile in {None, ":workspace"}
    full = policy in {"danger-full-access", "dangerFullAccess"} and profile in {None, ":danger-full-access"}
    if workspace or full:
        return "workspace-write"
    return "read-only"


def approval_for(context):
    original = context.get("approval_policy")
    if original == "untrusted" or isinstance(original, dict) and "granular" in original:
        return original
    return "on-request"


def marker_present(turn, marker):
    expected = f"【Codex Auto Resume {marker}】"
    return any(
        part.get("type") == "text" and expected in part.get("text", "")
        for item in turn.get("items", []) if item.get("type") == "userMessage"
        for part in item.get("content", [])
    )


def active_writer(error, thread_id):
    return error.code == -32600 and bool(re.fullmatch(
        rf"thread {re.escape(thread_id)} already has an active writer", error.message
    ))
