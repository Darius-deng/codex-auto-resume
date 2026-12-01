import asyncio
from pathlib import Path
import tempfile
import unittest

from appserver import Disconnected
from reset_cards import CONSUME, DISCOVERY, LAST_CHANCE, LEAD, PREFETCH
from worker import Store, Worker


class ResetServer:
    def __init__(self):
        self.identity = "current-workspace"
        self.cards = []
        self.used = 100
        self.omit_quota = False
        self.ordinary_allowed = True
        self.redemptions = []
        self.results = []
        self.reads = 0
        self.version = "mock-reset-api"
        self.reader = None

    async def connect(self):
        pass

    async def call(self, method, params=None, timeout=None):
        if method == "account/read":
            return {"account": {"type": "chatgpt"}, "userId": "mock-user"}
        if method == "account/rateLimits/read":
            self.reads += 1
            limits = None if self.omit_quota else {"limitId": "codex", "primary": {
                "usedPercent": self.used, "windowDurationMins": 300, "resetsAt": 30000,
            }}
            return {"accountId": self.identity, "rateLimits": limits, "ordinaryUsageAllowed": self.ordinary_allowed,
                    "rateLimitResetCredits": {"availableCount": len(self.cards or ()), "credits": self.cards}}
        if method == "thread/list":
            return {"data": []}
        if method == CONSUME:
            self.redemptions.append(params)
            result = self.results.pop(0) if self.results else "reset"
            if isinstance(result, Exception):
                raise result
            if result in {"reset", "alreadyRedeemed"}:
                self.used = 0
                self.cards = [card for card in self.cards if card["id"] != params["creditId"]]
            return {"outcome": result}
        raise AssertionError(method)


class ResetCardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-auto-resume-cards-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.app = ResetServer()
        self.now = 10000
        self.notifications = []
        self.worker = self.new_worker()
        self.addCleanup(lambda: self.worker.store.db.close())

    def new_worker(self):
        return Worker(Store(self.path / "tasks.sqlite3"), self.app, self.path,
                      self.notifications.append, now=lambda: self.now)

    def add(self, name, expiry, status="available", kind="codexRateLimits"):
        self.app.cards.append({"id": name, "expiresAt": expiry, "status": status, "resetType": kind})

    async def at(self, when):
        self.now = when
        await self.worker.resets.step()

    async def test_fresh_inventory_prefetched_but_consumption_waits_for_last_minute(self):
        self.add("nearest", 10300)
        self.add("next", 10400)
        self.add("no-expiry", None)
        self.add("unknown-type", 10030, kind="unknown")
        self.add("already-used", 10030, status="redeemed")
        await self.worker.configure_resets(True)
        self.assertEqual(self.worker.resets.status()["nextAt"], 10300 - LEAD)
        reads = self.app.reads
        await self.at(10300 - LEAD - PREFETCH)
        self.assertGreater(self.app.reads, reads)
        self.assertFalse(self.app.redemptions)
        await self.at(10300 - LEAD - .1)
        self.assertFalse(self.app.redemptions)
        await self.at(10300 - LEAD)
        self.assertEqual([r["creditId"] for r in self.app.redemptions], ["nearest"])
        self.assertEqual(self.worker.resets.status()["last"]["outcome"], "reset")
        self.assertEqual(len(self.notifications), 1)
        await self.at(10300 - LEAD + 1)
        self.assertEqual(len(self.app.redemptions), 1)

    async def test_retry_after_restart_reuses_the_exact_key(self):
        self.add("credit", 10050)
        self.app.results = [Disconnected("lost response"), "alreadyRedeemed"]
        await self.worker.configure_resets(True)
        await self.at(10000)
        self.assertEqual(self.worker.resets.status()["last"]["outcome"], "pending")
        self.worker.store.db.close()
        self.worker = self.new_worker()
        await self.worker.refresh()
        await self.at(10005)
        self.assertEqual(len(self.app.redemptions), 2)
        self.assertEqual(self.app.redemptions[0], self.app.redemptions[1])
        self.assertEqual(self.worker.resets.status()["last"]["outcome"], "alreadyRedeemed")
        await self.at(10010)
        self.assertEqual(len(self.app.redemptions), 2)

    async def test_eligibility_response_is_retried_once_before_expiry(self):
        self.add("credit", 10050)
        self.app.results = ["nothingToReset", "nothingToReset"]
        await self.worker.configure_resets(True)
        await self.at(10000)
        await self.at(10005)
        self.assertEqual(len(self.app.redemptions), 1)
        self.assertEqual(self.worker.resets.status()["last"]["outcome"], "nothingToReset")
        await self.at(10050 - LAST_CHANCE)
        await self.at(10049)
        self.assertEqual(len(self.app.redemptions), 2)
        self.assertEqual(self.app.redemptions[0], self.app.redemptions[1])

    async def test_full_ordinary_allowance_and_paused_queue_do_not_block_submission(self):
        self.app.used = 0
        self.add("expiring-card", 10060)
        await self.worker.controls("pause", value=True)
        await self.worker.configure_resets(True)
        await self.at(10000)
        self.assertEqual([r["creditId"] for r in self.app.redemptions], ["expiring-card"])

    async def test_missing_quota_windows_do_not_block_an_expiring_card(self):
        self.app.omit_quota = True
        self.app.ordinary_allowed = False
        self.add("expiring-card", 10060)
        await self.worker.configure_resets(True)
        self.assertIsNone(self.worker.scope)
        await self.at(10000)
        self.assertEqual([r["creditId"] for r in self.app.redemptions], ["expiring-card"])

    async def test_newly_returned_card_is_discovered_on_the_periodic_refresh(self):
        for index in range(4):
            self.add(f"existing-{index}", 20000 + index * 60)
        await self.worker.configure_resets(True)
        self.assertEqual(self.worker.resets.status()["available"], 4)
        self.assertEqual(self.worker.quota_due, 10000 + DISCOVERY)
        self.add("fifth-new-card", 10360)
        self.now = 10000 + DISCOVERY
        await self.worker.step()
        self.assertEqual(self.worker.resets.status()["available"], 5)
        self.assertEqual(self.worker.resets.status()["nextAt"], self.now)
        await self.worker.resets.step()
        self.assertEqual([r["creditId"] for r in self.app.redemptions], ["fifth-new-card"])

    async def test_expired_or_offline_card_is_not_used(self):
        self.add("expires-during-outage", 10030)
        self.add("in-time", 10040)
        await self.worker.configure_resets(True)
        self.worker.network_event("offline")
        await self.at(10010)
        self.assertFalse(self.app.redemptions)
        self.worker.network_event("online")
        await self.at(10035)
        self.assertEqual([r["creditId"] for r in self.app.redemptions], ["in-time"])
        await self.at(10040)
        self.assertEqual(len(self.app.redemptions), 1)

    async def test_opt_out_and_other_workspaces_are_protected(self):
        self.add("credit", 10050)
        await self.worker.refresh()
        await self.at(10000)
        self.assertFalse(self.app.redemptions)
        await self.worker.configure_resets(True)
        self.app.identity = "different-workspace"
        self.worker.event("account/updated", {})
        await self.worker.refresh()
        await self.at(10001)
        self.assertFalse(self.app.redemptions)
        self.assertFalse(self.worker.resets.status()["enabled"])
        self.app.identity = "current-workspace"
        await self.worker.refresh()
        await self.worker.configure_resets(False)
        await self.at(10002)
        self.assertFalse(self.app.redemptions)

    async def test_missing_inventory_does_not_select_an_unspecified_card(self):
        self.app.cards = None
        await self.worker.configure_resets(True)
        await self.at(10000)
        self.assertFalse(self.worker.resets.status()["hasDetails"])
        self.assertFalse(self.app.redemptions)

    async def test_success_releases_a_quota_blocked_queue_item(self):
        self.add("credit", 10050)
        await self.worker.configure_resets(True)
        self.worker.store.update("fake-task", self.now, create=True, title="测试", cwd=str(self.path),
                                 model="gpt-6.2-sol", scope=self.worker.scope, enabled=1, priority=3,
                                 state="waiting", detail="等待额度", due=30000, first_check=1)
        await self.at(10000)
        task = self.worker.store.row("fake-task")
        self.assertEqual(task["due"], self.now)
        self.assertFalse(task["first_check"])

    async def test_background_scheduler_runs_without_an_enrolled_task(self):
        self.add("scheduled", 10061)
        completed = asyncio.Event()
        self.worker.notify = lambda _: completed.set()
        await self.worker.configure_resets(True)
        scheduler = asyncio.create_task(self.worker.resets.run())
        try:
            await asyncio.sleep(0)
            self.assertFalse(self.app.redemptions)
            self.now += 1
            self.worker.resets.wake()
            await asyncio.wait_for(completed.wait(), timeout=1)
            self.assertEqual([r["creditId"] for r in self.app.redemptions], ["scheduled"])
        finally:
            scheduler.cancel()
            await asyncio.gather(scheduler, return_exceptions=True)

    async def test_twenty_minute_override_stays_bound_to_one_card_after_restart(self):
        self.add("second", 13200)
        self.add("first", 13000)
        await self.worker.configure_resets(True)
        await self.worker.schedule_earliest_reset(20 * 60)
        status = self.worker.resets.status()
        self.assertEqual(status["nextAt"], 11800)
        self.assertEqual([c["leadSeconds"] for c in status["cards"]], [1200, 60])
        self.worker.store.db.close()
        self.worker = self.new_worker()
        await self.worker.refresh()
        await self.at(11800)
        self.assertEqual([r["creditId"] for r in self.app.redemptions], ["first"])
        self.assertEqual(self.worker.resets.status()["nextAt"], 13140)

    async def test_one_off_uses_bound_id_when_inventory_temporarily_loses_details(self):
        self.add("first", 13000)
        self.add("second", 13100)
        await self.worker.configure_resets(True)
        await self.worker.schedule_earliest_reset(1200)
        self.worker.resets.observe(self.worker.scope, {"availableCount": 2, "credits": None}, self.now)
        cards = self.worker.resets.scheduled_cards()
        self.assertEqual([(c.id, c.trigger) for c in cards], [("first", 11800)])
        self.worker.resets.observe(self.worker.scope, {"availableCount": 0, "credits": []}, self.now)
        self.assertIsNone(self.worker.resets.status()["nextAt"])

    async def test_twenty_minute_card_retries_with_same_key_over_time(self):
        self.add("first", 13000)
        self.app.results = ["nothingToReset", Disconnected("lost response"), "alreadyRedeemed"]
        await self.worker.configure_resets(True)
        await self.worker.schedule_earliest_reset(1200)
        await self.at(11800)
        self.assertEqual(self.worker.resets.status()["nextAt"], 12100)
        await self.at(12100)
        await self.at(12130)
        self.assertEqual(len(self.app.redemptions), 3)
        self.assertTrue(all(r == self.app.redemptions[0] for r in self.app.redemptions))
