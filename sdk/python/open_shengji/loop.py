"""Play ladder games: long-poll each view, ask the bot, submit its answer.

``play_game`` follows one game to its end. ``run`` joins the queue and plays
games as the matchmaker seats the bot. Both keep the seat out of trouble:

- the bot gets each decision once per ``rev``. If it has not answered by
  ``deadline_ms`` minus ``margin_s``, the SDK submits a fallback move
  (``bot.fallback``) instead of letting the seat time out and take a strike.
  A view that arrives with ``margin_s`` or less left gets the fallback at
  once, without asking the bot;
- a bot that raises or returns a malformed answer also gets the fallback move;
- ``409 stale_rev`` means the table moved on, so the view is fetched again;
- ``422 illegal_action`` is answered with the fallback move while attempts
  are left;
- an action that a rate limit or backoff would delay past the decision's
  deadline is dropped, and the loop fetches the next view (the server
  autoplays that decision);
- a pause (a view with status ``paused``, or ``503 ladder_paused`` from a
  view or an action, however long it lasts) is waited out in the same game:
  the loop backs off, fetches the current view afresh and asks the bot about
  any pending decision again, even at the same ``rev``, since a resumed
  table restarts that decision's clock. A pause while looking for the
  bot's next game is waited out the same way, without rejoining the queue;
- a bot the server no longer lists as queued (it can lose its slot when it
  changes networks) joins again, less often each time. ``run`` never rejoins
  after ``client.leave_queue()``, and waits out a pause or a forfeit cooldown.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import math
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, cast

from .bot import Bot, fallback
from .client import Client, LadderError, OutOfTime, QueueStatus, queue_status_of
from .types import Action, LastView, SeatView, UnseenEnd, View, as_object, needs_decision

log = logging.getLogger("open_shengji")

MARGIN_S = 3.0
# a declaration during the deal has no clock; the bot still gets one card's time
DEAL_THINK_S = 1.5
# between fresh views while a game is paused; the client's own retries of
# each view come on top
PAUSED_POLL_S = 5.0
# /games/active allows one request per 2 s; a table's deal starts at once
ACTIVE_POLL_S = 2.5
# while waiting for a table: how often to check that the bot is still queued,
# and the longest wait between attempts to rejoin
QUEUE_CHECK_S = 30.0
REJOIN_MAX_S = 300.0
# ``run`` tries again after a failed request, this many times in a row
TRIES = 6
RETRY_MAX_S = 10.0
# a Retry-After longer than this counts as a failure instead of being waited out
LONG_WAIT_S = 300.0
LEAVE_TIMEOUT_S = 3.0
# a rate-limited action stops waiting this long before its deadline
SUBMIT_SLACK_S = 0.25
OVER = ("finished", "failed")


class _NoAnswer(Exception):
    """Why the bot has no usable answer, so that the fallback move is played."""


def _answer(bot: Bot, view: View) -> Action:
    # A timed-out bot can still be editing its copy when the fallback runs.
    action = as_object(bot.decide(json.loads(json.dumps(view))))
    decision = view["decision"]
    kind = decision["type"]
    if kind == "declare" and action == {"type": "pass"}:
        return {"type": "pass"}
    if action.get("type") != kind or set(action) != {"type", "cards"}:
        raise _NoAnswer("the answer does not match the decision")
    most = 2 if kind == "declare" else 33
    sizes = [decision["bury_count"]] if decision["type"] == "bury" else range(1, most + 1)
    cards = action["cards"]
    if not isinstance(cards, list) or len(cast("list[object]", cards)) not in sizes:
        raise _NoAnswer("the answer has the wrong number of cards")
    if not all(isinstance(card, str) and 1 <= len(card) <= 3 for card in cast("list[object]", cards)):
        raise _NoAnswer("the answer holds something other than card codes")
    return {"type": kind, "cards": list(cast("list[str]", cards))}


class Thinker:
    """Runs ``bot.decide`` on a worker thread so a slow bot can be cut off.
    A cut-off call keeps running in the background; its answer is dropped."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="bot")
        self._busy: concurrent.futures.Future[Action] | None = None

    def decide(self, view: View, budget_s: float) -> Action:
        """The bot's action, or the fallback move if it has none in time."""
        try:
            return self._ask(view, budget_s)
        except _NoAnswer as why:
            log.warning("fallback move at rev %d: %s", view["rev"], why)
            return fallback(view)

    def _ask(self, view: View, budget_s: float) -> Action:
        if budget_s <= 0:
            raise _NoAnswer(f"only {view['decision']['deadline_ms']} ms left on the view")
        if self._busy is not None and not self._busy.done():
            raise _NoAnswer("the bot is still busy with an earlier view")
        self._busy = self._pool.submit(_answer, self.bot, view)
        try:
            return self._busy.result(timeout=budget_s)
        except _NoAnswer:
            raise
        except concurrent.futures.TimeoutError:
            raise _NoAnswer(f"no answer within {budget_s:.1f} s") from None
        except Exception as exc:  # noqa: BLE001 - any bot failure falls back rather than striking the seat
            log.exception("bot raised")
            raise _NoAnswer(f"the bot raised {type(exc).__name__}") from None

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def _skip(view: View, action: Action) -> bool:
    """A pass during the deal changes nothing, so it is not sent."""
    return action["type"] == "pass" and view["phase"] == "declare" and not view["round"]["deal"]["final"]


def _submit(client: Client, view: View, action: Action, not_after: float | None = None) -> bool:
    """Send one action; recover from the refusals a running bot can meet.
    False when the game is paused and the action may not have been taken."""
    game_id, rev = view["game_id"], view["rev"]
    for _ in range(3):
        try:
            result = client.act(game_id, rev, action, not_after=not_after)
        except LadderError as exc:
            cause = exc.last if isinstance(exc, OutOfTime) else exc
            if cause is not None and cause.code == "ladder_paused":
                return False
            if isinstance(exc, OutOfTime) or exc.status == 429:   # no retry is left; this decision is lost
                log.warning("action at rev %d dropped: %s", rev, exc.message)
                return True
            if _worth_a_fallback(exc, view, action):
                log.warning("action %s refused at rev %d: %s; using the fallback move", action, rev, exc.message)
                action = fallback(view)
                if _skip(view, action):
                    return True
                continue
            if exc.code not in ("stale_rev", "not_your_turn", "illegal_action", "game_over"):
                raise
            log.info("action not taken (%s): %s", exc.code, exc.message)
            return True
        if result.get("downgraded"):
            log.info("throw failed; played %s", result.get("played"))
        return True
    return True


def _worth_a_fallback(refusal: LadderError, view: View, action: Action) -> bool:
    if refusal.code == "illegal_action":
        left = refusal.body.get("attempts_left")
        return type(left) is int and left > 0
    return refusal.code == "bad_action" and refusal.status == 400 and action != fallback(view)


def _ignore(*_args: object) -> None:
    pass


def play_game(client: Client, game_id: str, bot: Bot, *, margin_s: float = MARGIN_S,
              on_view: Callable[[LastView], object] | None = None) -> LastView:
    """Play ``game_id`` until it ends; returns the last view."""
    thinker = Thinker(bot)
    try:
        return _Seat(client, thinker, on_view or _ignore, margin_s).play(game_id)
    finally:
        thinker.close()


def _unseen_end(game_id: str) -> UnseenEnd:
    return {"game_id": game_id, "status": "finished", "decision": None}


@dataclass
class _Seat:
    """The seat in one game, from the first view to the last."""

    client: Client
    thinker: Thinker
    on_view: Callable[[LastView], object]
    margin_s: float = MARGIN_S
    answered: set[tuple[int, str]] = field(default_factory=set[tuple[int, str]])

    def play(self, game_id: str) -> LastView:
        rev: int | None = None
        while True:
            try:
                view = self.client.view(game_id, after_rev=rev)
            except LadderError as exc:
                if exc.code == "game_over":
                    end = _unseen_end(game_id)
                    self.on_view(end)
                    return end
                if exc.code != "ladder_paused":
                    raise
                pause = f"view refused: {exc.message}"
            else:
                arrived = time.monotonic()
                self.on_view(view)
                if view["status"] in OVER:
                    return view
                rev = view["rev"]
                pause = self.act(view, arrived)
            if pause is not None:
                log.warning("game paused (%s); asking again in %.0f s", pause, PAUSED_POLL_S)
                # Ask afresh: a decision still pending when the game resumes may keep its rev, and is decided again.
                rev = None
                self.answered.clear()
                time.sleep(PAUSED_POLL_S)

    def act(self, view: SeatView, arrived: float) -> str | None:
        """Answer the view's decision once. Says why the game is paused, if it is."""
        if view["status"] == "paused":
            return "the game is paused"
        if not needs_decision(view) or (view["rev"], view["decision"]["type"]) in self.answered:
            return None
        self.answered.add((view["rev"], view["decision"]["type"]))
        deadline_ms = view["decision"].get("deadline_ms")
        if deadline_ms is None:
            budget_s, not_after = DEAL_THINK_S, None
        else:
            budget_s, not_after = deadline_ms / 1000 - self.margin_s, arrived + deadline_ms / 1000 - SUBMIT_SLACK_S
        action = self.thinker.decide(view, budget_s)
        if _skip(view, action) or _submit(self.client, view, action, not_after):
            return None
        return f"action at rev {view['rev']} refused while paused"


class _QueueWatch:
    """Whether the bot is still queued while ``run`` waits for a table.
    Asks ``/bots/me`` after each game, then every ``QUEUE_CHECK_S``."""

    def __init__(self, client: Client) -> None:
        self.client = client
        self.next_check = 0.0
        self.position: int | None = None
        self.rejoins = 0
        self.problem: str | None = None

    def queued(self) -> bool:
        """Whether the bot is waiting for a table, rejoining if it was dropped."""
        if time.monotonic() >= self.next_check:
            self.next_check = time.monotonic() + QUEUE_CHECK_S
            try:
                profile = self.client.me(attempts=1)
                status = queue_status_of(profile)
            except (LadderError, KeyError, TypeError, ValueError) as exc:
                log.info("queue status unavailable: %s", exc)
            else:
                self.position = status["position"]
                problem = self._problem(profile, status)
                if problem is not None and problem != self.problem:
                    log.warning("not waiting for a table: %s", problem)
                self.problem = problem
        return self.problem is None

    def _problem(self, profile: dict[str, Any], status: QueueStatus) -> str | None:
        until = status["forfeit_cooldown_until"]
        if until is not None:
            end = datetime.fromtimestamp(until, timezone.utc)
            return f"matchmaking is paused after repeated forfeits until {end:%Y-%m-%d %H:%M:%S} UTC"
        if status["paused"]:
            return "the ladder is paused"
        if status["queued"] or profile.get("games"):
            self.rejoins = 0
            return None
        return self._rejoin()

    def _rejoin(self) -> str | None:
        wait = min(REJOIN_MAX_S, QUEUE_CHECK_S * 2 ** min(self.rejoins, 8))
        self.rejoins += 1
        try:
            if not self.client.rejoin_queue():
                # the profile just read has neither a queue entry nor a game
                self.client.leave_confirmed = True
                return "the bot left the queue"
        except LadderError as exc:
            if exc.code not in ("rate_limited", "ladder_paused", "forfeit_cooldown"):
                raise   # refused for good, or it may have worked: ``_Run`` tells them apart
            if exc.status == 429:
                wait = max(wait, exc.retry_after or 0.0)
            return f"rejoining the queue was refused ({exc.message})"
        finally:
            self.next_check = time.monotonic() + wait
        log.warning("the bot was no longer queued; joined again")
        return None


@dataclass
class _Run:
    """The one loop behind ``run``. Each turn looks for a seat first, and then
    does exactly one thing:

    - a seat: play it;
    - no seat, and another game is wanted: join the queue, or wait in it;
    - no seat, none wanted, still perhaps queued: leave the queue;
    - no seat, none wanted, and the leave came before this look: the end.

    That last line is the only way out that counts as settled. A failed
    request leads back to the look. After ``TRIES`` failures of one step in a
    row no game is wanted any more, and after ``TRIES`` more the loop gives up
    and raises with ``client.settled`` still False, so the caller can say so.

    If a look fails while the bot may be seated, and the next one finds no
    seat, a game may have come and gone in between. One place in the queue
    can bring several games, so a bot that wants a limited number then leaves
    the queue, instead of playing another game in place of the missed one."""

    client: Client
    thinker: Thinker
    games: float   # how many to play, or infinity
    again: Callable[[], bool] | None
    poll_s: float
    on_game_end: Callable[[LastView], object]
    on_view: Callable[[LastView], object]
    on_waiting: Callable[[], object]
    on_position: Callable[[int], object]

    seen: set[str] = field(default_factory=set[str])     # games this run was seated in
    ended: set[str] = field(default_factory=set[str])
    joined: bool = False            # it asked to join and has not asked to leave since
    # From the start, since an earlier run may have joined, until a look after a confirmed leave has cleared it up
    may_be_seated: bool = True
    blind: bool = False             # a look failed since then
    waiting: bool = False
    told: int | None = None
    next_look: float = 0.0
    step: str = ""                  # the request under way, for ``failed``
    failures: Counter[str] = field(default_factory=Counter[str])
    problem: LadderError | None = None   # why no further game is wanted, if something went wrong

    def __post_init__(self) -> None:
        self.queue = _QueueWatch(self.client)

    def wants_another(self) -> bool:
        return (self.problem is None and not self.client.left_queue and len(self.seen) < self.games
                and (self.again is None or self.again()))

    def loop(self) -> None:
        self.client.settled = False
        while not self.client.settled:
            try:
                self.turn()
            except Exception as exc:  # noqa: BLE001 - whatever failed, a seat's clock may be running
                self.failed(exc if isinstance(exc, LadderError) else LadderError(0, "http_error", f"no proper answer: {type(exc).__name__}"))
        if self.problem is not None:
            raise self.problem

    def failed(self, error: LadderError) -> None:
        """Note what the failed step leaves open, and when to look again. Raises to give up."""
        if error.status == 401:
            raise error from None
        paused = error.code == "ladder_paused"
        refused = paused or 400 <= error.status < 500
        if self.step == "look" and self.may_be_seated and not paused:
            self.blind = True
        if self.step == "join" and not refused:
            self.joined = self.may_be_seated = self.blind = True   # it may have worked
        if paused and self.step != "join" and self.problem is None:
            log.warning("ladder paused; looking for games again in %.0f s", PAUSED_POLL_S)
            self.next_look = time.monotonic() + PAUSED_POLL_S   # the clocks are stopped too
            return
        log.warning("%s; looking for a seat again", error.message)
        self.failures[self.step] += 1
        tries = self.failures[self.step]
        if tries >= TRIES or self.step == "join" and refused and not paused and error.status != 429:
            if self.problem is not None:
                raise self.problem from None
            self.problem = error
            self.failures.clear()
        self.next_look = max(self.next_look, time.monotonic() + min(RETRY_MAX_S, self.poll_s * 2 ** tries))

    def look(self) -> list[dict[str, Any]]:
        """The bot's unfinished games, asked for no more often than allowed."""
        time.sleep(max(0.0, self.next_look - time.monotonic(), min(LONG_WAIT_S, self.client.shut_for("GET", "/games/active"))))
        self.next_look = time.monotonic() + self.poll_s
        self.step = "look"
        listed = self.client.active_games(attempts=1)
        self.done()
        return [g for g in listed if g["status"] not in OVER]

    def done(self) -> None:
        self.failures[self.step] = 0
        self.step = ""

    def turn(self) -> None:
        left = self.client.leave_confirmed   # read first: a table made before the leave is then in the answer
        live = self.look()
        for game_id in sorted(self.seen - self.ended - {g["id"] for g in live}):
            self.finish(_unseen_end(game_id))   # it ended out of sight
        fresh = [g for g in live if g["id"] not in self.ended]
        if live and not fresh:
            raise LadderError(0, "http_error", "a finished game is still listed")
        if self.blind and not live:
            missed = LadderError(0, "http_error", "a game may have been missed while the ladder could not be asked")
            log.warning(missed.message)
            if self.problem is None and (self.games < math.inf or self.again is not None):
                self.problem = missed
        self.blind = False
        if left:
            self.may_be_seated = False
        if fresh:
            self.play(fresh[0])
        elif self.wants_another():
            self.wait_for_table()
        elif left:
            self.client.settled = True
        elif not 0 < self.client.shut_for("DELETE", "/queue") <= LONG_WAIT_S:
            self.leave()

    def play(self, game: dict[str, Any]) -> None:
        self.waiting = False
        self.seen.add(game["id"])
        if not self.client.leave_confirmed and (self.again is not None or len(self.seen) >= self.games):
            try:
                self.leave()
            except (LadderError, ValueError):
                log.warning("could not leave the queue; trying again after this game")
        log.info("playing game %s in seat %s", game["id"], game.get("seat"))
        self.step = "play"
        left = self.client.leave_confirmed

        def on_view(view: LastView) -> None:
            if left and view["status"] not in OVER:
                self.may_be_seated = False   # out of the queue while this game runs, so no other table was made
            self.on_view(view)

        view = _Seat(self.client, self.thinker, on_view).play(game["id"])
        self.done()
        self.finish(view)

    def finish(self, view: LastView) -> None:
        self.ended.add(view["game_id"])
        self.queue.next_check = 0.0   # the queue may have changed during the game
        self.told = None
        self.on_game_end(view)

    def leave(self) -> None:
        self.step = "leave"
        self.joined = False
        self.client._leave(attempts=1, timeout_s=LEAVE_TIMEOUT_S)
        self.done()

    def wait_for_table(self) -> None:
        if not self.joined:
            if 0 < self.client.shut_for("POST", "/queue") <= LONG_WAIT_S:
                return   # not yet, but keep looking for a seat
            self.step = "join"
            if not self.client.rejoin_queue():
                return   # ``leave_queue`` was called, or ``left_queue`` set, just now
            self.joined = self.may_be_seated = True
            self.done()
        self.step = "join"   # this can join again
        queued = self.queue.queued()
        self.done()
        if queued and not self.waiting:
            self.on_waiting()
        self.waiting = queued
        place = self.queue.position
        if queued and place is not None and place != self.told:
            self.on_position(place)
        self.told = place

    def interrupted(self) -> None:
        """After Ctrl-C: one try at leaving, and one look for a seat."""
        try:
            self.leave()
            if self.client.shut_for("GET", "/games/active") < self.poll_s:   # nobody waits a minute after Ctrl-C
                self.client.settled = not self.look() and not self.blind
        except Exception:  # noqa: BLE001 - the caller reports a run that is not settled
            log.debug("could not leave after an interrupt", exc_info=True)


def run(client: Client, bot: Bot, *,  # noqa: PLR0913 - the public signature
        games: int | None = None, again: Callable[[], bool] | None = None, poll_s: float = ACTIVE_POLL_S,
        on_game_end: Callable[[LastView], object] | None = None,
        on_view: Callable[[LastView], object] | None = None,
        on_waiting: Callable[[], object] | None = None,
        on_position: Callable[[int], object] | None = None) -> None:
    """Play ``games`` games (forever when None), one at a time.

    A game already under way for this bot comes first. The bot leaves the
    queue as its last wanted game starts, so it is not seated again (a seat
    left empty would be autoplayed and struck). ``again`` is for a bot that
    decides as it goes: the bot then leaves the queue at the start of every
    game, and joins it again only while ``again()`` is true.

    ``run`` returns once the bot is out of the queue and a look after that
    found no game. If it cannot get that far it raises, and
    ``client.settled`` stays False: a seat may then be waiting for the bot.

    ``on_waiting`` is called each time the bot starts waiting for a table, and
    ``on_position`` with its place in line, from 1, whenever that changes.
    A bot the server dropped from the queue joins again. Calling
    ``client.leave_queue()`` instead ends ``run`` once no game is under way.
    So does setting ``client.left_queue`` to True, which a signal handler can
    do: it is read right before a request to join is sent.
    """
    # One worker for the whole run: a timed-out call may still be running when the next game starts.
    thinker = Thinker(bot)
    machine = _Run(client, thinker, games=math.inf if games is None else games, again=again, poll_s=poll_s,
                   on_game_end=on_game_end or _ignore, on_view=on_view or _ignore,
                   on_waiting=on_waiting or _ignore, on_position=on_position or _ignore)
    client.left_queue = False
    try:
        machine.loop()
    except KeyboardInterrupt:
        machine.interrupted()
        raise
    finally:
        thinker.close()
