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
- a view with status ``paused`` (the server is resuming the game) is polled
  again after a pause.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from .bot import Bot, fallback
from .client import Client, LadderError
from .types import Action, View

log = logging.getLogger("open_shengji")

MARGIN_S = 3.0
# a declaration during the deal has no clock; the bot still gets one card's time
DEAL_THINK_S = 1.5
PAUSED_POLL_S = 5.0
# /games/active allows one request per 2 s; a table's deal starts at once
ACTIVE_POLL_S = 2.5
# a rate-limited action stops waiting this long before its deadline
SUBMIT_SLACK_S = 0.25
OVER = ("finished", "failed")


def _budget(view: View, margin_s: float) -> float:
    """Seconds the bot may think; zero or less means no time is left for it."""
    deadline_ms = view["decision"].get("deadline_ms")
    if deadline_ms is None:
        return DEAL_THINK_S
    return deadline_ms / 1000 - margin_s


class _BadAnswer(ValueError):
    """The bot returned a value that cannot be sent as this decision."""


def _answer(bot: Bot, view: View) -> Action:
    # A timed-out bot can still be editing its copy when the fallback runs.
    action = bot.decide(json.loads(json.dumps(view)))
    decision = view["decision"]
    if not isinstance(action, dict):
        raise _BadAnswer("expected an action object")
    kind = action.get("type")
    if kind == "pass" and decision["type"] == "declare" and len(action) == 1:
        return {"type": "pass"}
    if kind != decision["type"] or set(action) != {"type", "cards"}:
        raise _BadAnswer("action does not match the decision")
    cards = action["cards"]
    if not isinstance(cards, list) or not 1 <= len(cards) <= 33:
        raise _BadAnswer("expected a nonempty list of at most 33 cards")
    if not all(isinstance(card, str) and 1 <= len(card) <= 3 for card in cards):
        raise _BadAnswer("expected card codes")
    if kind == "bury" and len(cards) != decision["bury_count"]:
        raise _BadAnswer("wrong number of cards to bury")
    if kind == "declare" and len(cards) > 2:
        raise _BadAnswer("expected a single or a pair")
    return {"type": kind, "cards": list(cards)}


class Thinker:
    """Runs ``bot.decide`` on a worker thread so a slow bot can be cut off.
    A cut-off call keeps running in the background; its answer is dropped."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="bot")
        self._busy: concurrent.futures.Future[Action] | None = None

    def decide(self, view: View, budget_s: float) -> tuple[Action, str | None]:
        """The bot's action and None, or the fallback and why it was used."""
        if self._busy is not None and not self._busy.done():
            return fallback(view), "the bot is still busy with an earlier view"
        self._busy = self._pool.submit(_answer, self.bot, view)
        try:
            return self._busy.result(timeout=budget_s), None
        except _BadAnswer as exc:
            return fallback(view), str(exc)
        except concurrent.futures.TimeoutError:
            return fallback(view), f"no answer within {budget_s:.1f} s"
        except Exception as exc:  # noqa: BLE001 - any bot failure falls back rather than striking the seat
            log.exception("bot raised")
            return fallback(view), f"the bot raised {type(exc).__name__}"

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)


def _skip(view: View, action: Action) -> bool:
    """A pass during the deal changes nothing, so it is not sent."""
    return action["type"] == "pass" and view["phase"] == "declare" and not view["round"]["deal"]["final"]


def _submit(client: Client, view: View, action: Action, not_after: float | None = None) -> None:
    """Send one action; recover from the refusals a running bot can meet."""
    game_id, rev = view["game_id"], view["rev"]
    for _ in range(3):
        try:
            result = client.act(game_id, rev, action, not_after=not_after)
        except LadderError as exc:
            if exc.code == "bad_action" and exc.status == 400 and action != fallback(view):
                log.warning("malformed action at rev %d; using fallback", rev)
                action = fallback(view)
                if _skip(view, action):
                    return
                continue
            if exc.code == "illegal_action" and exc.body.get("attempts_left", 0) > 0:
                log.warning("illegal action %s: %s; sending the fallback move", action, exc.message)
                action = fallback(view)
                continue
            if exc.code in ("stale_rev", "not_your_turn", "illegal_action", "game_over"):
                log.info("action not taken (%s): %s", exc.code, exc.message)
                return
            raise
        if result.get("downgraded"):
            log.info("throw failed; played %s", result.get("played"))
        return


def play_game(client: Client, game_id: str, bot: Bot, *, margin_s: float = MARGIN_S,
              on_view: Callable[[View], None] | None = None) -> View:
    """Play ``game_id`` until it ends; returns the last view."""
    thinker = Thinker(bot)
    try:
        return _play_game(client, game_id, thinker, margin_s, on_view)
    finally:
        thinker.close()


def _play_game(client: Client, game_id: str, thinker: Thinker, margin_s: float,
               on_view: Callable[[View], None] | None) -> View:
    answered: set[tuple[int, str]] = set()
    try:
        view = client.view(game_id)
        arrived = time.monotonic()
        while view["status"] not in OVER:
            if on_view is not None:
                on_view(view)
            if view["status"] == "paused":
                time.sleep(PAUSED_POLL_S)
                view = client.view(game_id)
                arrived = time.monotonic()
                continue
            decision = view["decision"]
            if decision is not None and (view["rev"], decision["type"]) not in answered:
                answered.add((view["rev"], decision["type"]))
                budget_s = _budget(view, margin_s)
                if budget_s > 0:
                    action, why = thinker.decide(view, budget_s)
                else:
                    action, why = fallback(view), f"only {decision['deadline_ms']} ms left on the view"
                if why is not None:
                    log.warning("fallback move at rev %d: %s", view["rev"], why)
                if not _skip(view, action):
                    deadline_ms = decision.get("deadline_ms")
                    not_after = None if deadline_ms is None else arrived + deadline_ms / 1000 - SUBMIT_SLACK_S
                    _submit(client, view, action, not_after)
            view = client.view(game_id, after_rev=view["rev"])
            arrived = time.monotonic()
    except LadderError as exc:
        if exc.code != "game_over":
            raise
        view = {"game_id": game_id, "status": "finished", "decision": None}
    if on_view is not None:
        on_view(view)
    return view


def run(client: Client, bot: Bot, *, games: int | None = None, poll_s: float = ACTIVE_POLL_S,
        on_game_end: Callable[[View], Any] | None = None,
        on_view: Callable[[View], None] | None = None,
        on_waiting: Callable[[], Any] | None = None) -> None:
    """Join the queue and play ``games`` games (forever when None).

    The bot leaves the queue as its last wanted game starts, so it is not
    seated again (a seat left empty would be autoplayed and struck).
    ``on_waiting`` is called each time the bot starts waiting for a table.
    """
    client.join_queue()
    waiting = False
    # A timed-out call may still be running when the next game starts.
    # Keep its worker and busy flag, but reset answered revisions per game.
    thinker = Thinker(bot)
    played = 0
    try:
        while games is None or played < games:
            live = [g for g in client.active_games() if g["status"] not in OVER]
            if not live:
                if not waiting and on_waiting is not None:
                    on_waiting()
                waiting = True
                time.sleep(poll_s)
                continue
            waiting = False
            for game in live:
                played += 1
                if games is not None and played >= games:
                    client.leave_queue()
                log.info("playing game %s in seat %d", game["id"], game["seat"])
                final = _play_game(client, game["id"], thinker, MARGIN_S, on_view)
                if on_game_end is not None:
                    on_game_end(final)
    finally:
        thinker.close()
        if games is None or played < games:
            client.leave_queue()
