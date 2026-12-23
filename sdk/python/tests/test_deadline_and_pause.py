"""A decision's deadline bounds every wait before an action, and a paused game
is recovered in the same seat, however long the pause lasts."""

from __future__ import annotations

from typing import Any

import pytest
from fake_ladder import Clock
from open_shengji import Client, LadderError, OutOfTime, Retry, loop, play_game, run
from open_shengji import client as transport
from test_client import PLAY, FakeServer, FixedBot, _view, err

OK = (200, {"ok": True, "rev": 2, "played": ["S2"], "downgraded": False, "duplicate": False}, {})


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(transport, "time", clock.module())
    monkeypatch.setattr(loop, "time", clock.module())
    return clock


def client_for(clock: Clock, handler, attempts: int = 8) -> tuple[Client, FakeServer]:
    server = FakeServer(handler)
    client = Client("osj_test", base_url="https://example.test/api/ladder", opener=server, sleep=clock.sleep,
                    retry=Retry(attempts=attempts))
    return client, server


# ------------------------------------------------------------ the client


def test_a_wait_past_the_deadline_is_not_slept_and_the_request_is_not_sent(clock):
    starts = []

    def refuse(method, path, params, body):
        starts.append(clock.now())
        return err(429, "rate_limited", retry_after=20)

    client, _ = client_for(clock, refuse)
    with pytest.raises(OutOfTime) as info:
        client.act("g_1", 1, {"type": "pass"}, not_after=0.5)
    assert starts == [0.0] and clock.now() == 0.0
    assert info.value.last is not None and info.value.last.code == "rate_limited"


def test_a_wait_that_fits_is_slept_and_retried(clock, monkeypatch):
    monkeypatch.setattr(transport.random, "uniform", lambda low, high: 0.0)
    answers = [err(429, "rate_limited", retry_after=1), OK]
    client, server = client_for(clock, lambda *_: answers.pop(0))
    client.act("g_1", 1, {"type": "pass"}, not_after=4.0)
    assert len(server.calls) == 2 and clock.now() == pytest.approx(1.0)


def test_a_nearly_exhausted_local_window_holds_the_action_back(clock):
    client, server = client_for(clock, lambda *_: OK)
    for rev in range(5):
        client.act("g_1", rev, {"type": "pass"})
    clock.sleep(0.1)
    with pytest.raises(OutOfTime) as info:
        client.act("g_1", 5, {"type": "pass"}, not_after=0.5)
    assert info.value.last is None and len(server.calls) == 5
    client.act("g_1", 5, {"type": "pass"}, not_after=2.0)
    assert len(server.calls) == 6 and clock.now() == pytest.approx(transport.ACTION_WINDOW_S)


def test_the_first_attempt_is_sent_even_when_the_deadline_has_passed(clock):
    client, server = client_for(clock, lambda *_: OK)
    clock.sleep(5.0)
    client.act("g_1", 1, {"type": "pass"}, not_after=1.0)
    assert len(server.calls) == 1


def test_a_view_honours_retry_after_and_caps_only_backoff(clock, monkeypatch, caplog):
    monkeypatch.setattr(transport.random, "uniform", lambda low, high: 0.0)
    answers = [err(429, "rate_limited", retry_after=20), (200, {"rev": 2}, {})]
    client, server = client_for(clock, lambda *_: answers.pop(0))
    with caplog.at_level("WARNING", logger="open_shengji"):
        client.view("g_1", after_rev=1)
    assert len(server.calls) == 2 and clock.now() == pytest.approx(20.0)
    assert "waiting 20" in caplog.text

    monkeypatch.setattr(transport.random, "random", lambda: 1.0)  # the longest backoff
    answers[:] = [err(503, "ladder_paused")] * 5 + [(200, {"rev": 3}, {})]
    t0 = clock.now()
    client.view("g_1", after_rev=2)
    # the gap since the last view, then backoff 0.5, 1, 2, then capped at 2.5 twice
    assert clock.now() - t0 == pytest.approx(transport.VIEW_GAP_S + 0.5 + 1 + 2 + 2.5 + 2.5)


# ------------------------------------------------------------ the play loop


class Table:
    """One decision at rev 1. ``action`` and ``view`` say how each request
    is answered at a time; the accepted action moves the game to its end."""

    def __init__(self, clock: Clock, *, action, view=None, deadline_ms: int = 30000) -> None:
        self.clock = clock
        self.deadline_ms = deadline_ms
        self.action_rule = action
        self.view_rule = view or (lambda t: None)
        self.rev = 1
        self.log: list[tuple[str, float, Any]] = []

    def __call__(self, method, path, params, body):
        t = self.clock.now()
        if path == "/queue":
            self.log.append((f"{method} queue", t, None))
            return 200, {"queued": method == "POST"}, {}
        if path == "/games/active":
            return 200, {"games": [{"id": "g_1", "seat": 0, "status": "active"}] if self.rev == 1 else []}, {}
        if path.endswith("/view"):
            self.log.append(("view", t, params.get("after_rev")))
            refusal = self.view_rule(t)
            if refusal is not None:
                return refusal
            if self.rev == 1:
                if "after_rev" in params:  # the server autoplays at its deadline
                    self.clock.t = max(t, 30.0)
                    self.rev = 2
                    return 200, _view(2, None, status="finished"), {}
                return 200, _view(1, {**PLAY, "deadline_ms": self.deadline_ms}), {}
            return 200, _view(self.rev, None, status="finished"), {}
        self.log.append(("action", t, body["rev"]))
        refusal = self.action_rule(t)
        if refusal is not None:
            return refusal
        self.rev = 2
        return OK

    def times(self, kind: str) -> list[float]:
        return [t for k, t, _ in self.log if k == kind]


def test_a_persistently_refused_action_is_dropped_and_the_game_goes_on(clock):
    # The reviewer's case: every action 429 with Retry-After 20. Before,
    # the capped waits sent eight attempts at the deadline and the rate
    # limit ended play; now one attempt is sent and the next view follows.
    table = Table(clock, action=lambda t: err(429, "rate_limited", retry_after=20), deadline_ms=750)
    client, _ = client_for(clock, table)
    final = play_game(client, "g_1", FixedBot({"type": "play", "cards": ["S2"]}))
    assert final["status"] == "finished"
    assert table.times("action") == [0.0]
    assert [after for kind, _, after in table.log if kind == "view"] == [None, "1"]


def test_an_action_held_back_by_the_local_window_is_dropped_and_the_game_goes_on(clock):
    # The decision arrives with 0.5 s left, just after five actions for
    # another game: the local window would hold the fallback past the deadline.
    table = Table(clock, action=lambda t: None, deadline_ms=500)
    client, _ = client_for(clock, table)
    clock.t = 29.5
    client._actions.extend([29.4] * 5)
    final = play_game(client, "g_1", FixedBot({"type": "play", "cards": ["S2"]}))
    assert final["status"] == "finished"
    assert table.times("action") == []
    assert [after for kind, _, after in table.log if kind == "view"] == [None, "1"]


def test_a_long_pause_is_waited_out_in_the_same_seat(clock):
    # Actions are refused paused until their deadline passes; views stay
    # refused well past one view retry budget, then show the paused status,
    # then the table resumes at the same rev with the decision's clock reset.
    def paused_action(t):
        return err(503, "ladder_paused") if t < 90 else None

    def paused_view(t):
        if t == 0:  # the decision opens; the pause begins with its action
            return None
        if t < 60:
            return err(503, "ladder_paused")
        if t < 90:
            return 200, _view(1, None, status="paused"), {}
        return None

    table = Table(clock, action=paused_action, view=paused_view)
    client, _ = client_for(clock, table)
    bot = FixedBot({"type": "play", "cards": ["S2"]})
    ended: list[dict[str, Any]] = []
    run(client, bot, games=1, on_game_end=ended.append)

    assert [e["status"] for e in ended] == ["finished"]
    assert [k for k, _, _ in table.log if k.endswith("queue")] == ["DELETE queue"]   # it has its one game already
    actions = [(t, rev) for k, t, rev in table.log if k == "action"]
    assert all(rev == 1 for _, rev in actions)
    before = [t for t, _ in actions if t < 90]
    assert before and max(before) < 30 - loop.SUBMIT_SLACK_S
    assert len([t for t, _ in actions if t >= 90]) == 1  # decided again and accepted once
    assert bot.seen == 2
    refused_views = [t for k, t, _ in table.log if k == "view" and t < 60]
    assert len(refused_views) > client.retry.attempts


def test_a_pause_before_the_seat_is_discovered_keeps_the_seat(clock):
    # The matchmaker seats the bot as it joins, then the ladder pauses
    # before the first /games/active succeeds. Leaving the queue then would
    # leave the seat to be struck on resume.
    table = Table(clock, action=lambda t: None)
    discovery: list[float] = []

    def handler(method, path, params, body):
        if path == "/games/active":
            discovery.append(clock.now())
            if clock.now() < 90:
                return err(503, "ladder_paused")
        return table(method, path, params, body)

    client, _ = client_for(clock, handler)
    ended: list[dict[str, Any]] = []
    run(client, FixedBot({"type": "play", "cards": ["S2"]}), games=1, on_game_end=ended.append)

    assert [e["status"] for e in ended] == ["finished"]
    assert [k for k, _, _ in table.log if k.endswith("queue")] == ["DELETE queue"]   # it has its one game already
    assert [after for kind, _, after in table.log if kind == "view"] == [None, "1"]  # one decision view
    assert len(table.times("action")) == 1
    assert len([t for t in discovery if t < 90]) > client.retry.attempts


def test_a_rate_limit_that_outlasts_the_retries_drops_only_that_action(clock):
    # A declaration during the deal has no deadline, so only the retry
    # count bounds it; running out of retries does not end play either.
    refusals = []

    def handler(method, path, params, body):
        if path.endswith("/action"):
            refusals.append(clock.now())
            return err(429, "rate_limited", retry_after=1)
        return 200, {}, {}

    client, _ = client_for(clock, handler, attempts=3)
    view = _view(1, {"type": "declare", "deadline_ms": None, "options": [["H2"]]}, phase="declare")
    view["round"]["deal"]["final"] = False
    assert loop._submit(client, view, {"type": "declare", "cards": ["H2"]}) is True
    assert len(refusals) == 3


def test_unrelated_errors_still_end_play(clock):
    table = Table(clock, action=lambda t: err(403, "not_seated"))
    client, _ = client_for(clock, table)
    with pytest.raises(LadderError) as info:
        play_game(client, "g_1", FixedBot({"type": "play", "cards": ["S2"]}))
    assert info.value.code == "not_seated"
