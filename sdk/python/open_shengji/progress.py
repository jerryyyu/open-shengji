"""What a builder sees while a bot plays: one line per event, from the views.

``Progress`` turns the views that ``run`` already fetches into short lines:
the seating, one line per round and a summary when the game ends. It makes
no requests of its own; the caller adds the placement line, which needs
``/bots/me``.
"""

from __future__ import annotations

import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from .types import View

API_SUFFIX = "/api/ladder"
SUITS = {"S": "spades", "H": "hearts", "D": "diamonds", "C": "clubs", "NT": "no trump"}


def site_url(base_url: str) -> str:
    """The web site that serves a ladder API at ``base_url``."""
    base = base_url.rstrip("/")
    parts = urllib.parse.urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise ValueError("the ladder URL must be http:// or https:// with a host and no user name")
    if not base.endswith(API_SUFFIX):
        raise ValueError(f"the ladder URL must end in {API_SUFFIX}")
    return base[: -len(API_SUFFIX)]


def game_url(base_url: str, game_id: str) -> str:
    return f"{site_url(base_url)}/ladder/games/{urllib.parse.quote(game_id, safe='')}"


def bot_url(base_url: str, bot_id: str) -> str:
    return f"{site_url(base_url)}/ladder/bots/{urllib.parse.quote(bot_id, safe='')}"


def duration(seconds: float) -> str:
    minutes, secs = divmod(int(round(seconds)), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {secs:02d}s"


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" + ("" if n == 1 else "s")


class Progress:
    """Follows one bot's games through their views and prints a line per
    event. ``say`` receives each line."""

    def __init__(self, base_url: str, say: Callable[[str], Any], *, clock: Callable[[], float] = time.monotonic):
        self.base_url = base_url
        self.say = say
        self.clock = clock
        self.game_id: str | None = None
        self.started = 0.0
        self.you = 0
        self.names: list[str] = []
        self.reported: set[int] = set()
        self.rounds_won = 0
        self.last: View | None = None

    # ------------------------------------------------------------ hooks for run()
    def waiting(self) -> None:
        self.say("Queued. Waiting for a table...")

    def view(self, view: View) -> None:
        if view.get("game_id") != self.game_id:
            self._seat(view)
        if "match" not in view:
            return
        last = self.last
        number = view["match"]["round_no"]
        result = (view.get("round") or {}).get("last_result")
        if view.get("phase") in ("round_end", "over") and result is not None:
            self._round(number, view, result)
        elif last is not None and "match" in last and number > last["match"]["round_no"]:
            self._round_unseen(last["match"]["round_no"], last, view)
        self.last = view

    def game_over(self, view: View) -> str:
        """The summary line for a finished game (also passed to ``say``)."""
        if view.get("game_id") != self.game_id:
            self._seat(view)
        final = view if "match" in view else self.last
        rounds = final["match"]["round_no"] if final and "match" in final else len(self.reported)
        took = duration(self.clock() - self.started)
        url = game_url(self.base_url, str(view["game_id"]))
        if view.get("status") != "finished":
            line = f"Game {view['game_id']} ended without a result ({view.get('status')}) after {took}."
        else:
            outcome = "result unknown"
            if final and "match" in final:
                won = final["match"]["games_won"]
                team = self.you % 2
                outcome = "won" if won[team] > won[1 - team] else "lost"
            line = (f"Game over: {outcome}. {_plural(rounds, 'round')}, {self.rounds_won} won by your team, "
                    f"in {took}. Replay: {url}")
        self.say(line)
        self.game_id = None
        return line

    # ------------------------------------------------------------ lines
    def _seat(self, view: View) -> None:
        self.game_id = view.get("game_id")
        self.started = self.clock()
        self.reported = set()
        self.rounds_won = 0
        self.last = None
        if "seats" not in view or "you" not in view:
            self.names = []
            return
        self.you = view["you"]
        self.names = [s["name"] for s in view["seats"]]
        partner = self.names[(self.you + 2) % 4]
        opponents = ", ".join(self.names[(self.you + k) % 4] for k in (1, 3))
        self.say(f"Seated in game {self.game_id}, seat {self.you}. Partner: {partner}. Opponents: {opponents}.")

    def _who(self, seat: int | None) -> str:
        if seat is None or not self.names:
            return "unknown"
        if seat == self.you:
            return "you"
        if seat == (self.you + 2) % 4:
            return f"{self.names[seat]} (partner)"
        return f"{self.names[seat]} (opponent)"

    def _levels(self, view: View) -> str:
        levels = view["match"]["levels"]
        team = self.you % 2
        return f"us {levels[team]}, them {levels[1 - team]}"

    def _round(self, number: int, view: View, result: dict[str, Any]) -> None:
        if number in self.reported:
            return
        self.reported.add(number)
        rnd = view.get("round") or {}
        won = result["winner_team"] == self.you % 2
        self.rounds_won += won
        change = result["level_change"]
        gain = f"+{_plural(change, 'level')}" if change else "no level change"
        outcome = f"won, {gain}" if won else (f"lost, them {gain}" if change else f"lost, {gain}")
        trump = rnd.get("trump") or {}
        suit = SUITS.get(trump.get("suit"), trump.get("suit"))
        trump_text = f"Trump {trump.get('rank')} {suit}" if trump else "Trump unknown"
        self.say(f"Round {number}: {outcome}. {trump_text}, banker {self._who(rnd.get('banker'))}. "
                 f"Levels: {self._levels(view)}.")

    def _round_unseen(self, number: int, before: View, after: View) -> None:
        """A round whose end view was never fetched: report what changed."""
        if number in self.reported:
            return
        self.reported.add(number)
        team = self.you % 2
        was, now = before["match"]["levels"], after["match"]["levels"]
        if was[team] != now[team]:
            self.rounds_won += 1
        self.say(f"Round {number} ended. Levels: {self._levels(after)}.")
