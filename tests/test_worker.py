import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest
import uuid

from appserver import AppServer, Disconnected, RPCError
import history
import quota
from worker import ActionError, NETWORK_ERROR, Store, Worker


class Connection:
    def done(self):
        return False


class SimulatedAppServer:
    thread = AppServer.thread
    turns = AppServer.turns

    def __init__(self, home, now):
        self.reader = Connection()
        self.generation = 1
        self.version = "test"
        self.home = home
        self.now = now
        self.usage = {"codex": (2, 6)}
        self.selected_account = "test-account"
        self.ordinary = True
        self.threads = {}
        self.latest = {}
        self.loaded = set()
        self.writers = set()
        self.requests = []
        self.worker = None
        self.ambiguous = False
        self.paused_during_resume = False
        self.reset = now() + 600
        self.week = now() + 7200

    async def connect(self):
        pass

    def add(self, status="failed", hit_quota=True, model="gpt-6.2-sol", abort=None):
        thread_id = str(uuid.uuid4())
        path = self.home / "sessions" / f"rollout-2026-11-30T00-00-00-{thread_id}.jsonl"
        path.parent.mkdir(exist_ok=True)
        self.threads[thread_id] = {
            "id": thread_id, "name": "测试会话", "path": str(path), "cwd": str(self.home),
            "model": model, "modelProvider": "openai", "historyMode": "paginated", "reasoningEffort": "high",
            "updatedAt": self.now(),
        }
        turn = {"id": str(uuid.uuid4()), "status": status, "items": []}
        self.latest[thread_id] = turn
        log = [
            ("event_msg", {"type": "task_started", "turn_id": turn["id"]}),
            ("turn_context", {"turn_id": turn["id"], "model": model, "effort": "high",
                              "sandbox_policy": {"type": "workspace-write"}}),
        ]
        if hit_quota:
            log.append(("event_msg", {"type": "task_complete", "turn_id": turn["id"],
                                      "error": {"codex_error_info": "usage_limit_exceeded"}}))
        if abort:
            log.append(("event_msg", {"type": "turn_aborted", "turn_id": turn["id"], "reason": abort}))
        path.write_text("".join(json.dumps({"type": typ, "payload": val}) + "\n" for typ, val in log))
        return thread_id

    def complete(self, thread_id, status="completed", is_quota=False, is_network=False):
        turn = self.latest[thread_id]
        if is_quota:
            turn["error"] = {"codexErrorInfo": "usageLimitExceeded"}
        if is_network:
            turn["error"] = NETWORK_ERROR
        turn["status"] = status
        self.worker.event("turn/completed", {"threadId": thread_id, "turn": copy.deepcopy(turn)})

    def buckets(self):
        buckets = {}
        for key, usage in self.usage.items():
            primary, weekly = usage
            buckets[key] = {
                "limitId": key, "normalModelSlug": "gpt-special" if key == "model-tier" else None,
                "primary": {"usedPercent": primary, "resetsAt": self.reset, "windowDurationMins": 300},
                "secondary": {"usedPercent": weekly, "resetsAt": self.week, "windowDurationMins": 10080},
            }
        return buckets

    async def call(self, method, params=None, timeout=None):
        params = params or {}
        self.requests.append((method, params))
        task = params.get("threadId")
        if method == "account/read":
            return {"account": {"type": "chatgpt"}, "userId": self.selected_account}
        if method == "account/rateLimits/read":
            buckets = self.buckets()
            return {"accountId": self.selected_account, "ordinaryUsageAllowed": self.ordinary,
                    "rateLimits": buckets["codex"], "rateLimitsByLimitId": buckets}
        if method == "thread/list":
            ids = params.get("includedThreadIds", self.threads)
            return {"data": [self.threads[tid] for tid in ids if tid in self.threads]}
        if method == "thread/read":
            status = "active" if self.latest[task]["status"] == "inProgress" and task in self.loaded else "idle"
            return {"thread": {**self.threads[task], "status": {"type": status}}}
        if method == "thread/turns/list":
            return {"data": [copy.deepcopy(self.latest[task])]}
        if method == "thread/resume":
            if task in self.writers:
                raise RPCError(method, {"code": -32600, "message": f"thread {task} already has an active writer"})
            if self.paused_during_resume:
                await self.worker.controls("pause", value=True)
            self.loaded.add(task)
            t = self.threads[task]
            return {"thread": t, "cwd": t["cwd"], "model": t["model"], "modelProvider": "openai",
                    "serviceTier": "default", "approvalPolicy": "on-request",
                    "sandbox": {"type": "workspaceWrite" if params["sandbox"] == "workspace-write" else "readOnly"}}
        if method == "thread/unsubscribe":
            self.loaded.discard(task)
            return {}
        if method == "turn/start":
            assert task in self.loaded
            t = {"id": str(uuid.uuid4()), "status": "inProgress",
                 "items": [{"type": "userMessage", "content": params["input"]}]}
            self.latest[task] = t
            if self.ambiguous:
                raise Disconnected("simulated acknowledgement loss")
            return {"turn": copy.deepcopy(t)}
        if method == "turn/interrupt":
            self.complete(task, "interrupted")
            return {}
        raise AssertionError(f"Unexpected method {method}")

    starts = property(lambda self: [params for method, params in self.requests if method == "turn/start"])


class WorkerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-auto-resume-test-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.clock = 20000
        self.notes = []
        self.app = SimulatedAppServer(self.home, lambda: self.clock)
        self.worker = self.new_worker()
        self.addCleanup(lambda: self.worker.store.db.close())

    def new_worker(self):
        worker = Worker(Store(self.home / "test.sqlite"), self.app, self.home, self.notes.append,
                        now=lambda: self.clock)
        self.app.worker = worker
        return worker

    async def go(self, moment=None):
        if moment is not None:
            self.clock = moment
        await self.worker.step()

    def row(self, tid):
        return self.worker.store.row(tid)

    async def test_two_quota_failures_and_same_thread_completion(self):
        self.app.usage["codex"] = (100, 100)
        tid = self.app.add(status="completed")
        task = await self.worker.enroll(tid, 3)
        original = task["anchor"]
        self.assertEqual(task["state"], "waiting")
        await self.go()
        self.assertEqual(self.row(tid)["due"], self.app.week + quota.RESET_GRACE)
        first_quota_reads = sum(m == "account/rateLimits/read" for m, _ in self.app.requests)
        await self.go(self.app.reset + 25)
        self.assertEqual(first_quota_reads, sum(m == "account/rateLimits/read" for m, _ in self.app.requests))
        self.assertFalse(self.app.starts)
        self.app.usage["codex"] = (3, 10)
        await self.go(self.app.week + quota.RESET_GRACE)
        self.assertEqual(self.row(tid)["state"], "running")
        self.assertEqual(self.app.starts[0]["threadId"], tid)
        self.assertEqual(self.app.starts[0]["parentTurnId"], original)
        self.assertEqual(self.app.starts[0]["effort"], "high")
        self.assertFalse(self.app.starts[0]["sandboxPolicy"]["networkAccess"])
        turn = self.row(tid)["turn"]
        self.app.complete(tid, "failed", is_quota=True)
        self.app.usage["codex"] = (100, 12)
        self.app.reset = self.clock + 300
        await self.go()
        self.assertEqual(self.row(tid)["state"], "waiting")
        await self.go(self.clock + 10)
        self.assertEqual(self.row(tid)["due"], self.app.reset + 25)
        self.app.usage["codex"] = (1, 12)
        await self.go(self.app.reset + 25)
        self.assertEqual(len(self.app.starts), 2)
        self.assertEqual(self.app.starts[1]["parentTurnId"], turn)
        self.app.complete(tid)
        await self.go()
        self.assertEqual(self.row(tid)["state"], "completed")
        await self.go(self.clock + 3600)
        self.assertEqual(len(self.app.starts), 2)
        self.assertTrue(self.notes)

    async def test_model_quota_priority_and_pause(self):
        special = self.app.add(model="gpt-special")
        high = self.app.add()
        low = self.app.add()
        self.app.usage["model-tier"] = (100, 2)
        await self.worker.enroll(special, 5)
        await self.worker.enroll(high, 2)
        await self.worker.enroll(low, 1)
        await self.worker.controls("priority", high, 4)
        await self.worker.controls("pause", value=True)
        await self.go()
        self.assertFalse(self.app.starts)
        await self.worker.controls("pause", value=False)
        await self.go()
        self.assertEqual(self.row(special)["due"], self.app.reset + 25)
        await self.go()
        self.assertEqual(self.app.starts[0]["threadId"], high)
        await self.go()
        self.assertEqual(len(self.app.starts), 1)
        self.app.complete(high)
        await self.worker.controls("enable", low, False)
        await self.go()
        self.assertEqual(len(self.app.starts), 1)

    async def test_quota_reserve_blocks_at_equality_and_releases_after_both_windows_recover(self):
        task = self.app.add()
        self.app.usage["codex"] = (90, 95)
        await self.worker.controls("quota-reserve", value=10)
        await self.worker.enroll(task, 3)
        await self.go()
        self.assertFalse(self.app.starts)
        self.assertEqual(self.row(task)["state"], "waiting_reserve")
        self.assertEqual(self.row(task)["due"], self.app.week + quota.RESET_GRACE)

        self.app.usage["codex"] = (10, 90)
        self.clock = self.app.reset + quota.RESET_GRACE
        await self.worker.refresh()
        await self.go()
        self.assertFalse(self.app.starts)
        self.assertEqual(self.row(task)["state"], "waiting_reserve")

        self.app.usage["codex"] = (10, 89)
        self.clock += 60
        await self.worker.refresh()
        self.assertEqual(self.row(task)["due"], self.clock)
        await self.go()
        self.assertEqual([start["threadId"] for start in self.app.starts], [task])

    async def test_model_reserve_holds_only_applicable_tasks(self):
        special = self.app.add(model="gpt-special")
        ordinary = self.app.add()
        self.app.usage["model-tier"] = (91, 2)
        await self.worker.controls("quota-reserve", value=10)
        await self.worker.enroll(special, 5)
        await self.worker.enroll(ordinary, 1)
        await self.go()
        self.assertEqual(self.row(special)["state"], "waiting_reserve")
        await self.go()
        self.assertEqual([start["threadId"] for start in self.app.starts], [ordinary])
        await self.worker.controls("quota-reserve", value=100)
        self.assertEqual(self.row(ordinary)["state"], "running")

    async def test_quota_reserve_persists_and_lowering_it_rechecks_the_queue(self):
        task = self.app.add()
        self.app.usage["codex"] = (95, 0)
        await self.worker.controls("quota-reserve", value=10)
        await self.worker.enroll(task, 3)
        await self.go()
        self.worker.store.db.close()
        self.worker = self.new_worker()
        self.assertEqual(self.worker.status()["quotaReserve"], 10)
        with self.assertRaises(ActionError):
            await self.worker.controls("quota-reserve", value=True)
        self.assertEqual(self.worker.status()["quotaReserve"], 10)
        await self.worker.controls("quota-reserve", value=0)
        self.assertEqual(self.row(task)["due"], self.clock)
        await self.go()
        self.assertEqual([start["threadId"] for start in self.app.starts], [task])

    async def test_quota_reserve_is_rechecked_after_acquiring_the_writer(self):
        task = self.app.add()
        self.app.usage["codex"] = (90, 0)
        await self.worker.enroll(task, 3)
        call = self.app.call

        async def set_reserve_after_resume(method, params=None, timeout=None):
            result = await call(method, params, timeout)
            if method == "thread/resume":
                await self.worker.controls("quota-reserve", value=10)
            return result

        self.app.call = set_reserve_after_resume
        await self.go()
        self.assertEqual(self.row(task)["state"], "waiting_reserve")
        self.assertFalse(self.app.starts)
        self.assertNotIn(task, self.app.loaded)

    async def test_desktop_writer_and_user_stop(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        self.app.writers.add(tid)
        await self.go()
        self.assertFalse(self.app.starts)
        self.assertEqual("waiting_writer", self.row(tid)["state"])
        self.assertLessEqual(self.row(tid)["due"] - self.clock, 60)
        self.assertIn("写入权", self.row(tid)["detail"])
        quota_reads = sum(method == "account/rateLimits/read" for method, _ in self.app.requests)
        await self.go(self.row(tid)["due"])
        self.assertEqual(quota_reads, sum(method == "account/rateLimits/read" for method, _ in self.app.requests))
        self.app.writers.clear()
        await self.worker.controls("recheck", tid)
        await self.go()
        self.assertEqual(self.row(tid)["state"], "running")
        await self.worker.controls("stop", tid)
        await self.go(self.clock + 3600)
        self.assertEqual(self.row(tid)["state"], "stopped")
        self.assertEqual(len(self.app.starts), 1)

    async def test_writer_recheck_detects_a_new_desktop_turn_without_restarting(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        self.app.writers.add(tid)
        await self.go()
        self.app.latest[tid] = {"id": str(uuid.uuid4()), "status": "interrupted", "items": []}
        await self.worker.controls("recheck", tid)
        await self.go()
        self.assertEqual(self.row(tid)["state"], "stopped")
        self.assertIn("桌面客户端已开始新回合", self.row(tid)["detail"])
        self.assertFalse(self.app.starts)

    async def test_writer_recheck_checks_fresh_quota_after_lock_is_released(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        self.app.writers.add(tid)
        await self.go()
        self.clock += 60
        self.app.usage["codex"] = (0, 100)
        self.app.writers.clear()
        await self.go()
        self.assertEqual(self.row(tid)["state"], "waiting")
        self.assertEqual(self.row(tid)["due"], self.app.week + quota.RESET_GRACE)
        self.assertFalse(self.app.starts)

    async def test_native_interruption_and_completed_turn_are_terminal(self):
        cancelled = self.app.add(status="interrupted", hit_quota=True, abort="interrupted")
        replaced = self.app.add(status="interrupted", hit_quota=True, abort="replaced")
        completed = self.app.add(status="completed", hit_quota=False)
        await self.worker.enroll(cancelled, 3)
        await self.worker.enroll(replaced, 3)
        await self.worker.enroll(completed, 3)
        self.assertEqual(self.row(cancelled)["state"], "stopped")
        self.assertEqual(self.row(replaced)["state"], "stopped")
        self.assertEqual(self.row(completed)["state"], "completed")
        await self.go()
        self.assertFalse(self.app.starts)
        with self.assertRaises(ActionError):
            await self.worker.enroll(completed, 2)

    async def test_watches_inflight_then_detects_quota(self):
        tid = self.app.add(status="interrupted", hit_quota=False)
        self.app.writers.add(tid)
        await self.worker.enroll(tid, 3)
        await self.go(self.row(tid)["due"])
        self.assertEqual(self.row(tid)["state"], "watching")
        t = self.app.latest[tid]
        t.update(status="failed", error={"codexErrorInfo": "usageLimitExceeded"})
        self.app.usage["codex"] = (100, 4)
        await self.go(self.row(tid)["due"])
        self.assertEqual(self.row(tid)["state"], "waiting")
        self.assertFalse(self.app.starts)

    async def test_discovers_interrupted_sessions_without_enrolling(self):
        quota = self.app.add()
        network = self.app.add(status="failed", hit_quota=False)
        self.app.latest[network]["error"] = NETWORK_ERROR
        completed = self.app.add(status="completed", hit_quota=False)
        enrolled = self.app.add()
        await self.worker.enroll(enrolled, 2)
        await self.worker.discover()
        candidates = {item["id"]: item for item in self.worker.status()["candidates"]}
        self.assertEqual(set(candidates), {quota, network})
        self.assertEqual(candidates[quota]["reason"], "quota")
        self.assertEqual(candidates[network]["reason"], "network")
        self.assertEqual(candidates[quota]["title"], "测试会话")
        self.assertNotIn(completed, candidates)
        self.assertNotIn(enrolled, candidates)
        self.assertEqual([task["id"] for task in self.worker.store.rows()], [enrolled])
        self.assertGreater(self.worker.discover_at, 0)
        self.assertGreater(self.worker.discover_due, self.clock)

    async def test_candidate_clears_after_a_new_completed_turn(self):
        tid = self.app.add()
        await self.worker.discover()
        self.assertEqual([item["id"] for item in self.worker.status()["candidates"]], [tid])
        self.app.latest[tid] = {"id": str(uuid.uuid4()), "status": "completed", "items": []}
        self.app.threads[tid]["updatedAt"] = self.clock + 60
        await self.worker.discover()
        self.assertEqual(self.worker.status()["candidates"], [])

    async def test_ignored_candidate_is_not_listed_by_later_scans(self):
        tid = self.app.add()
        await self.worker.discover()
        self.assertEqual([item["id"] for item in self.worker.status()["candidates"]], [tid])
        self.worker.ignore_candidate(tid)
        self.assertEqual(self.worker.status()["candidates"], [])
        await self.worker.discover()
        self.assertEqual(self.worker.status()["candidates"], [])
        # A new desktop turn does not bring an ignored session back.
        self.app.threads[tid]["updatedAt"] = self.clock + 120
        self.app.latest[tid] = {"id": str(uuid.uuid4()), "status": "failed", "items": [],
                                "error": {"codexErrorInfo": "usageLimitExceeded"}}
        await self.worker.discover()
        self.assertEqual(self.worker.status()["candidates"], [])
        # The ignore survives a daemon restart and still permits manual enrollment.
        self.worker.store.db.close()
        self.worker = self.new_worker()
        await self.worker.discover()
        self.assertEqual(self.worker.status()["candidates"], [])
        await self.worker.enroll(tid, 3)
        self.assertEqual(self.worker.store.row(tid)["state"], "waiting")

    async def test_discovery_keeps_candidates_when_app_server_fails(self):
        tid = self.app.add()
        await self.worker.discover()
        before = self.worker.status()["candidates"]
        self.assertEqual([item["id"] for item in before], [tid])
        original = self.app.call

        async def broken(method, params=None, timeout=None):
            if method == "thread/list":
                raise Disconnected("simulated")
            return await original(method, params, timeout)

        self.app.call = broken
        await self.worker.discover()
        self.assertEqual(self.worker.status()["candidates"], before)
        self.assertGreater(self.worker.discover_due, self.clock)
        self.app.call = original

    async def test_authorizing_a_candidate_enrolls_it_as_waiting(self):
        tid = self.app.add()
        await self.worker.discover()
        await self.worker.enroll(tid, 3)
        self.assertEqual(self.worker.store.row(tid)["state"], "waiting")
        await self.worker.discover()
        self.assertEqual(self.worker.status()["candidates"], [])

    async def test_daemon_restart_reconciles_ambiguous_dispatch(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        self.app.ambiguous = True
        await self.go()
        self.assertEqual(self.row(tid)["state"], "starting")
        self.worker.store.db.close()
        self.app.latest[tid]["status"] = "completed"
        self.worker = self.new_worker()
        await self.go(self.row(tid)["due"])
        self.assertEqual(self.row(tid)["state"], "completed")
        self.assertEqual(len(self.app.starts), 1)

    async def test_daemon_restart_never_replays_unconfirmed_dispatch(self):
        tid = self.app.add()
        original = copy.deepcopy(self.app.latest[tid])
        await self.worker.enroll(tid, 3)
        self.app.ambiguous = True
        await self.go()
        self.worker.store.db.close()
        self.app.latest[tid] = original
        self.worker = self.new_worker()
        await self.go(self.row(tid)["due"])
        self.assertEqual(self.row(tid)["state"], "attention")
        self.assertEqual(len(self.app.starts), 1)

    async def test_repeated_unknown_bucket_requires_actual_reset(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        await self.go()
        self.app.complete(tid, "failed", is_quota=True)
        await self.go()
        await self.go(self.clock + 10)
        self.assertEqual(self.row(tid)["state"], "waiting")
        self.assertEqual(self.row(tid)["due"], self.app.reset + 25)
        old_reset = self.app.reset
        self.app.reset += 18000
        await self.go(old_reset + quota.RESET_GRACE)
        self.assertEqual(len(self.app.starts), 2)

    async def test_account_change_and_pause_during_acquisition(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        self.app.paused_during_resume = True
        await self.go()
        self.assertFalse(self.app.starts)
        self.app.selected_account = "a-different-account"
        await self.worker.controls("pause", value=False)
        await self.worker.refresh()
        await self.go()
        self.assertEqual(self.row(tid)["state"], "attention")
        self.assertFalse(self.app.starts)

    async def test_external_resume_supersedes_tracked_turn(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        self.app.latest[tid] = {"id": str(uuid.uuid4()), "status": "completed", "items": []}
        await self.go()
        self.assertEqual(self.row(tid)["state"], "completed")
        self.assertFalse(self.app.starts)

    async def test_approval_request_never_replays(self):
        async def reject(request_id):
            self.assertEqual(request_id, 41)
        self.app.reject = reject
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        await self.go()
        self.worker.handle_request({"id": 41, "params": {"threadId": tid}})
        await asyncio.sleep(0)
        self.app.complete(tid)
        await self.go()
        self.assertEqual(self.row(tid)["state"], "attention")
        self.assertEqual(len(self.app.starts), 1)

    async def test_reconnect_wakes_network_queue_without_waiting_for_its_timer(self):
        tid = self.app.add(status="inProgress", hit_quota=False)
        await self.worker.enroll(tid, 3)
        self.worker.network_event("offline")
        self.app.latest[tid].update(status="failed", error=NETWORK_ERROR)
        await self.go(self.row(tid)["due"])
        self.assertEqual(self.row(tid)["state"], "waiting_network")
        old_due = self.row(tid)["due"]
        self.assertGreater(old_due, self.clock)
        self.assertEqual(self.worker.status()["network"], "offline")
        self.assertFalse(self.app.starts)
        self.worker.network_event("online")
        await self.go(self.clock + 1)
        self.assertLess(self.clock, old_due)
        self.assertEqual(self.row(tid)["state"], "running")
        self.assertEqual(self.app.starts[0]["threadId"], tid)
        self.assertIn("网络中断", self.app.starts[0]["input"][0]["text"])
        self.app.complete(tid)
        await self.go()
        self.worker.network_event("wake")
        await self.go()
        self.assertEqual(self.row(tid)["state"], "completed")
        self.assertEqual(len(self.app.starts), 1)

    async def test_wifi_can_return_before_the_internet(self):
        internet = False
        async def probe():
            return internet
        self.worker.probe = probe
        tid = self.app.add(status="inProgress", hit_quota=False)
        await self.worker.enroll(tid, 3)
        self.app.latest[tid].update(status="failed", error=NETWORK_ERROR)
        self.worker.network_event("offline")
        reads = sum(method == "account/rateLimits/read" for method, _ in self.app.requests)
        self.worker.network_event("online")
        await self.go()
        self.assertEqual(self.row(tid)["state"], "waiting_network")
        self.assertEqual(self.worker.status()["network"], "reconnecting")
        self.assertEqual(reads, sum(method == "account/rateLimits/read" for method, _ in self.app.requests))
        self.assertFalse(self.app.starts)
        internet = True
        await self.go(self.row(tid)["due"])
        self.assertEqual(self.worker.status()["network"], "online")
        self.assertEqual(len(self.app.starts), 1)

    async def test_reconnection_still_obeys_weekly_quota(self):
        tid = self.app.add(status="failed", hit_quota=False)
        self.app.latest[tid]["error"] = NETWORK_ERROR
        await self.worker.enroll(tid, 3)
        self.app.usage["codex"] = (8, 100)
        self.worker.network_event("offline")
        self.worker.network_event("online")
        await self.go()
        self.assertEqual(self.row(tid)["state"], "waiting")
        scheduled = self.row(tid)["due"]
        self.assertEqual(scheduled, self.app.week + quota.RESET_GRACE)
        self.worker.network_event("wake")
        await self.go(self.clock + 2)
        self.assertFalse(self.app.starts)
        self.assertEqual(self.row(tid)["due"], scheduled)
        self.app.usage["codex"] = (8, 3)
        await self.go(scheduled)
        self.assertEqual(len(self.app.starts), 1)

    async def test_disconnect_during_automatic_turn_and_stop_before_reconnect(self):
        tid = self.app.add()
        await self.worker.enroll(tid, 3)
        await self.go()
        self.assertEqual(self.row(tid)["state"], "running")
        self.worker.network_event("offline")
        self.app.complete(tid, "failed", is_network=True)
        await self.go()
        self.assertEqual(self.row(tid)["state"], "waiting_network")
        await self.worker.controls("stop", tid)
        self.worker.network_event("online")
        await self.go(self.clock + 60)
        self.assertEqual(self.row(tid)["state"], "stopped")
        self.assertEqual(len(self.app.starts), 1)

    async def test_reconnect_abandons_a_quota_read_from_the_old_connection(self):
        old_call = self.app.call
        reading = asyncio.Event()
        cancelled = asyncio.Event()
        async def hold_first_quota(method, params=None, timeout=None):
            if method == "account/rateLimits/read" and not reading.is_set():
                reading.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return await old_call(method, params, timeout)
        self.app.call = hold_first_quota
        refresh = asyncio.create_task(self.worker.refresh())
        await asyncio.wait_for(reading.wait(), timeout=1)
        self.worker.network_event("offline")
        self.worker.network_event("online")
        self.assertFalse(await asyncio.wait_for(refresh, timeout=1))
        self.assertTrue(cancelled.is_set())
        self.assertTrue(await self.worker.refresh())


class QuotaTests(unittest.TestCase):
    def test_paid_or_workspace_block_overrides_windows(self):
        data = {"ordinaryUsageAllowed": False, "rateLimits": {"limitId": "codex",
                "primary": {"usedPercent": 2, "windowDurationMins": 300, "resetsAt": 600}}}
        self.assertEqual(quota.blockers(quota.snapshot(data, 100), "gpt"), {"account": None})
        data["ordinaryUsageAllowed"] = True
        data["rateLimits"]["spendControlReached"] = True
        self.assertEqual(quota.blockers(quota.snapshot(data, 100), "gpt"), {"codex": 600})

    def test_unstructured_transient_error_does_not_trigger_subscription_resume(self):
        self.assertFalse(history.quota_error({"codexErrorInfo": "rateLimitExceeded"}))
        self.assertFalse(history.quota_error({"message": "quota hit, retry"}))
        self.assertTrue(history.quota_error({"codexErrorInfo": "usageLimitExceeded"}))

    def test_network_recovery_requires_transport_failure_without_http_status(self):
        self.assertTrue(history.network_error(NETWORK_ERROR))
        self.assertTrue(history.network_error({"codex_error_info": {"response_stream_disconnected": {
            "http_status_code": None,
        }}}))
        self.assertFalse(history.network_error({"codexErrorInfo": {"responseStreamConnectionFailed": {
            "httpStatusCode": 429,
        }}}))
        self.assertFalse(history.network_error({"message": "Please check the network"}))


if __name__ == "__main__":
    unittest.main()
