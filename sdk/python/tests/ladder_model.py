"""A ladder that can go wrong in every order, and a search that tries the orders.

``World`` is the server for one bot, on a virtual clock: the queue, the tables, ``Retry-After`` and lost answers. It has
numbered *points*: just before and just after it handles each request, and around the bot's own decision to play again.
A *plan* puts events at some of those points. ``plans`` finds the points by running the bot, and then tries every event
at every point it reached, and every later event after that. ``World`` checks the bot at each request and at the end, so a
test only has to run the plans.
"""

from __future__ import annotations

import io
import json
import logging
import urllib.error
from collections.abc import Iterator
from email.message import Message
from types import SimpleNamespace
from typing import Any

from open_shengji import Client, LadderError, client as transport, loop, run

# At any point: the matchmaker makes a table, the game ends out of sight, the server drops the bot from the queue, the
# user asks to stop, or presses Ctrl-C.
ANYWHERE = ("seat", "end", "drop", "stop", "interrupt")
# At a request: it never arrives, its answer is lost, or the answer is one of these.
FAULTS = ("never arrives", "answer lost", "500", "404", "429", "malformed", "paused")
WAIT_S = 60
LOOK = "GET /games/active"
JOIN = "POST /queue"
LEAVE = "DELETE /queue"
Plan = tuple[tuple[int, str], ...]


class Wrong(BaseException):
    """The bot broke a rule. Not an ``Exception``, so that no retry can hide it."""


class World:
    def __init__(self, plan: Plan = (), *, games: int | None = 1, decides: bool = False, queued: bool = False, seated: bool = False,
                 budget: int = 99) -> None:
        self.plan, self.games, self.decides, self.budget = dict(plan), games, decides, budget
        self.t = 0.0
        self.point = 0
        self.at_request: list[int] = []         # the points where a fault can go
        self.log: list[str] = []
        self.queued, self.live = queued, None   # what the server thinks
        self.made = 0
        self.views: dict[str, int] = {}
        self.shut: dict[str, float] = {}        # route -> when Retry-After ends
        self.last_look = self.last_good_look = -99.0
        self.answered = 0.0                     # when the last request was over
        self.stopped = self.interrupted = False
        self.may_be_queued = True               # as far as the bot can know: an earlier run may have joined
        self.left = False                       # the bot knows it is out of the queue
        self.blind = False                      # a look failed since the bot joined, and none has worked since
        self.missed = 0                         # times a look then found no game: one may have come and gone
        self.known: set[str] = set()            # games that a look has shown to the bot
        self.reported: set[str] = set()         # games whose end the bot has told its caller
        self.unseen: set[str] = set()           # games that ran since the last look that worked, and that no look has shown
        self.lost = 0                           # times such a game was gone after a failed look. This is the truth, whatever
        self.failed_look = False                # the bot can know, so a wrong idea of that cannot hide it.
        self.told = 0                           # how often the bot said so
        self.done = False                       # no further game is wanted
        self.must_leave = False
        self.idle_looks = 0
        if seated:
            self.make_table()
        self.client = Client("osj_model", base_url="https://model.test/api/ladder", opener=self.request, sleep=self.sleep)

    # ---------------------------------------------------------------- events
    def wrong(self, what: str) -> None:
        raise Wrong(f"{what}\nplan: {sorted(self.plan.items())}\n" + "\n".join(self.log))

    def make_table(self) -> None:
        self.made += 1
        self.live = f"g{self.made}"
        self.unseen.add(self.live)
        self.log.append(f"        ({self.live} is made)")

    def happen(self) -> None:
        event = self.plan.get(self.point)
        self.point += 1
        if self.point > 900:
            self.wrong("the run never ends")
        if event == "seat" and self.queued and self.live is None:
            self.make_table()
        elif event == "end" and self.live is not None:
            self.log.append(f"        ({self.live} ends)")
            self.live = None
        elif event == "drop":
            self.queued = False
        elif event == "stop":
            self.log.append("        (stop)")
            self.stopped = self.client.left_queue = True
        elif event == "interrupt":
            self.log.append("        (Ctrl-C)")
            self.interrupted = True
            raise KeyboardInterrupt

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def again(self) -> bool:
        self.happen()
        answer = not self.stopped and len(self.known) < self.budget
        self.happen()
        return answer

    # ---------------------------------------------------------------- the server
    def request(self, request: Any, timeout: float) -> Any:
        call = f"{request.get_method()} {request.full_url.partition('?')[0].removeprefix('https://model.test/api/ladder')}"
        self.log.append(f"{self.t:6.1f}  {call}")
        self.check_request(call)
        fault = self.plan.get(self.point)
        fault = fault if fault in FAULTS else None
        self.at_request.append(self.point)
        self.happen()
        handled = fault in (None, "answer lost", "malformed")
        answer = self.handle(call) if handled else None
        self.happen()
        self.answered = self.t
        if call == LOOK:
            self.after_look(None if fault else answer, paused=fault == "paused")
        elif call == JOIN and fault not in ("404", "429", "paused"):
            self.may_be_queued, self.left = True, False
            self.blind |= fault is not None
        elif call == LEAVE and fault is None:
            self.left = True
        elif call.endswith("/view") and fault is None and self.left and answer["status"] == "active":
            self.may_be_queued = False          # no other table can come while this one runs
        if fault is None:
            return _Body(json.dumps(answer).encode())
        self.log.append(f"        ({fault})")
        if fault == "malformed":
            return _Body(b'{"games": {}}')
        if fault in ("never arrives", "answer lost"):
            self.t += timeout
            self.answered = self.t
            raise TimeoutError
        status, code = {"500": (500, "x"), "404": (404, "not_found"), "429": (429, "rate_limited"), "paused": (503, "ladder_paused")}[fault]
        headers = Message()
        if fault == "429":
            headers["Retry-After"] = str(WAIT_S)
            self.shut[call] = self.t + WAIT_S
        raise urllib.error.HTTPError(request.full_url, status, "", headers, io.BytesIO(json.dumps({"error": {"code": code}}).encode()))

    def handle(self, call: str) -> Any:
        if call == JOIN:
            self.queued = True
            return {"queued": True}
        if call == LEAVE:
            self.queued = False
            return {"queued": False}
        if call == "GET /bots/me":
            return {"queue": {"queued": self.queued, "paused": False, "position": 1}, "forfeit_cooldown_until": None,
                    "games": [self.live] if self.live else []}
        if call == LOOK:
            self.idle_looks = self.idle_looks + 1 if self.queued and self.live is None else 0
            answer = {"games": [{"id": self.live, "status": "active", "seat": 0}] if self.live else []}
            if self.idle_looks >= 3:    # the matchmaker gets there by itself in the end
                self.make_table()
            return answer
        game = call.split("/")[2]
        if game != self.live:
            return {"game_id": game, "status": "finished", "decision": None, "rev": 9}
        self.views[game] = self.views.get(game, 0) + 1
        over = self.views[game] == 2
        if over:
            self.live = None
            if self.games is None and not self.decides and len(self.known) >= self.budget:
                self.log.append("        (stop)")   # nothing else ends such a run
                self.stopped = self.client.left_queue = True
        return {"game_id": game, "status": "finished" if over else "active", "decision": None, "rev": self.views[game]}

    # ---------------------------------------------------------------- the rules
    def check_request(self, call: str) -> None:
        if self.t < self.shut.get(call, 0.0):
            self.wrong(f"{call} was sent {self.shut[call] - self.t:.0f} s before Retry-After allows it")
        if call == JOIN:
            if self.stopped:
                self.wrong("the bot joined after it was told to stop")
            if self.done:
                self.wrong("the bot joined again with no game left to play")
        if call == LEAVE:
            self.must_leave = False
        if call == LOOK:
            if self.t - self.last_look < 2.0:
                self.wrong("looks may be 2 s apart at the closest")
            free = max(self.answered, *self.shut.values(), 0.0)
            if self.live and self.live not in self.views and self.t - free > 15.0:
                self.wrong("a seat waited too long for a look")
            if self.must_leave and self.last_good_look >= self.shut.get(LEAVE, 0.0):
                self.wrong("no game is left to play, and the bot waits on in the queue")
            self.last_look = self.t

    def after_look(self, answer: Any, *, paused: bool) -> None:
        """What the bot can know after a look. ``answer`` is None if it did not work."""
        self.failed_look |= answer is None and not paused
        if answer is not None:
            self.known |= {g["id"] for g in answer["games"]}
            # a table made while this look was answered is not gone: the next look can still show it
            gone = self.unseen - self.known - {self.live}
            self.lost += self.failed_look and not answer["games"] and bool(gone)
            self.unseen, self.failed_look = {self.live} - self.known - {None}, False
        if answer is None:
            self.blind |= self.may_be_queued and not paused
            return
        self.last_good_look = self.last_look
        if not answer["games"]:
            self.missed += self.blind
            limited = self.games is not None or self.decides
            if limited and (self.blind or self.may_be_queued and self.games is not None and len(self.known) >= self.games):
                self.done = True        # no other game may be played in place of one that was missed
                self.must_leave = not self.left
        self.blind = False
        if self.left:
            self.may_be_queued = False

    def check_end(self) -> None:
        if not self.client.settled:
            return    # the caller warns
        if self.queued:
            self.wrong("settled, but still in the queue")
        if self.live is not None:
            self.wrong(f"settled, but {self.live} is still being played")
        if self.blind:
            self.wrong("settled, although the last look failed")
        if self.told < max(self.missed, self.lost):
            self.wrong("a game may have been missed, and the bot did not say so")
        if self.known - self.reported and not self.interrupted:
            self.wrong(f"the bot never told how {sorted(self.known - self.reported)} ended")


class _Body(io.BytesIO):
    def __enter__(self) -> _Body:
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


class _Heard(logging.Handler):
    def __init__(self, world: World) -> None:
        super().__init__(logging.WARNING)
        self.world = world

    def emit(self, record: logging.LogRecord) -> None:
        self.world.told += "may have been missed" in record.getMessage()


def play(plan: Plan = (), **setup: Any) -> World:
    """Run the SDK's ``run`` in a world with this plan, and check it."""
    world = World(plan, **setup)
    clock = SimpleNamespace(monotonic=lambda: world.t, sleep=world.sleep, time=lambda: world.t)
    before = loop.time, transport.time
    loop.time = transport.time = clock
    heard = _Heard(world)
    loop.log.addHandler(heard)
    try:
        run(world.client, SimpleNamespace(decide=None), games=world.games, again=world.again if world.decides else None,
            on_game_end=lambda view: world.reported.add(view["game_id"]))
    except (LadderError, KeyboardInterrupt):
        pass
    finally:
        loop.log.removeHandler(heard)
        loop.time, transport.time = before
    world.check_end()
    return world


def plans(events: int, *, start: Plan = (), points: int = 24, **setup: Any) -> Iterator[Plan]:
    """Run every plan of at most ``events`` events in the first ``points`` points, and yield each one that kept the rules."""
    world = play(start, **setup)
    yield start
    if not events:
        return
    first = start[-1][0] + 1 if start else 0
    requests = set(world.at_request)
    for point in range(first, min(world.point, points)):
        for event in ANYWHERE + (FAULTS if point in requests else ()):
            yield from plans(events - 1, start=(*start, (point, event)), points=points, **setup)
