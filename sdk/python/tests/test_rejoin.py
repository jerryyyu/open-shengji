"""``run`` stays queued while it waits for a table, and never undoes a leave,
a pause or a forfeit cooldown."""

from __future__ import annotations

import pytest

from open_shengji import loop, run
from test_client import FixedBot, _view, err
from test_deadline_and_pause import client_for, clock  # noqa: F401 - a fixture

GAME = {"id": "g_1", "seat": 0, "status": "active"}


class Ladder:
    """A queue the server can drop the bot from, and one finished game per
    time in ``seat_at``. ``stop_at`` ends the test's run."""

    def __init__(self, clock, *, dropped_at=(), seat_at=(), join=None, stop_at=2000.0):
        self.clock = clock
        self.queued = False
        self.dropped_at = list(dropped_at)
        self.seat_at = list(seat_at)
        self.join = join or (lambda t: None)
        self.stop_at = stop_at
        self.cooldown_until = None
        self.paused = False
        self.posts: list[float] = []
        self.deletes: list[float] = []

    def __call__(self, method, path, params, body):
        t = self.clock.now()
        if self.dropped_at and t >= self.dropped_at[0]:
            self.dropped_at.pop(0)
            self.queued = False
        if path == "/queue":
            if method == "DELETE":
                self.deletes.append(t)
                self.queued = False
                return 200, {"queued": False}, {}
            self.posts.append(t)
            refusal = self.join(t)
            if refusal is not None:
                return refusal
            self.queued = True
            return 200, {"queued": True}, {}
        if path == "/bots/me":
            return 200, {"queue": {"queued": self.queued, "paused": self.paused or self.cooldown_until is not None},
                         "games": [], "forfeit_cooldown_until": self.cooldown_until}, {}
        if path == "/games/active":
            if t >= self.stop_at:
                raise KeyboardInterrupt
            if self.seat_at and t >= self.seat_at[0]:
                self.seat_at.pop(0)
                return 200, {"games": [GAME]}, {}
            return 200, {"games": []}, {}
        return 200, _view(1, None, status="finished"), {}


def play(clock, ladder, **kwargs):  # noqa: F811
    client, _ = client_for(clock, ladder)
    waits: list[float] = []
    try:
        run(client, FixedBot({}), on_waiting=lambda: waits.append(clock.now()), **kwargs)
    except KeyboardInterrupt:
        pass
    return client, waits


def test_a_dropped_bot_rejoins_and_says_queued_only_while_it_is(clock, caplog):  # noqa: F811
    ladder = Ladder(clock, seat_at=[10], dropped_at=[10], stop_at=100)
    _, waits = play(clock, ladder)
    # dropped during the game: joined again straight after it, before saying so
    assert len(ladder.posts) == 2 and 10 <= ladder.posts[1] < 15
    assert len(waits) == 2 and waits[1] >= ladder.posts[1]
    assert "joined again" in caplog.text


def test_a_refused_rejoin_backs_off_and_does_not_claim_to_be_queued(clock):  # noqa: F811
    full = lambda t: err(429, "rate_limited", retry_after=60) if 50 < t < 900 else None  # noqa: E731
    ladder = Ladder(clock, dropped_at=[50], join=full, stop_at=1500)
    _, waits = play(clock, ladder)
    gaps = [b - a for a, b in zip(ladder.posts[1:], ladder.posts[2:])]
    assert all(gap >= 60 for gap in gaps) and gaps[-1] >= 240
    assert len(ladder.posts) <= 8
    assert len(waits) == 2 and waits[1] >= 900 and ladder.queued is False  # left as run() ended


def test_a_bot_dropped_again_and_again_rejoins_less_and_less(clock):  # noqa: F811
    ladder = Ladder(clock, dropped_at=range(5, 3000, 5), stop_at=2000)
    play(clock, ladder)
    assert len(ladder.posts) <= 11
    assert max(b - a for a, b in zip(ladder.posts, ladder.posts[1:])) <= loop.REJOIN_MAX_S + loop.ACTIVE_POLL_S


@pytest.mark.parametrize("state", [{"cooldown_until": 1735689600}, {"paused": True}])
def test_a_cooldown_or_pause_is_waited_out_without_joining(clock, caplog, state):  # noqa: F811
    ladder = Ladder(clock, dropped_at=[20], stop_at=600)

    def handler(method, path, params, body):
        on = 20 <= clock.now() < 400
        ladder.cooldown_until = state.get("cooldown_until") if on else None
        ladder.paused = on and state.get("paused", False)
        return ladder(method, path, params, body)

    client, _ = client_for(clock, handler)
    with pytest.raises(KeyboardInterrupt):
        run(client, FixedBot({}))
    assert [t for t in ladder.posts if 0 < t < 400] == []
    assert len(ladder.posts) == 2 and ladder.posts[1] >= 400
    assert caplog.text.count("paused") == 1


@pytest.mark.parametrize("while_playing", [True, False])
def test_an_explicit_leave_ends_the_run_and_is_never_undone(clock, while_playing):  # noqa: F811
    ladder = Ladder(clock, seat_at=[10] if while_playing else [], stop_at=500)
    client, _ = client_for(clock, ladder)

    def leave(*_):
        client.leave_queue()

    hook = {"on_game_end": leave} if while_playing else {"on_waiting": leave}
    run(client, FixedBot({}), **hook)
    assert len(ladder.posts) == 1 and ladder.deletes and clock.now() < 20
    assert client.rejoin_queue() is False and len(ladder.posts) == 1


def test_a_table_made_before_the_leave_is_confirmed_is_still_played(clock):  # noqa: F811
    looks: list[float] = []
    played: list[float] = []
    ladder = Ladder(clock, stop_at=500)

    def handler(method, path, params, body):
        if path == "/games/active":
            looks.append(clock.now())
            # the look after the leave was asked for finds nothing; then a table is made
            if len(looks) >= 3 and not played:
                return 200, {"games": [GAME]}, {}
        if path.endswith("/view"):
            played.append(clock.now())
        return ladder(method, path, params, body)

    def leave_in_flight():
        client.left_queue = True

    client, _ = client_for(clock, handler)
    run(client, FixedBot({}), on_waiting=leave_in_flight, on_game_end=lambda _view: client.leave_queue())
    assert len(played) == 1 and len(ladder.posts) == 1 and clock.now() < 20


def test_a_leave_the_server_never_answered_is_sent_again(clock):  # noqa: F811
    ladder = Ladder(clock, stop_at=500)
    client, _ = client_for(clock, ladder)

    def lost_leave():
        client.left_queue = True

    run(client, FixedBot({}), on_waiting=lost_leave)
    assert len(ladder.posts) == len(ladder.deletes) == 1 and client.settled and clock.now() < 20


def test_the_wait_between_rejoins_stays_capped_after_a_thousand_tries(clock):  # noqa: F811
    ladder = Ladder(clock, join=lambda t: err(429, "rate_limited", retry_after=400 if t > 1000 else 60))
    client, _ = client_for(clock, ladder)
    watch = loop._QueueWatch(client)
    watch.rejoins = 5000
    for start, wait in ((100.0, loop.REJOIN_MAX_S), (2000.0, 400.0)):
        clock.t = start
        assert watch.queued() is False
        assert watch.next_check == start + wait


def test_the_place_in_line_is_told_when_it_changes_and_again_after_a_game(clock):  # noqa: F811
    ladder = Ladder(clock, seat_at=[100], stop_at=200)

    def handler(method, path, params, body):
        status, answer, headers = ladder(method, path, params, body)
        if path == "/bots/me":
            answer["queue"]["position"] = 4 if clock.now() < 40 else 2
        return status, answer, headers

    client, _ = client_for(clock, handler)
    places: list[int] = []
    with pytest.raises(KeyboardInterrupt):
        run(client, FixedBot({}), on_position=places.append)
    assert places == [4, 2, 2]
