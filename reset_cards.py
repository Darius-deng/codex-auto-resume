"""Schedule account-bound use of specific, expiring Codex banked resets."""
import asyncio
from dataclasses import dataclass, replace
import uuid

from appserver import Disconnected, RPCError

LEAD = 60
PREFETCH = 12
DISCOVERY = 300
LAST_CHANCE = 12
CONSUME = "account/rateLimitResetCredit/consume"
SUCCESS = {"reset", "alreadyRedeemed"}
TERMINAL = SUCCESS | {"noCredit", "rejected", "unsupported", "unconfirmed"}


@dataclass(frozen=True)
class Card:
    id: str
    expiry: int | None
    lead: int = LEAD

    @property
    def trigger(self):
        return self.expiry - self.lead if self.expiry is not None else None


def inventory(data):
    """Accept only exact records for earned Codex resets supplied by App Server."""
    if not isinstance(data, dict):
        return None, None
    count = data.get("availableCount")
    count = count if type(count) is int and count >= 0 else None
    rows = data.get("credits")
    if not isinstance(rows, list):
        return count, None
    cards = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("resetType") != "codexRateLimits" or row.get("status") != "available":
            continue
        card_id, expiry = row.get("id"), row.get("expiresAt")
        if isinstance(card_id, str) and card_id:
            cards[card_id] = Card(card_id, expiry if type(expiry) is int and expiry > 0 else None)
    return count, list(cards.values())


class ResetCards:
    def __init__(self, worker):
        self.worker = worker
        self.store = worker.store
        self.db = self.store.db
        self.db.execute("""
            CREATE TABLE IF NOT EXISTS reset_card_attempts (
                scope TEXT NOT NULL, card TEXT NOT NULL, request TEXT NOT NULL,
                outcome TEXT NOT NULL, retry_at REAL NOT NULL, tries INTEGER NOT NULL, at REAL NOT NULL,
                PRIMARY KEY (scope, card)
            )
        """)
        self.authorized = self.store.setting("reset_cards_scope")
        self.override = self.store.setting("reset_cards_one_off", {})
        self.scope = None
        self.count = None
        self.cards = None
        self.read_at = 0
        self.verified = False
        self.verify_after = 0
        self.signal = asyncio.Event()

    def wake(self):
        self.signal.set()

    def observe(self, scope, data, now):
        self.scope = scope
        self.count, self.cards = inventory(data)
        if self.override.get("scope") == scope:
            for card in self.cards or ():
                if card.id == self.override.get("id") and card.expiry and card.expiry != self.override["expiry"]:
                    self.override["expiry"] = card.expiry
                    self.store.set("reset_cards_one_off", self.override)
        self.read_at = now
        self.verified = bool(scope)
        self.verify_after = 0
        self.wake()

    def enabled(self):
        return bool(self.authorized and self.authorized == self.scope)

    def invalidate(self):
        self.verified = False
        self.wake()

    def configure(self, enabled):
        self.authorized = self.scope if enabled else None
        self.store.set("reset_cards_scope", self.authorized)
        self.verify_after = 0
        self.wake()

    def schedule_earliest(self, lead):
        candidates = [c for c in self.cards or () if c.expiry and c.expiry > self.worker.now()]
        if not self.verified or not self.enabled() or not candidates:
            return False
        card = min(candidates, key=lambda c: (c.expiry, c.id))
        self.override = {"scope": self.scope, "id": card.id, "expiry": card.expiry, "lead": lead}
        self.store.set("reset_cards_one_off", self.override)
        self.wake()
        return True

    def scheduled_cards(self):
        rule = self.override if self.override.get("scope") == self.scope else {}
        if not rule:
            return self.cards or ()
        if self.cards is None and self.count:
            # A count-only response cannot identify new cards. For this explicit one-off,
            # the saved opaque ID still identifies the exact card checked by the provider.
            return (Card(rule["id"], rule["expiry"], rule["lead"]),)
        return tuple(replace(card, lead=rule["lead"]) if card.id == rule["id"] else card
                     for card in self.cards or ())

    def attempts(self):
        if not self.scope:
            return {}
        rows = self.db.execute(
            "SELECT * FROM reset_card_attempts WHERE scope = ? ORDER BY at DESC", (self.scope,),
        )
        return {row["card"]: dict(row) for row in rows}

    def update_attempt(self, scope, card, request, outcome, retry_at, tries):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO reset_card_attempts VALUES (?, ?, ?, ?, ?, ?, ?)",
                            (scope, card.id, request, outcome, retry_at, tries, self.worker.now()))

    def plan(self, now):
        if not self.enabled() or self.worker.network_online is False:
            return None
        current = self.attempts()
        pending = []
        for card in self.scheduled_cards():
            if card.expiry is None or card.expiry <= now:
                continue
            attempt = current.get(card.id)
            if attempt and attempt["outcome"] in TERMINAL:
                continue
            due = card.trigger
            if now < due and self.read_at < due - PREFETCH:
                due -= PREFETCH
            if attempt:
                due = max(due, attempt["retry_at"])
            due = max(due, self.verify_after)
            if due < card.expiry:
                pending.append((due, card.expiry, card.id, card, attempt))
        return min(pending, default=None)

    async def step(self):
        now = self.worker.now()
        plan = self.plan(now)
        if not plan or plan[0] > now:
            return
        scope = self.authorized
        _, _, _, card, _ = plan
        # Confirm the account and card independently of any quota window or task state.
        recent = 0 if now < card.trigger else 20
        if not await self.worker.refresh(recent=recent, for_resets=True):
            self.verify_after = self.worker.now() + 5
            return
        now = self.worker.now()
        current = self.plan(now)
        if not current or current[0] > now or scope != self.authorized or scope != self.scope \
                or not self.verified or self.worker.network_online is False:
            return
        _, _, _, card, attempt = current
        if not card.trigger <= now < card.expiry:
            return
        await self.consume(scope, card, attempt)

    async def consume(self, scope, card, attempt):
        now = self.worker.now()
        if not card.trigger <= now < card.expiry or self.authorized != scope or self.scope != scope or not self.verified:
            return
        request = attempt["request"] if attempt else str(uuid.uuid4())
        tries = 1 + (attempt["tries"] if attempt else 0)
        # Commit the idempotency key before sending anything. On restart the same key is reused.
        self.update_attempt(scope, card, request, "pending", self.worker.now() + 5, tries)
        try:
            result = await self.worker.app.call(CONSUME, {"creditId": card.id, "idempotencyKey": request},
                                                timeout=min(12, max(.5, card.expiry - self.worker.now())))
        except RPCError as error:
            if error.code == -32601:
                outcome = "unsupported"
            elif error.code in {-32001, -32603}:
                outcome = "pending"
            else:
                outcome = "rejected"
        except (Disconnected, TimeoutError, OSError):
            outcome = "pending"
        else:
            outcome = result.get("outcome")
            if not isinstance(outcome, str) or (outcome not in TERMINAL and outcome != "nothingToReset"):
                outcome = "pending"
        now = self.worker.now()
        retry_at = now + 5 * tries
        if outcome == "pending":
            if card.lead > LEAD:
                retry_at = min(now + min(120, 15 * 2 ** min(tries - 1, 3)), card.expiry - LAST_CHANCE)
                if retry_at <= now:
                    outcome = "unconfirmed"
            elif tries >= 3 or retry_at >= card.expiry:
                outcome = "unconfirmed"
        elif outcome == "nothingToReset":
            retry_at = card.expiry - LAST_CHANCE
            if card.lead > LEAD:
                retry_at = min(retry_at, now + 300)
            if retry_at <= now or (card.lead == LEAD and tries >= 3):
                retry_at = card.expiry
        self.update_attempt(scope, card, request, outcome, retry_at, tries)
        if outcome in SUCCESS:
            self.worker.notify("Codex 临期重置卡已使用。")
            await self.worker.after_reset(scope)
        elif outcome in TERMINAL or outcome == "nothingToReset":
            # Discard pre-attempt inventory for dispatch; the dashboard gets the actual status below.
            await self.worker.refresh()
        self.wake()

    async def run(self):
        while True:
            self.signal.clear()
            await self.step()
            now = self.worker.now()
            plan = self.plan(now)
            if plan:
                try:
                    await asyncio.wait_for(self.signal.wait(), timeout=max(.5, plan[0] - now))
                except TimeoutError:
                    pass
            else:
                await self.signal.wait()

    def status(self):
        now = self.worker.now()
        attempts = self.attempts()
        cards = sorted((c for c in self.scheduled_cards() if c.expiry is None or now < c.expiry),
                       key=lambda c: c.expiry if c.expiry is not None else float("inf"))
        info = [{
            "expiresAt": card.expiry,
            "leadSeconds": card.lead,
            "status": attempts.get(card.id, {}).get("outcome"),
        } for card in cards]
        plan = self.plan(now)
        last = next(iter(attempts.values()), None)
        return {
            "enabled": self.enabled(),
            "supported": bool(self.scope),
            "available": self.count,
            "hasDetails": self.cards is not None,
            "missingDetails": max(0, (self.count or 0) - len(self.cards or ())),
            "cards": info,
            "nextAt": max(plan[0], plan[3].trigger) if plan else None,
            "last": {"at": last["at"], "outcome": last["outcome"]} if last else None,
        }
