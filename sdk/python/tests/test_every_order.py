"""``run`` against every order of events that ``ladder_model`` can make, up to a number of events.

``python sdk/python/tests/test_every_order.py 3`` tries three events in every setup; it takes a while.
"""

from __future__ import annotations

import logging
import random
import sys

import pytest

from ladder_model import ANYWHERE, FAULTS, JOIN, LEAVE, LOOK, play, plans

SETUPS = {
    "one game": {}, "two games": {"games": 2}, "decides after each game": {"games": 3, "decides": True},
    "decides against a second game": {"games": 3, "decides": True, "budget": 1},
    "no set number of games": {"games": None, "decides": True, "budget": 2},
    "no game wanted, queued earlier": {"games": 1, "decides": True, "budget": 0, "queued": True},
    "seated earlier": {"seated": True}, "seated and queued earlier": {"seated": True, "queued": True, "games": 2}}


@pytest.fixture(autouse=True)
def quiet():
    logging.getLogger("open_shengji").propagate = False
    yield
    logging.getLogger("open_shengji").propagate = True


@pytest.mark.parametrize("setup", SETUPS)
def test_no_single_event_breaks_a_rule(setup):
    assert sum(1 for _ in plans(1, points=60, **SETUPS[setup])) > 60


@pytest.mark.parametrize("setup", SETUPS)
def test_no_two_events_break_a_rule(setup):
    assert sum(1 for _ in plans(2, points=14, **SETUPS[setup])) > 1000


@pytest.mark.parametrize("setup", SETUPS)
def test_random_long_runs_of_events_break_no_rule(setup):
    rng = random.Random(setup)
    for _ in range(1500):
        points = sorted(rng.sample(range(40), rng.randint(3, 8)))
        play(tuple((p, rng.choice(ANYWHERE + FAULTS)) for p in points), **SETUPS[setup])


def test_an_undisturbed_run():
    world = play()
    calls = [line.split("  ")[-1] for line in world.log if "(" not in line]
    game = "GET /games/g1/view"
    assert calls == [LOOK, JOIN, "GET /bots/me", LOOK, LOOK, LOOK, LOOK, LEAVE, game, game, LOOK]
    assert world.client.settled and world.views == {"g1": 2} and world.missed == 0


@pytest.mark.parametrize("name,plan,setup", [
    ("a seat made as the bot leaves, then an odd last look", ((4, "seat"), (6, "malformed")), {"decides": True, "budget": 0, "queued": True}),
    ("a join told to wait", ((2, "429"),), {}),
    ("a stop right after the decision to go on", ((3, "stop"),), {"decides": True}),
    ("a game that comes and goes while a look fails", ((5, "seat"), (6, "500"), (7, "end")), {}),
])
def test_orders_that_once_went_wrong(name, plan, setup):
    world = play(plan, **setup)
    assert {p for p, _ in plan} <= set(range(world.point)), name


if __name__ == "__main__":
    logging.getLogger("open_shengji").propagate = False
    for name, config in SETUPS.items():
        print(name, sum(1 for _ in plans(int(sys.argv[1]), points=20, **config)), flush=True)
