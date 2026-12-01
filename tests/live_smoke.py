"""Opt-in smoke test: two small subscription turns in a temporary, isolated chat."""
import asyncio
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from appserver import AppServer
import history
import network
from worker import Store, Worker


async def smoke(test_network):
    codex = shutil.which("codex")
    if not codex:
        raise SystemExit("codex is not on PATH")
    updates = asyncio.Queue()
    initial = AppServer(codex, lambda method, params: updates.put_nowait(params)
                        if method == "turn/completed" else None, lambda _: None)
    await initial.connect()
    account = await initial.call("account/read", {"refreshToken": False})
    assert account["account"]["type"] == "chatgpt"
    limits = await initial.call("account/rateLimits/read")
    real = limits["rateLimits"]
    assert limits.get("ordinaryUsageAllowed") is not False
    assert not real.get("rateLimitReachedType") and not real.get("spendControlReached")
    assert all(w["usedPercent"] < 95 for w in (real.get("primary"), real.get("secondary")) if w)
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    with tempfile.TemporaryDirectory(prefix="codex-auto-resume-live-") as folder:
        thread_id = None
        runner = None
        try:
            started = await initial.call("thread/start", {
                "cwd": folder, "model": "gpt-6.2-sol", "historyMode": "paginated",
                "approvalPolicy": "on-request", "sandbox": "read-only", "serviceTier": "default",
            })
            thread_id = started["thread"]["id"]
            token = "CAR-" + uuid.uuid4().hex[:12]
            first = await initial.call("turn/start", {"threadId": thread_id, "effort": "low", "input": [
                {"type": "text", "text": f"本轮只回答 OK。这个独立测试的下一轮只回复校验词 {token}。任何一轮都不要调用工具。"}
            ]})
            event = await asyncio.wait_for(updates.get(), 90)
            assert event["turn"]["id"] == first["turn"]["id"] and event["turn"]["status"] == "completed"
            await initial.close()
            now = [time.time()]
            remaining = [0]
            reset = now[0] + 90

            class SimulatedQuotaAppServer(AppServer):
                async def call(self, method, params=None, timeout=45):
                    if not test_network and method == "account/rateLimits/read":
                        return {"accountId": limits.get("accountId") or account["userId"],
                                "ordinaryUsageAllowed": True, "rateLimits": {"limitId": "codex", "primary": {
                                    "usedPercent": 100 - remaining[0], "windowDurationMins": 300,
                                    "resetsAt": int(reset if not remaining[0] else reset + 18000),
                                }}}
                    return await super().call(method, params, timeout=timeout)

            runner = SimulatedQuotaAppServer(codex, lambda *e: worker.event(*e), lambda m: worker.handle_request(m))
            db = Store(Path(folder) / "isolated.sqlite")
            worker = Worker(db, runner, codex_home, lambda _: None, now=lambda: now[0],
                            probe=network.reachable if test_network else None)
            real_shape = history.shape

            def simulated_interruption(thread, turn, home):
                result = real_shape(thread, turn, home)
                if thread["id"] == thread_id and turn and turn["id"] == first["turn"]["id"]:
                    result.update(status="failed", quota=not test_network, network=test_network, terminal=True)
                return result

            with patch("history.shape", side_effect=simulated_interruption):
                await worker.enroll(thread_id, 3)
                if test_network:
                    worker.network_event("offline")
                await worker.step()
                queued = db.row(thread_id)
                assert not queued["attempts"]
                if test_network:
                    assert queued["state"] == "waiting_network" and queued["due"] > now[0]
                    worker.network_event("online")
                else:
                    assert queued["state"] == "waiting"
                    remaining[0] = 98
                    now[0] = queued["due"] + 1
                await worker.step()
                state = db.row(thread_id)
                assert state["state"] == "running", state["detail"]
                for _ in range(30):
                    if db.row(thread_id)["state"] not in {"starting", "running"}:
                        break
                    await asyncio.sleep(1)
                    await worker.step()
                assert db.row(thread_id)["state"] == "completed", db.row(thread_id)["detail"]
                turns = await runner.turns(started["thread"], limit=1, view="full")
                messages = [item["text"].strip() for item in turns[0]["items"] if item["type"] == "agentMessage"]
                assert messages[-1] == token
                await worker.step()
                assert db.row(thread_id)["attempts"] == 1
                interruption = "simulated disconnection" if test_network else "simulated quota exhaustion"
                print(f"Live App Server smoke test: {interruption}, recovery, same ID, original context, completed, no replay.")
        finally:
            if runner:
                await runner.close()
            if thread_id:
                await initial.connect()
                await initial.call("thread/archive", {"threadId": thread_id})
            await initial.close()


if __name__ == "__main__":
    asyncio.run(smoke("--network" in sys.argv))
