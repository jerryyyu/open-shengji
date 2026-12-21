"""A virtual-time ladder table that enforces the server's view and action limits.

It stands in for ``GET /view`` (with the long-poll) and ``POST /action`` on
one game, so a test can drive the SDK's real ``play_game`` loop through whole
rounds and count what the limits refused. Time is virtual: the long-poll
advances the clock to the table's next change, and the client's sleeps
advance it too.

The table is a timeline, not a rules engine: a slow live deal (one rev per
card, a declaration offered now and then), the final window, a burial and
25 tricks per round in which the three other seats answer after fixed
delays, and a pause between rounds. The bot's seat blocks the table until it
answers, as on the server.
"""

from __future__ import annotations

import math
import statistics
from collections import deque
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

VIEW_LIMIT = (10, 2.0)
ACTION_LIMIT = (5, 1.0)
DEADLINE_S = 30.0


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def module(self) -> SimpleNamespace:
        """A stand-in for the ``time`` module."""
        return SimpleNamespace(monotonic=self.now, sleep=self.sleep, time=self.now)


class Limiter:
    """The server's sliding window: refused requests are not counted."""

    def __init__(self, limit: int, window: float) -> None:
        self.limit, self.window = limit, window
        self.hits: deque[float] = deque()

    def allow(self, t: float) -> int | None:
        """None if allowed, else the Retry-After seconds."""
        while self.hits and self.hits[0] <= t - self.window:
            self.hits.popleft()
        if len(self.hits) >= self.limit:
            return max(1, math.ceil(self.hits[0] + self.window - t))
        self.hits.append(t)
        return None


@dataclass
class Stats:
    view_429: int = 0
    action_429: int = 0
    views: int = 0
    actions: int = 0
    latency_s: list[float] = field(default_factory=list)

    def percentile(self, p: float) -> float:
        xs = sorted(self.latency_s)
        return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]

    def summary(self) -> dict[str, Any]:
        return {"views": self.views, "actions": self.actions, "view_429": self.view_429,
                "action_429": self.action_429, "decisions": len(self.latency_s),
                "p50_ms": round(1000 * statistics.median(self.latency_s), 1),
                "p99_ms": round(1000 * self.percentile(99), 1), "max_ms": round(1000 * max(self.latency_s), 1)}


class FakeTable:
    """One game for the bot in seat 0. ``house_s[s]`` is how long seat s
    takes to play; ``deal_card_s`` is the deal speed."""

    def __init__(self, clock: Clock, *, rounds: int = 2, deal_card_s: float = 0.25,
                 house_s: tuple[float, float, float, float] = (0.0, 0.005, 0.05, 0.3),
                 declare_at: tuple[int, ...] = (12, 13, 40), round_pause_s: float = 2.0) -> None:
        self.clock = clock
        self.rounds = rounds
        self.deal_card_s = deal_card_s
        self.house_s = house_s
        self.declare_at = set(declare_at)
        self.round_pause_s = round_pause_s
        self.view_limit = Limiter(*VIEW_LIMIT)
        self.action_limit = Limiter(*ACTION_LIMIT)
        self.stats = Stats()
        self.rev = 0
        self.round_no = 1
        self.status = "active"
        self._start_round(clock.now())

    # ------------------------------------------------------------ timeline
    def _start_round(self, t: float) -> None:
        self.phase = "deal"
        self.dealt = 0
        self.turn: int | None = None
        self.plays = 0
        self.declared = False
        self.next_at = t + self.deal_card_s
        self.opened_at: float | None = None

    def _bump(self, t: float) -> None:
        self.rev += 1
        if self.turn == 0 and self.opened_at is None:
            self.opened_at = t

    def _step(self, t: float) -> None:
        """Apply the one autonomous change due at ``t``."""
        if self.phase == "deal":
            self.dealt += 1
            if self.dealt == 100:
                self.phase, self.turn = "final", 0
            self.next_at = t + self.deal_card_s if self.dealt < 100 else math.inf
        elif self.phase == "round_end":
            if self.round_no == self.rounds:
                self.status = "finished"
                self.next_at = math.inf
            else:
                self.round_no += 1
                self._start_round(t)
        else:  # a house seat plays
            self._advance_turn(t)
        self._bump(t)

    def _advance_turn(self, t: float) -> None:
        if self.phase in ("final", "bury"):
            self.phase, self.turn = "play", 0
        else:
            self.plays += 1
            if self.plays == 100:
                self.phase, self.turn = "round_end", None
                self.next_at = t + self.round_pause_s
                return
            self.turn = (self.turn + 1) % 4
        self.next_at = math.inf if self.turn == 0 else t + self.house_s[self.turn]

    def _run_until(self, t: float) -> None:
        while self.next_at <= t and self.status == "active":
            self._step(self.next_at)

    # ------------------------------------------------------------ routes
    def view_json(self) -> dict[str, Any]:
        t = self.clock.now()
        decision = None
        if self.status == "active":
            if self.phase == "deal" and self.dealt in self.declare_at and not self.declared:
                decision = {"type": "declare", "deadline_ms": None, "options": [["H2"]]}
            elif self.turn == 0 and self.phase == "final":
                decision = {"type": "declare", "deadline_ms": self._left_ms(t), "options": []}
            elif self.turn == 0 and self.phase == "play":
                decision = {"type": "play", "deadline_ms": self._left_ms(t),
                            "legal": {"kind": "lead", "actions": [["S2"]], "count": 1, "complete": True}}
        phase = {"deal": "declare", "final": "declare"}.get(self.phase, self.phase)
        return {"game_id": "g_fake", "rev": self.rev, "status": self.status, "phase": phase, "you": 0,
                "match": {"round_no": self.round_no, "levels": ["2", "2"], "games_won": [0, 0]},
                "round": {"deal": {"dealt": self.dealt, "final": self.phase == "final"}, "hand": ["S2"],
                          "last_result": None},
                "decision": decision}

    def _left_ms(self, t: float) -> int:
        assert self.opened_at is not None
        return int(1000 * max(0.0, DEADLINE_S - (t - self.opened_at)))

    def view(self, params: dict[str, str]) -> tuple[int, Any, dict[str, str]]:
        t = self.clock.now()
        self._run_until(t)
        retry = self.view_limit.allow(t)
        if retry is not None:
            self.stats.view_429 += 1
            return _refusal(retry)
        self.stats.views += 1
        if "after_rev" in params:
            after, end = int(params["after_rev"]), t + float(params["wait"])
            while self.rev <= after and self.status == "active" and self.next_at <= end:
                self.clock.t = self.next_at
                self._step(self.next_at)
            if self.rev <= after:
                self.clock.t = max(self.clock.t, end)
        return 200, self.view_json(), {}

    def act(self, body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        t = self.clock.now()
        self._run_until(t)
        retry = self.action_limit.allow(t)
        if retry is not None:
            self.stats.action_429 += 1
            return _refusal(retry)
        self.stats.actions += 1
        kind = body["action"]["type"]
        if self.phase == "deal" and kind == "declare":
            self.declared = True
            self._bump(t)
            return 200, {"ok": True, "rev": self.rev}, {}
        if self.turn != 0:
            return 409, {"error": {"code": "not_your_turn", "message": "no decision", "rev": self.rev}}, {}
        assert self.opened_at is not None
        self.stats.latency_s.append(t - self.opened_at)
        self.opened_at = None
        self._advance_turn(t)
        self._bump(t)
        return 200, {"ok": True, "rev": self.rev, "played": body["action"].get("cards", [])}, {}

    def handler(self, method: str, path: str, params: dict[str, str], body: Any) -> tuple[int, Any, dict[str, str]]:
        if path.endswith("/view"):
            return self.view(params)
        assert path.endswith("/action"), path
        return self.act(body)


def _refusal(retry_after: int) -> tuple[int, Any, dict[str, str]]:
    return 429, {"error": {"code": "rate_limited", "message": "too many requests", "rev": None}}, \
        {"Retry-After": str(retry_after)}


class Bot:
    """Answers at once: declares when offered during the deal, passes the
    final window and plays the first legal play."""

    def decide(self, view: dict[str, Any]) -> dict[str, Any]:
        decision = view["decision"]
        if decision["type"] == "declare":
            if decision["options"]:
                return {"type": "declare", "cards": decision["options"][0]}
            return {"type": "pass"}
        return {"type": "play", "cards": decision["legal"]["actions"][0]}
