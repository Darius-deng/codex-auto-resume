"""Mac installation smoke test with a disposable LaunchAgent and App Server fixture."""
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import install

THREAD = "01234567-0000-7000-8000-000000000001"
ORIGINAL = "01234567-0000-7000-8000-000000000002"
RUNS = ("01234567-0000-7000-8000-000000000003", "01234567-0000-7000-8000-000000000004")


def write_json(path, value):
    staging = path.with_suffix(".tmp")
    staging.write_text(json.dumps(value))
    staging.replace(path)


def fixture():
    home = Path(os.environ["CODEX_HOME"])
    state_path = home / "fixture.json"
    cwd = str(home / "project")
    path = home / "sessions" / f"rollout-2026-11-30T00-00-00-{THREAD}.jsonl"
    thread = {"id": THREAD, "name": "隔离测试会话", "cwd": cwd, "path": str(path),
              "originator": "Codex Desktop", "modelProvider": "openai", "model": "gpt-6.2-sol",
              "historyMode": "paginated", "reasoningEffort": "high", "status": {"type": "idle"}}
    quota_error = {"codexErrorInfo": "usageLimitExceeded"}
    allowed = False
    owns_writer = False

    def send(message):
        print(json.dumps(message), flush=True)

    for line in sys.stdin:
        req = json.loads(line)
        method, params = req.get("method"), req.get("params", {})
        if not method or "id" not in req:
            continue
        if method == "initialize":
            response = {"version": "test-app-server"}
        elif method == "account/read":
            response = {"account": {"type": "chatgpt"}, "userId": "isolated-test"}
        elif method == "account/rateLimits/read":
            state = json.loads(state_path.read_text())
            resets = state["reset"]
            allowed = time.time() >= resets
            base = {"limitId": "codex", "primary": {"usedPercent": 10 if allowed else 100,
                    "windowDurationMins": 300, "resetsAt": resets + (18000 if allowed else 0)}}
            response = {"ordinaryUsageAllowed": True, "rateLimits": base}
        elif method == "thread/list":
            response = {"data": [thread] if THREAD in params.get("includedThreadIds", [THREAD]) else []}
        elif method == "thread/read":
            response = {"thread": thread}
        elif method == "thread/turns/list":
            state = json.loads(state_path.read_text())
            response = {"data": [state["turn"]]}
        elif method == "thread/resume":
            assert params["threadId"] == THREAD and params["model"] == thread["model"]
            owns_writer = True
            response = {"thread": thread, "cwd": cwd, "model": thread["model"], "modelProvider": "openai",
                        "serviceTier": "default", "approvalPolicy": "on-request", "sandbox": {"type": "readOnly"}}
        elif method == "thread/unsubscribe":
            owns_writer = False
            response = {"status": "unsubscribed"}
        elif method == "turn/start":
            state = json.loads(state_path.read_text())
            assert owns_writer and allowed and params["threadId"] == THREAD and params["cwd"] == cwd
            assert params["parentTurnId"] == state["turn"]["id"] and params["effort"] == "high"
            assert params["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
            attempt = state["attempts"]
            next_id = RUNS[attempt]
            state["attempts"] += 1
            success = attempt > 0
            end = {"id": next_id, "status": "completed" if success else "failed",
                   "items": [{"type": "userMessage", "content": params["input"]}]}
            if not success:
                end["error"] = quota_error
                state["reset"] = int(time.time()) + 12
            state["turn"] = end
            write_json(state_path, state)
            send({"id": req["id"], "result": {"turn": {"id": next_id, "status": "inProgress"}}})
            send({"method": "turn/completed", "params": {"threadId": THREAD, "turn": end}})
            continue
        else:
            raise AssertionError(f"Unexpected RPC {method}")
        send({"id": req["id"], "result": response})


def wait_for(check, timeout=50):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            result = check()
            if result:
                return result
        except OSError:
            pass
        time.sleep(.25)
    raise RuntimeError("Timed out waiting for the local test service")


def api(path, payload=None, origin=None, authorized=True):
    root = install.STATE
    port = (root / "dashboard-port").read_text()
    headers = {"Content-Type": "application/json"}
    if authorized:
        headers["Authorization"] = "Bearer " + (root / "access-token").read_text()
    if origin:
        headers["Origin"] = origin
    request = Request(f"http://127.0.0.1:{port}/api/{path}", headers=headers,
                      data=json.dumps(payload).encode() if payload is not None else None)
    with urlopen(request, timeout=8) as result:
        return json.load(result)


def integration():
    with tempfile.TemporaryDirectory(prefix="codex-auto-resume-install-test-") as folder:
        root = Path(folder)
        home = root / ".codex-test"
        name = "Codex Auto Resume Isolated Test"
        label = "local.codex-auto-resume.test." + uuid.uuid4().hex[:12]
        host = root / "fake-codex"
        host.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} "
                        f"{shlex.quote(str(Path(__file__).resolve()))} --fixture\n")
        host.chmod(0o700)
        session = home / "sessions" / f"rollout-2026-11-30T00-00-00-{THREAD}.jsonl"
        session.parent.mkdir(parents=True)
        (home / "project").mkdir()
        session.write_text("{}\n")
        file = home / "fixture.json"
        write_json(file, {"reset": int(time.time()) + 25, "attempts": 0,
                          "turn": {"id": ORIGINAL, "status": "failed", "items": [],
                                   "error": {"codexErrorInfo": "usageLimitExceeded"}}})
        with patch.multiple(install, APP=root / "Applications" / f"{name}.app", STATE=root / "State",
                            PLIST=root / "LaunchAgents" / f"{label}.plist", LOGS=root / "Logs",
                            LABEL=label, NAME=name, BUNDLED_CODEX=host), patch.dict(os.environ, CODEX_HOME=str(home)):
            real_bootstrap = install.bootstrap

            def setup_test_agent():
                # Native notifications have a separate live smoke test. Disable the GUI
                # launcher here so the isolated process cannot touch the production app.
                with install.PLIST.open("rb") as handle:
                    data = plistlib.load(handle)
                args = data["ProgramArguments"]
                args[args.index("--app") + 1] = str(root / "disabled-test-notifications.app")
                install.plist(install.PLIST, data)
                real_bootstrap()

            try:
                with patch.object(install, "bootstrap", side_effect=setup_test_agent):
                    install.install()
                for allow, origin, expected in ((False, None, 401), (True, "https://example.org", 403)):
                    try:
                        api("status", origin=origin, authorized=allow)
                        raise AssertionError("Unauthorized test request was accepted")
                    except HTTPError as error:
                        assert error.code == expected
                assert api("threads")[0]["id"] == THREAD
                assert api("pause", {"value": True})["paused"]
                assert api("enroll", {"id": THREAD, "value": 3})["tasks"][0]["state"] == "waiting"
                assert api("priority", {"id": THREAD, "value": 5})["tasks"][0]["priority"] == 5
                subprocess.run(["/bin/launchctl", "kill", "SIGKILL", f"{install.GUI}/{label}"], check=True)
                wait_for(lambda: (data := api("status"))["paused"] and data["tasks"][0]["priority"] == 5)
                assert not api("pause", {"value": False})["paused"]
                due = wait_for(lambda: (task := api("status")["tasks"][0])["due"] > time.time() + 5 and task["due"])
                assert not json.loads(file.read_text())["attempts"]
                print("Isolated app installed, authorization and SQLite survived SIGKILL, waiting for quota.", flush=True)
                task = wait_for(lambda: (task := api("status")["tasks"][0])["state"] == "waiting"
                                and task["attempts"] == 1 and task["due"] > due and task, timeout=60)
                assert json.loads(file.read_text())["attempts"] == 1
                print("First continuation exhausted quota again and reentered the queue.", flush=True)
                final = wait_for(lambda: (task := api("status")["tasks"][0])["state"] == "completed" and task,
                                 timeout=80)
                assert final["attempts"] == 2 and not final["enabled"]
                assert len(api(f"logs/{THREAD}")) >= 7
                assert json.loads(file.read_text())["turn"]["id"] == RUNS[1]
                baseline = install.PLIST.read_bytes()
                with patch.object(install, "await_dashboard", side_effect=RuntimeError("simulated update failure")):
                    try:
                        install.install()
                    except RuntimeError as error:
                        assert str(error) == "simulated update failure"
                    else:
                        raise AssertionError("Update should have rolled back")
                assert install.PLIST.read_bytes() == baseline
                assert wait_for(lambda: api("status"))["tasks"][0]["state"] == "completed"
                print("Full quota lifecycle and rollback verified.", flush=True)
                install.uninstall(purge=False)
                assert not install.loaded() and not install.APP.exists() and not install.PLIST.exists()
                assert (install.STATE / "tasks.sqlite3").is_file()
                install.uninstall(purge=True)
                assert not install.STATE.exists() and not install.LOGS.exists()
                print("Uninstall verified with both retention and purge.", flush=True)
            finally:
                install.uninstall(purge=True)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--fixture"]:
        fixture()
    else:
        integration()
