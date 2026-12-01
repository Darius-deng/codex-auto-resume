"""Persistent, opt-in scheduling for interrupted Codex turns."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from appserver import Disconnected, RPCError
import history
import quota
from reset_cards import DISCOVERY, ResetCards

OBSERVE = 120
RECONNECT_OBSERVE = 10
WRITER_RECHECK = 60
RPC_RECHECK = 300
WRITER_WAIT_DETAIL = "桌面客户端仍持有会话写入权。"
RUNNING_RECHECK = 60
DISCOVER = 60
DISCOVER_LIMIT = 40
CONTINUE = (
    "请在原会话中继续上一轮因{reason}而未完成的任务。"
    "先核对已有进度和修改，从中断处接着完成，保留原有目标与约束。"
    "如果任务实际已经完成、需要用户输入，或需要额外权限，请说明情况并结束本轮。"
)
FINAL = {"completed", "stopped", "attention"}
ACTIVE = {"starting", "running"}
WAITING = {"waiting", "waiting_network", "waiting_writer", "waiting_reserve"}
NETWORK_ERROR = {"codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": None}}}
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
ROW_KEYS = {
    "title", "cwd", "model", "effort", "tier", "state", "enabled", "priority", "anchor",
    "root", "turn", "marker", "due", "detail", "scope", "required_buckets", "first_check",
    "attempts", "updated", "stopped_by_user", "unknown_window",
}


class ActionError(ValueError):
    pass


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA synchronous = FULL;
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, cwd TEXT NOT NULL, model TEXT,
                effort TEXT, tier TEXT, state TEXT NOT NULL, enabled INTEGER NOT NULL,
                priority INTEGER NOT NULL, anchor TEXT, root TEXT, turn TEXT, marker TEXT,
                due REAL, detail TEXT NOT NULL, scope TEXT NOT NULL, required_buckets TEXT DEFAULT '[]',
                first_check INTEGER NOT NULL DEFAULT 1, attempts INTEGER NOT NULL DEFAULT 0,
                updated REAL NOT NULL, stopped_by_user INTEGER NOT NULL DEFAULT 0, unknown_window TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, task TEXT NOT NULL, at REAL NOT NULL, message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_task ON events(task, seq DESC);
            CREATE INDEX IF NOT EXISTS tasks_due ON tasks(state, enabled, due, priority DESC);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        if "unknown_window" not in {column["name"] for column in self.db.execute("PRAGMA table_info(tasks)")}:
            with self.db:
                self.db.execute("ALTER TABLE tasks ADD COLUMN unknown_window TEXT")
        with self.db:
            self.db.execute(
                "UPDATE tasks SET state = 'waiting_writer', due = 0 WHERE state = 'waiting' AND detail = ?",
                (WRITER_WAIT_DETAIL,),
            )

    def setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, json.dumps(value)))

    def row(self, task_id):
        row = self.db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    def rows(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM tasks ORDER BY priority DESC, updated DESC")]

    def logs(self, task_id):
        return [dict(row) for row in self.db.execute(
            "SELECT at, message FROM events WHERE task = ? ORDER BY seq DESC LIMIT 120", (task_id,))]

    def update(self, task_id, now, message=None, create=False, **values):
        values["updated"] = now
        if message:
            values["detail"] = message
        if not set(values) <= ROW_KEYS:
            raise ValueError("Unknown SQLite task column")
        with self.db:
            if create:
                fields = ",".join(("id", *values))
                slots = ",".join("?" for _ in range(len(values) + 1))
                self.db.execute(f"INSERT INTO tasks ({fields}) VALUES ({slots})", (task_id, *values.values()))
            else:
                assignments = ",".join(f"{key} = ?" for key in values)
                self.db.execute(f"UPDATE tasks SET {assignments} WHERE id = ?", (*values.values(), task_id))
            if message:
                self.db.execute("INSERT INTO events (task, at, message) VALUES (?, ?, ?)", (task_id, now, message))


class Worker:
    def __init__(self, store, app, codex_home, notify, now=time.time, probe=None):
        self.store = store
        self.app = app
        self.codex_home = Path(codex_home).resolve()
        self.notify = notify
        self.now = now
        self.paused = store.setting("paused", False)
        self.quota_reserve = store.setting("quota_reserve", 0)
        self.quota = store.setting("quota")
        self.scope = None
        self.quota_due = 0
        self.quota_error = None
        self.failures = 0
        self.probe = probe
        self.network_online = None
        self.network_problem = False
        self.network_epoch = 0
        self.network_failures = 0
        self.observe_fast_until = 0
        self.signal = asyncio.Event()
        self.connection_changed = asyncio.Event()
        self.quota_lock = asyncio.Lock()
        self.active = None
        self.approval_required = set()
        self.finished = {}
        self.transient_errors = {}
        self.pending_tasks = set()
        self.resets = ResetCards(self)
        dismissed = store.setting("discover_dismissed", {})
        self.dismissed = dismissed if isinstance(dismissed, dict) else {}
        self.candidates = {}
        self.discover_due = 0
        self.discover_at = 0
        self.discover_failures = 0

    def wake(self):
        self.signal.set()

    def network_event(self, event):
        if event not in {"online", "offline", "wake", "unknown"}:
            return
        now = self.now()
        if event == "offline":
            if self.network_online is False:
                return
            self.network_online = False
            self.invalidate_connection()
            self.defer_network()
        elif event == "unknown":
            was_offline = self.network_online is False
            self.network_online = None
            if was_offline:
                self.check_connection()
        else:
            if event == "online":
                if self.network_online is True and not self.network_problem:
                    return
                self.network_online = True
            elif self.network_online is False:
                self.network_online = None
            self.check_connection()
            self.network_failures = 0
            self.observe_fast_until = now + OBSERVE
            for task in self.store.rows():
                if task["enabled"] and task["state"] in {"watching", "waiting_network"}:
                    self.change(task["id"], due=now)
        self.wake()

    def check_connection(self):
        self.invalidate_connection()
        self.network_problem = True
        self.quota_error = "正在确认 Codex 连接和额度。"
        self.quota_due = self.now()
        self.wake()

    def invalidate_connection(self):
        self.network_epoch += 1
        self.scope = None
        self.connection_changed.set()
        self.connection_changed = asyncio.Event()
        self.resets.invalidate()
        # A new connection can see sessions that were written while it was down.
        self.discover_due = 0

    def defer_network(self):
        self.network_problem = True
        self.scope = None
        self.resets.invalidate()
        self.network_failures += 1
        offline = self.network_online is False
        self.quota_error = "等待网络连接。" if offline else "等待重新连接 Codex。"
        delay = 60 if offline else min(20, 2 ** min(self.network_failures, 5))
        self.quota_due = self.now() + delay

    def change(self, task_id, message=None, ping=False, **values):
        self.store.update(task_id, self.now(), message, **values)
        if ping and message:
            self.notify(message)
        self.wake()

    async def refresh(self, recent=0, for_resets=False):
        async with self.quota_lock:
            now = self.now()
            if self.network_problem and now < self.quota_due:
                return False
            if self.network_online is False:
                self.defer_network()
                return False
            if recent:
                if for_resets and self.resets.verified and now - self.resets.read_at <= recent:
                    return True
                if not for_resets and self.scope and self.quota and now - self.quota["at"] <= recent and not self.quota_error:
                    return True
            epoch = self.network_epoch
            try:
                if self.network_problem and self.probe and not await self.probe():
                    if epoch == self.network_epoch:
                        self.defer_network()
                    return False
                if epoch != self.network_epoch:
                    return False
                await self.app.connect()
                account = await self.app.call("account/read", {"refreshToken": False})
                if (account.get("account") or {}).get("type") != "chatgpt":
                    raise ActionError("App Server 未发现 ChatGPT 订阅登录。")
                if epoch != self.network_epoch:
                    return False
                data = await self.read_quota()
                if data is None or epoch != self.network_epoch:
                    return False
                account_id = data.get("accountId")
                identity = account_id or account.get("userId")
                if not isinstance(identity, str) or not identity:
                    raise ActionError("App Server 未返回可校验的订阅身份。")
                now = self.now()
                account_scope = hashlib.sha256(identity.encode()).hexdigest()
                reset_scope = account_scope if isinstance(account_id, str) and account_id else None
                state = quota.snapshot(data, now)
                has_quota = bool(state["buckets"])
                self.resets.observe(reset_scope, data.get("rateLimitResetCredits"), state["at"])
                self.scope = account_scope if has_quota else None
                self.quota = state
                self.store.set("quota", state)
                self.quota_due = quota.fresh_deadline(state) if has_quota else now + DISCOVERY
                if self.resets.enabled():
                    self.quota_due = min(self.quota_due, state["at"] + DISCOVERY)
                self.quota_error = None if has_quota else "App Server 未返回订阅额度窗口。"
                self.failures = 0
                self.network_problem = False
                self.network_failures = 0
                if has_quota:
                    for task in self.store.rows():
                        if (task["state"] == "waiting_reserve" and task["enabled"]
                                and task["scope"] == self.scope and task["due"] > now
                                and not quota.reserve_blockers(state, task["model"],
                                                               json.loads(task["required_buckets"]),
                                                               self.quota_reserve)):
                            self.change(task["id"], due=now)
                return bool(reset_scope) if for_resets else has_quota
            except ActionError as error:
                if epoch == self.network_epoch:
                    self.refresh_failed(str(error))
            except (RPCError, Disconnected, OSError, TimeoutError, KeyError, ValueError):
                unreachable = self.network_problem or self.probe and not await self.probe()
                if epoch == self.network_epoch:
                    if unreachable:
                        self.defer_network()
                    else:
                        self.refresh_failed("暂时无法读取 Codex 订阅额度。")
            return False

    async def read_quota(self):
        request = asyncio.create_task(self.app.call("account/rateLimits/read", {"excludeResetCreditDetails": False}))
        changed = asyncio.create_task(self.connection_changed.wait())
        try:
            done, _ = await asyncio.wait((request, changed), return_when=asyncio.FIRST_COMPLETED)
            if changed in done:
                return None
            return request.result()
        finally:
            request.cancel()
            changed.cancel()
            await asyncio.gather(request, changed, return_exceptions=True)

    def refresh_failed(self, message):
        self.scope = None
        self.resets.invalidate()
        self.network_problem = False
        self.failures += 1
        self.quota_error = message
        self.quota_due = self.now() + min(900, 60 * 2 ** min(self.failures - 1, 4))

    async def configure_resets(self, enabled):
        if enabled:
            if not await self.refresh(recent=20, for_resets=True):
                raise ActionError(self.quota_error or "暂时无法确认 Codex 账号。")
            if not self.resets.verified:
                raise ActionError("App Server 未返回可确认的重置卡账号。")
            self.quota_due = min(self.quota_due, self.now() + DISCOVERY)
        self.resets.configure(enabled)
        self.wake()

    async def schedule_earliest_reset(self, lead):
        if not await self.refresh(for_resets=True):
            raise ActionError(self.quota_error or "暂时无法确认重置卡账号。")
        if not self.resets.enabled():
            raise ActionError("请先开启当前账号的临期自动使用。")
        if not self.resets.schedule_earliest(lead):
            raise ActionError("服务端暂未返回可用重置卡的到期明细。")

    async def after_reset(self, scope):
        self.scope = None
        self.quota_due = self.now()
        self.wake()
        if await self.refresh() and self.scope == scope:
            for task in self.store.rows():
                if task["enabled"] and task["scope"] == scope and task["state"] in WAITING:
                    blocked = quota.blockers(self.quota, task["model"], json.loads(task["required_buckets"]))
                    if not blocked:
                        self.change(task["id"], due=self.now(), first_check=0, unknown_window=None)

    async def discover(self):
        """List local Codex sessions whose newest turn stopped on quota or transport errors."""
        now = self.now()
        if self.network_online is False:
            self.discover_due = now + DISCOVER
            return
        try:
            await self.app.connect()
            response = await self.app.call("thread/list", {
                "limit": DISCOVER_LIMIT, "archived": False, "currentAccountOnly": True,
            }, timeout=30)
        except (Disconnected, RPCError, OSError, TimeoutError):
            self.discover_failures += 1
            self.discover_due = self.now() + min(300, DISCOVER * 2 ** min(self.discover_failures, 2))
            return
        now = self.now()
        self.discover_failures = 0
        enrolled = {task["id"] for task in self.store.rows()}
        listed = {}
        for thread in response.get("data") or []:
            thread_id = thread.get("id")
            if not isinstance(thread_id, str) or thread_id in listed or thread_id in enrolled:
                continue
            # Ignored sessions stay out of every later scan; the add dialog can still enroll them.
            if thread_id in self.dismissed:
                continue
            if self.supported(thread):
                listed[thread_id] = thread
        found = {}
        for thread_id, thread in listed.items():
            try:
                turns = await self.app.turns(thread, limit=1)
            except (RPCError, Disconnected, OSError, TimeoutError, KeyError, ValueError):
                # Transient read failure is not evidence that the interruption is gone.
                if thread_id in self.candidates:
                    found[thread_id] = self.candidates[thread_id]
                continue
            turn = turns[0] if turns else None
            if not turn:
                continue
            facts = history.shape(thread, turn, self.codex_home)
            state, _, _ = self.classify(facts)
            if state not in WAITING:
                continue
            previous = self.candidates.get(thread_id)
            found[thread_id] = {
                "id": thread_id, "title": self.title(thread), "cwd": thread["cwd"],
                "model": facts["context"].get("model") or thread.get("model"),
                "turn": turn["id"], "reason": "network" if state == "waiting_network" else "quota",
                "updatedAt": self.stamp(thread), "foundAt": previous["foundAt"] if previous else now,
            }
        fresh = [thread_id for thread_id in found if thread_id not in self.candidates]
        previous_scan = self.discover_at
        self.candidates = found
        self.discover_at = now
        self.discover_due = now + DISCOVER
        if fresh and previous_scan:
            self.notify(f"发现 {len(fresh)} 个中断的 Codex 会话，可在面板授权续跑。")

    @staticmethod
    def stamp(thread):
        value = thread.get("updatedAt")
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    def ignore_candidate(self, task_id):
        candidate = self.candidates.pop(task_id, None)
        if candidate is None:
            raise ActionError("找不到此待授权会话。")
        self.dismissed[task_id] = self.now()
        self.store.set("discover_dismissed", self.dismissed)

    async def candidate_threads(self):
        await self.app.connect()
        result = await self.app.call("thread/list", {"limit": 35, "archived": False,
                                                     "currentAccountOnly": True})
        threads = {}
        for thread in result["data"]:
            if self.supported(thread):
                tid = thread["id"]
                threads[tid] = {"id": tid, "title": self.title(thread), "cwd": thread["cwd"],
                                "model": thread.get("model")}
        return list(threads.values())

    def supported(self, thread):
        return (thread.get("modelProvider") == "openai" and not thread.get("ephemeral")
                and not thread.get("parentThreadId") and not thread.get("attachedToThreadId")
                and isinstance(thread.get("cwd"), str) and os.path.isabs(thread["cwd"])
                and history.disk_path(thread, self.codex_home) is not None)

    @staticmethod
    def title(thread):
        preview = (thread.get("preview") or "").strip().splitlines()
        return (thread.get("name") or (preview[0] if preview else "Codex 会话")).strip()[:140]

    async def ensure_current(self, task_id):
        response = await self.app.call("thread/list", {
            "limit": 1, "includedThreadIds": [task_id], "archived": False, "currentAccountOnly": True,
        })
        if not any(t["id"] == task_id for t in response.get("data", [])):
            raise ActionError("当前订阅下没有可操作的未归档会话。")

    async def inspect(self, task_id):
        await self.app.connect()
        thread = await self.app.thread(task_id)
        if not self.supported(thread):
            raise ActionError("会话未在本机持久化，或其执行环境不受支持。")
        turns = await self.app.turns(thread, limit=1)
        turn = turns[0] if turns else None
        facts = history.shape(thread, turn, self.codex_home)
        return thread, turn, facts

    async def enroll(self, task_id, priority):
        if not UUID.fullmatch(task_id):
            raise ActionError("请输入完整的 Codex 会话 ID。")
        if self.store.row(task_id):
            raise ActionError("此会话已有记录，可在任务卡片上操作。")
        if not await self.refresh(recent=40):
            raise ActionError(self.quota_error)
        scope = self.scope
        await self.ensure_current(task_id)
        thread, turn, facts = await self.inspect(task_id)
        if self.scope != scope:
            raise ActionError("订阅已变更，请重新添加会话。")
        if self.store.row(task_id):
            raise ActionError("此会话已有记录。")
        if not turn:
            raise ActionError("没有可追踪的回合。请先在 Codex 中开始任务。")
        status, message, due = self.classify(facts)
        context = facts["context"]
        model = context.get("model") or thread.get("model")
        effort = context.get("effort") or thread.get("reasoningEffort")
        self.change(task_id, message, create=True, title=self.title(thread), cwd=thread["cwd"],
                    model=model, effort=effort, tier=context.get("service_tier"), state=status,
                    scope=scope, anchor=turn["id"], root=turn.get("rootTurnId"),
                    due=due, enabled=int(status not in FINAL), priority=priority, first_check=int(status == "waiting"),
                    required_buckets=json.dumps(sorted(facts["buckets"] - {"codex"})))
        self.candidates.pop(task_id, None)
        if status == "waiting_network":
            self.check_connection()
        return self.store.row(task_id)

    def classify(self, facts):
        if facts["manual_abort"]:
            return "stopped", "原回合已停止。", None
        if facts["quota"] and facts["terminal"]:
            return "waiting", "检测到订阅额度中断，等待额度确认。", self.now()
        if facts["network"] and facts["terminal"]:
            return "waiting_network", "检测到网络中断，连接恢复后自动检查并续跑。", self.now()
        if facts["status"] == "completed":
            return "completed", "原回合已完成。", None
        if facts["status"] == "failed" and facts["terminal"]:
            return "attention", "原回合因其他原因失败，需要用户检查。", None
        period = RECONNECT_OBSERVE if self.now() < self.observe_fast_until else OBSERVE
        return "watching", "正在观察原回合。", self.now() + period

    async def controls(self, action, task_id=None, value=None):
        if action == "pause":
            self.paused = bool(value)
            self.store.set("paused", self.paused)
            self.wake()
            return
        if action == "quota-reserve":
            if type(value) is not int or not 0 <= value <= 100:
                raise ActionError("额度保留线须为 0 到 100 的整数。")
            if self.quota_reserve != value:
                self.store.set("quota_reserve", value)
                self.quota_reserve = value
                for task in self.store.rows():
                    if task["state"] == "waiting_reserve" and task["enabled"]:
                        self.change(task["id"], due=self.now())
                self.wake()
            return
        task = self.store.row(task_id)
        if not task:
            raise ActionError("找不到此会话。")
        if action == "priority":
            self.change(task_id, "已更新优先级。", priority=value)
        elif action == "recheck":
            if task["state"] != "waiting_writer" or not task["enabled"]:
                raise ActionError("此会话当前没有在等待写入权。")
            if self.paused:
                raise ActionError("续跑队列已暂停。")
            self.change(task_id, due=self.now())
        elif action == "enable":
            if task["state"] in FINAL:
                raise ActionError("终止记录无法重新开启。若有新的桌面回合，可重新授权跟踪。")
            self.change(task_id, "已开启自动续跑。" if value else "已关闭自动续跑。",
                        enabled=int(value), due=self.now() if value and task["state"] not in ACTIVE else task["due"])
        elif action == "stop":
            self.change(task_id, "用户已停止自动续跑。", state="stopped", stopped_by_user=1, enabled=0, due=None)
            active = self.active
            if active and active["id"] == task_id and active.get("turn"):
                await self.interrupt(task_id, active["turn"])
            elif task["state"] == "running" and task["turn"]:
                await self.interrupt(task_id, task["turn"])
        elif action == "track_new":
            if task["state"] not in FINAL:
                raise ActionError("已有回合在跟踪。")
            if self.active and self.active["id"] == task_id:
                raise ActionError("先等待上一回合退出。")
            if not await self.refresh(recent=45):
                raise ActionError(self.quota_error)
            await self.ensure_current(task_id)
            thread, turn, facts = await self.inspect(task_id)
            only_own = turn and task["turn"] and turn["id"] == task["turn"]
            if not turn or turn["id"] == task["anchor"] or only_own:
                raise ActionError("未发现新的桌面回合。")
            status, message, due = self.classify(facts)
            if status in FINAL:
                raise ActionError("新的回合已结束，且没有可续跑的中断。")
            if self.store.row(task_id)["state"] not in FINAL:
                raise ActionError("任务状态已变更。")
            self.change(task_id, message, state=status, due=due, enabled=1, stopped_by_user=0,
                        anchor=turn["id"], root=turn.get("rootTurnId"), turn=None, marker=None,
                        scope=self.scope, cwd=thread["cwd"], model=facts["context"].get("model") or thread.get("model"),
                        effort=facts["context"].get("effort") or thread.get("reasoningEffort"),
                        tier=facts["context"].get("service_tier"), attempts=0, first_check=int(status == "waiting"),
                        required_buckets=json.dumps(sorted(facts["buckets"] - {"codex"})), unknown_window=None)
            if status == "waiting_network":
                self.check_connection()

    async def interrupt(self, task_id, turn_id):
        try:
            await self.app.call("turn/interrupt", {"threadId": task_id, "turnId": turn_id}, timeout=10)
        except (RPCError, Disconnected, OSError, TimeoutError):
            self.change(task_id, "已停止调度，未能确认当前回合中断。请在 Codex 中查看。", ping=True)

    def event(self, method, body):
        if method == "account/updated":
            self.invalidate_connection()
            self.resets.observe(None, None, self.now())
            self.quota_due = self.now()
            self.wake()
            return
        if method == "account/rateLimits/updated":
            if self.resets.enabled() and self.now() - self.resets.read_at >= 60:
                self.quota_due = min(self.quota_due, self.now())
                self.wake()
            return
        active = self.active
        if not active or body.get("threadId") != active["id"]:
            return
        if method == "turn/completed":
            turn = body["turn"]
            if not active.get("turn") or active["turn"] == turn["id"]:
                self.finished[turn["id"]] = {"id": turn["id"], "status": turn["status"],
                                            "error": self.recoverable_error(turn.get("error"))}
                self.wake()
        elif method == "error" and body.get("willRetry") is False:
            error = self.recoverable_error(body.get("error"))
            if error:
                self.transient_errors[body["turnId"]] = error

    @staticmethod
    def recoverable_error(error):
        if history.quota_error(error):
            return {"codexErrorInfo": "usageLimitExceeded"}
        if history.network_error(error):
            return NETWORK_ERROR
        return None

    def handle_request(self, message):
        params = message.get("params") or {}
        if self.active and params.get("threadId") == self.active["id"]:
            self.approval_required.add(self.active["id"])
        task = asyncio.create_task(self.reject_request(message["id"]))
        self.pending_tasks.add(task)
        task.add_done_callback(self.pending_tasks.discard)

    async def reject_request(self, message_id):
        try:
            await self.app.reject(message_id)
        except Disconnected:
            pass

    def final(self, task, turn):
        task_id = task["id"]
        turn_id = turn["id"]
        status = turn["status"]
        reported = self.transient_errors.pop(turn_id, None)
        error = turn.get("error") or reported
        if self.store.row(task_id)["stopped_by_user"]:
            return
        if task_id in self.approval_required:
            self.change(task_id, "续跑需要用户输入或批准，已结束自动调度。", state="attention", enabled=0,
                        due=None, turn=turn_id, ping=True)
        elif status == "completed":
            self.change(task_id, "原会话的续跑回合已完成。", state="completed", enabled=0,
                        due=None, turn=turn_id, ping=True)
        elif status == "failed" and history.quota_error(error):
            self.change(task_id, "续跑再次遇到额度限制，已重新排队。", state="waiting",
                        anchor=turn_id, turn=turn_id, due=self.now() + 10,
                        first_check=1, unknown_window=None, ping=True)
            # The preceding cached reading may predate the rejection.
            self.scope = None
            self.quota_due = min(self.quota_due, self.now() + 10)
        elif status == "failed" and history.network_error(error):
            delay = min(60, 2 ** min(task["attempts"], 6))
            self.change(task_id, "续跑因网络中断，已重新排队。", state="waiting_network",
                        anchor=turn_id, turn=turn_id, due=self.now() + delay, first_check=0,
                        unknown_window=None, ping=True)
            if self.network_online is not False:
                self.check_connection()
        elif status == "interrupted":
            self.change(task_id, "续跑回合已中断，已停止自动调度。", state="stopped", enabled=0,
                        due=None, turn=turn_id, ping=True)
        else:
            self.change(task_id, "续跑回合失败，需要用户检查。", state="attention", enabled=0,
                        due=None, turn=turn_id, ping=True)

    async def observe(self, task):
        task_id = task["id"]
        thread, turn, facts = await self.inspect(task_id)
        current = self.store.row(task_id)
        if current["state"] != "watching" or not current["enabled"]:
            return
        if not turn or turn["id"] != current["anchor"]:
            self.superseded(current, turn, facts)
            return
        status, message, due = self.classify(facts)
        if status != "watching":
            self.record_observation(current, thread, turn, facts, status, message, due)
            return
        # Outside the writer process, incomplete history often looks like "interrupted".
        # The server's writer lock distinguishes a live turn from an abandoned journal.
        if facts["status"] == "interrupted" and not facts["terminal"]:
            await self.ensure_current(task_id)
            try:
                await self.app.call("thread/resume", {"threadId": task_id, "excludeTurns": True,
                                                      "sandbox": "read-only", "approvalPolicy": "on-request"})
            except RPCError as error:
                if not history.active_writer(error, task_id):
                    raise
            else:
                try:
                    newer_thread, newer_turn, newer = await self.inspect(task_id)
                    latest = self.store.row(task_id)
                    if latest["state"] != "watching" or not latest["enabled"]:
                        return
                    if not newer_turn or newer_turn["id"] != latest["anchor"]:
                        self.superseded(latest, newer_turn, newer)
                    else:
                        new_state, new_message, new_due = self.classify(newer)
                        if new_state == "watching":
                            new_state, new_message, new_due = "stopped", "没有可确认的续跑记录。", None
                        self.record_observation(latest, newer_thread, newer_turn, newer,
                                                new_state, new_message, new_due)
                finally:
                    await self.release(task_id)
                return
        self.change(task_id, due=due)

    def record_observation(self, task, thread, turn, facts, status, message, due):
        context = facts["context"]
        self.change(task["id"], message, ping=status in WAITING, state=status, due=due,
                    enabled=int(status not in FINAL), model=context.get("model") or thread.get("model"),
                    effort=context.get("effort") or thread.get("reasoningEffort"),
                    tier=context.get("service_tier"), root=turn.get("rootTurnId") or task["root"],
                    first_check=int(status == "waiting"),
                    required_buckets=json.dumps(sorted(facts["buckets"] - {"codex"})))
        if status == "waiting_network" and self.network_online is not False:
            self.check_connection()

    def superseded(self, task, turn, facts):
        if turn and facts["status"] == "completed" and not facts["quota"]:
            state, message = "completed", "原会话已有后续回合完成。"
        elif turn and turn["id"] != task["anchor"] and not facts["terminal"]:
            state, message = "stopped", "桌面客户端已开始新回合，旧回合的续跑授权已结束。"
        else:
            state, message = "stopped", "原回合已被替换或清除，已停止自动续跑。"
        self.change(task["id"], message, state=state, enabled=0, due=None)

    async def release(self, task_id):
        try:
            await self.app.call("thread/unsubscribe", {"threadId": task_id}, timeout=8)
        except (RPCError, Disconnected, OSError, TimeoutError):
            pass

    def may_start(self, task):
        if not task or self.paused or task["state"] not in WAITING or not task["enabled"] or not self.scope:
            return False
        if task["scope"] != self.scope:
            self.change(task["id"], "ChatGPT 订阅身份发生变化，已停止调度。", state="attention", enabled=0, due=None)
            return False
        return True

    def defer_without_quota(self, task):
        if task["state"] in WAITING and task["enabled"] and self.quota_error:
            state = "waiting_network" if self.network_problem else task["state"]
            note = self.quota_error if state != task["state"] else None
            self.change(task["id"], note, state=state, due=self.quota_due)

    def quota_allows(self, task, model, bound):
        task_id = task["id"]
        blocked = quota.blockers(self.quota, model, bound)
        if blocked:
            tracked = sorted(set(bound) | (set(blocked) - {"account", "codex"}))
            due = quota.next_check(blocked, self.now())
            note = "订阅额度尚未恢复。" if task["first_check"] or task["state"] != "waiting" else None
            self.change(task_id, note, state="waiting", first_check=0, model=model,
                        required_buckets=json.dumps(tracked), due=due, unknown_window=None)
            return False
        if task["attempts"] and task["first_check"]:
            previous = json.loads(task["unknown_window"]) if task["unknown_window"] else None
            if previous and quota.observed_reset(self.quota, previous):
                self.change(task_id, first_check=0, unknown_window=None)
            else:
                visible = previous or quota.next_visible_reset(self.quota, model, bound)
                due = self.now() + quota.UNKNOWN_REFRESH
                if visible and visible[0] > self.now():
                    due = visible[0] + quota.RESET_GRACE
                note = "服务端未标明耗尽的窗口，等待下一次可确认的额度重置。"
                self.change(task_id, note if task["detail"] != note else None, state="waiting",
                            due=due, unknown_window=json.dumps(visible))
                return False
        reserved = quota.reserve_blockers(self.quota, model, bound, self.quota_reserve)
        if reserved:
            note = f"适用窗口的剩余额度已降至 {self.quota_reserve}% 或更低。"
            self.change(task_id, note if task["detail"] != note else None, state="waiting_reserve",
                        model=model, required_buckets=json.dumps(sorted(bound)),
                        due=quota.next_check(reserved, self.now()))
            return False
        return True

    def wait_for_writer(self, task):
        note = WRITER_WAIT_DETAIL if task["detail"] != WRITER_WAIT_DETAIL else None
        self.change(task["id"], note, state="waiting_writer", due=self.now() + WRITER_RECHECK)

    async def dispatch(self, task):
        task_id = task["id"]
        writer_wait = task["state"] == "waiting_writer"
        # A writer check is local. Refresh backend quota before starting a turn, once the lock is available.
        if not (writer_wait and self.scope and self.quota and not self.quota_error):
            if not await self.refresh(recent=45):
                self.defer_without_quota(self.store.row(task_id))
                return
        current = self.store.row(task_id)
        if not self.may_start(current):
            return
        if not writer_wait and not self.quota_allows(current, current["model"], json.loads(current["required_buckets"])):
            return
        await self.ensure_current(task_id)
        thread, turn, facts = await self.inspect(task_id)
        current = self.store.row(task_id)
        if not self.may_start(current):
            return
        if not self.matches(current, turn, facts):
            return
        if not Path(current["cwd"]).is_dir() or current["cwd"] != thread["cwd"]:
            raise ActionError("原工作目录已移动或不可用。")
        model = facts["context"].get("model") or current["model"]
        if not model:
            raise ActionError("无法确认原模型。")
        bound = set(json.loads(current["required_buckets"])) | (facts["buckets"] - {"codex"})
        if not writer_wait and not self.quota_allows(current, model, bound):
            return
        tier = facts["context"].get("service_tier") or current["tier"]
        if tier not in {None, "default", "standard"}:
            raise ActionError("会话使用非常规服务档位，需要在 Codex 中继续。")
        if facts["context"].get("collaboration_mode") == "plan":
            raise ActionError("原回合以规划模式运行，需要在 Codex 中继续。")
        sandbox = history.sandbox_for(facts["context"])
        approval = history.approval_for(facts["context"])
        effort = facts["context"].get("effort") or current["effort"]
        params = {"threadId": task_id, "excludeTurns": True, "cwd": current["cwd"], "model": model,
                  "sandbox": sandbox, "approvalPolicy": approval, "serviceTier": "default",
                  "runtimeWorkspaceRoots": [current["cwd"]],
                  "config": {"sandbox_workspace_write.network_access": False}}
        try:
            loaded = await self.app.call("thread/resume", params)
        except RPCError as error:
            if not history.active_writer(error, task_id):
                raise
            current = self.store.row(task_id)
            if self.may_start(current):
                self.wait_for_writer(current)
            return
        keep = False
        try:
            if loaded["thread"]["id"] != task_id or loaded["cwd"] != current["cwd"] or loaded["model"] != model:
                raise ActionError("恢复后的会话 ID、目录或模型发生变化。")
            if loaded["modelProvider"] != "openai" or loaded.get("serviceTier") not in {None, "default", "standard"}:
                raise ActionError("恢复后的模型供应商或服务档位发生变化。")
            if loaded["thread"].get("environments") and any(
                item.get("environmentId") != "local" for item in loaded["thread"]["environments"]
            ):
                raise ActionError("原会话绑定了远程执行环境。")
            if loaded["thread"].get("status", {}).get("type") == "active":
                current = self.store.row(task_id)
                if self.may_start(current):
                    self.wait_for_writer(current)
                return
            if writer_wait and not await self.refresh(recent=45):
                self.defer_without_quota(self.store.row(task_id))
                return
            # Re-read while holding Codex's writer lock. Desktop cannot append a competing turn.
            _, locked_turn, locked_facts = await self.inspect(task_id)
            current = self.store.row(task_id)
            if not self.may_start(current) or not self.matches(current, locked_turn, locked_facts):
                return
            bound.update(locked_facts["buckets"] - {"codex"})
            if not self.quota_allows(current, model, bound):
                return
            if self.now() - self.quota["at"] > 60:
                self.change(task_id, due=self.now())
                return
            if loaded.get("approvalPolicy") != approval or loaded["sandbox"].get("networkAccess"):
                raise ActionError("App Server 未采用所需的沙箱与批准设置。")
            allowed_sandbox = "workspaceWrite" if sandbox == "workspace-write" else "readOnly"
            if loaded["sandbox"].get("type") != allowed_sandbox:
                raise ActionError("App Server 未采用所需的沙箱类型。")
            marker = uuid.uuid4().hex
            reason = "网络中断" if locked_facts["network"] and not locked_facts["quota"] else "Codex 订阅额度不足"
            prompt = CONTINUE.format(reason=reason)
            turn_params = {
                "threadId": task_id, "cwd": current["cwd"], "model": model, "serviceTier": "default",
                "input": [{"type": "text", "text": f"{prompt}\n\n【Codex Auto Resume {marker}】"}],
                "clientUserMessageId": marker, "approvalPolicy": approval,
                "sandboxPolicy": {"type": allowed_sandbox, "networkAccess": False},
                "runtimeWorkspaceRoots": [current["cwd"]],
            }
            if sandbox == "workspace-write":
                turn_params["sandboxPolicy"].update({"writableRoots": [current["cwd"]],
                                                     "excludeTmpdirEnvVar": True, "excludeSlashTmp": True})
            if effort:
                turn_params["effort"] = effort
            turn_params["rootTurnId"] = current["root"] or current["anchor"]
            turn_params["parentTurnId"] = current["anchor"]
            if isinstance(locked_facts["context"].get("disabled_plugin_ids"), list):
                turn_params["disabledPluginIds"] = locked_facts["context"]["disabled_plugin_ids"]
            self.change(task_id, "已确认额度可用，正在恢复原会话。", state="starting", model=model,
                        effort=effort, tier=tier or "default", marker=marker, turn=None,
                        attempts=current["attempts"] + 1, first_check=0, due=self.now() + RUNNING_RECHECK)
            self.active = {"id": task_id, "turn": None, "generation": self.app.generation,
                           "stop_check": self.now() + 10}
            self.approval_required.discard(task_id)
            try:
                response = await self.app.call("turn/start", turn_params, timeout=30)
            except RPCError as error:
                if not self.store.row(task_id)["stopped_by_user"]:
                    self.change(task_id, f"App Server 拒绝启动续跑（{error.code}），请在 Codex 中检查。",
                                state="attention", enabled=0, due=None, ping=True)
                self.active = None
                return
            except (Disconnected, TimeoutError):
                keep = True
                self.change(task_id, "启动结果待确认，将核对原会话记录。", due=self.now() + 30)
                return
            turn_id = response["turn"]["id"]
            self.active["turn"] = turn_id
            keep = True
            if self.store.row(task_id)["stopped_by_user"]:
                await self.interrupt(task_id, turn_id)
                return
            self.change(task_id, "已在原会话启动续跑。", state="running", turn=turn_id,
                        due=self.now() + RUNNING_RECHECK, ping=True)
        finally:
            if not keep:
                await self.release(task_id)

    def matches(self, task, turn, facts):
        if not turn or turn["id"] != task["anchor"]:
            self.superseded(task, turn, facts)
            return False
        if self.classify(facts)[0] in WAITING:
            return True
        state, message, _ = self.classify(facts)
        if state not in FINAL:
            state, message = "stopped", "原回合的中断原因已无法确认。"
        self.change(task["id"], message, state=state, enabled=0, due=None)
        return False

    async def reconcile(self, task):
        task_id = task["id"]
        if self.active and self.active["id"] == task_id:
            turn_id = self.active.get("turn")
            if turn_id in self.finished:
                self.final(task, self.finished.pop(turn_id))
                await self.clean_active(task_id)
                return
            still_connected = self.app.reader and not self.app.reader.done() and self.active["generation"] == self.app.generation
            if turn_id and still_connected:
                live = await self.app.thread(task_id)
                if live.get("status", {}).get("type") == "active":
                    self.change(task_id, due=self.now() + RUNNING_RECHECK)
                    return
        await self.app.connect()
        thread = await self.app.thread(task_id)
        turns = await self.app.turns(thread, limit=3, view="full")
        matched = next((t for t in turns if t["id"] == task["turn"]
                        or (task["marker"] and history.marker_present(t, task["marker"]))), None)
        if matched:
            if matched["id"] in self.finished:
                self.final(task, self.finished.pop(matched["id"]))
            else:
                facts = history.shape(thread, matched, self.codex_home)
                if facts["quota"] and facts["terminal"]:
                    matched.update(status="failed", error={"codexErrorInfo": "usageLimitExceeded"})
                elif facts["network"] and facts["terminal"]:
                    matched.update(status="failed", error=NETWORK_ERROR)
                elif facts["manual_abort"]:
                    matched.update(status="interrupted")
                if matched["status"] == "inProgress" or not facts["terminal"] and not facts["manual_abort"]:
                    self.change(task_id, "上一续跑回合的最终结果无法确认，请在 Codex 中检查。",
                                state="attention", enabled=0, due=None, ping=True)
                else:
                    self.final(task, matched)
        else:
            self.change(task_id, "无法确认上次启动是否已提交，已停止重试。", state="attention",
                        enabled=0, due=None, ping=True)
        await self.clean_active(task_id)

    async def clean_active(self, task_id):
        await self.release(task_id)
        self.active = None
        self.approval_required.discard(task_id)
        self.finished.clear()
        self.transient_errors.clear()

    async def reap_stopped(self, task):
        active = self.active
        turn_id = active["turn"]
        if turn_id in self.finished or not self.app.reader or self.app.reader.done():
            await self.clean_active(task["id"])
            return
        if self.now() < active["stop_check"]:
            return
        active["stop_check"] = self.now() + RUNNING_RECHECK
        thread = await self.app.thread(task["id"])
        if thread.get("status", {}).get("type") != "active":
            await self.clean_active(task["id"])
            return
        if not turn_id:
            turns = await self.app.turns(thread, limit=1, view="full")
            if turns and task["marker"] and history.marker_present(turns[0], task["marker"]):
                turn_id = active["turn"] = turns[0]["id"]
        if turn_id:
            await self.interrupt(task["id"], turn_id)

    async def process(self, task, method):
        try:
            await method(task)
        except (RPCError, Disconnected, TimeoutError, OSError, KeyError, ValueError) as error:
            latest = self.store.row(task["id"])
            if latest["state"] in FINAL:
                return
            if isinstance(error, ActionError) or isinstance(error, RPCError) and error.code == -32601:
                self.change(task["id"], str(error), state="attention", enabled=0, due=None, ping=True)
                if self.active and self.active["id"] == task["id"]:
                    await self.clean_active(task["id"])
            else:
                msg = str(error) if isinstance(error, RPCError) else "从 App Server 读取状态失败"
                display = f"{msg}，将在稍后重查。"
                self.change(task["id"], display if latest["detail"] != display else None,
                            due=self.now() + RPC_RECHECK)

    async def step(self):
        now = self.now()
        tasks = self.store.rows()
        if self.active:
            current = self.store.row(self.active["id"])
            if current["state"] in FINAL:
                try:
                    await self.reap_stopped(current)
                except (RPCError, Disconnected, OSError, TimeoutError):
                    pass
        in_flight = next((t for t in tasks if t["state"] in ACTIVE), None)
        if in_flight and (in_flight["due"] <= now or self.finished):
            await self.process(in_flight, self.reconcile)
        for task in tasks:
            if task["state"] == "watching" and task["enabled"] and task["due"] <= now:
                await self.process(task, self.observe)
        if now >= self.quota_due:
            await self.refresh(recent=15)
        if self.now() >= self.discover_due:
            await self.discover()
        tasks = self.store.rows()
        if not self.paused and not self.active and not any(t["state"] in ACTIVE for t in tasks):
            next_task = next((t for t in tasks if t["state"] in WAITING and t["enabled"] and t["due"] <= now), None)
            if next_task:
                await self.process(next_task, self.dispatch)

    def next_wake(self):
        tasks = self.store.rows()
        active = any(task["state"] in ACTIVE for task in tasks) or self.active is not None
        deadlines = [self.quota_due, self.discover_due]
        if self.active and self.store.row(self.active["id"])["state"] in FINAL:
            deadlines.append(self.active["stop_check"])
        deadlines.extend(task["due"] for task in tasks if task["due"] is not None and (
            task["state"] in ACTIVE or task["enabled"] and (
                task["state"] == "watching" or task["state"] in WAITING and not self.paused and not active
            )))
        return min(deadlines)

    async def run(self):
        while True:
            self.signal.clear()
            await self.step()
            delay = max(0.5, self.next_wake() - self.now())
            try:
                await asyncio.wait_for(self.signal.wait(), timeout=delay)
            except TimeoutError:
                pass

    def status(self):
        tasks = [{key: row[key] for key in (
            "id", "title", "cwd", "model", "effort", "tier", "state", "enabled", "priority",
            "due", "detail", "attempts", "updated",
        )} for row in self.store.rows()]
        network_state = {None: "unknown", True: "online", False: "offline"}[self.network_online]
        if self.network_problem and self.network_online is not False:
            network_state = "reconnecting"
        return {"paused": self.paused, "quotaReserve": self.quota_reserve,
                "quota": self.quota, "quotaError": self.quota_error,
                "quotaDue": self.quota_due, "tasks": tasks, "appServerVersion": self.app.version,
                "network": network_state, "resetCards": self.resets.status(),
                "candidates": sorted(self.candidates.values(),
                                     key=lambda item: item["updatedAt"], reverse=True),
                "discoverAt": self.discover_at}
