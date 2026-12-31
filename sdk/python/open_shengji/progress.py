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
from dataclasses import dataclass, field

from .types import LastView, RoundResult, SeatView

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
    minutes, secs = divmod(round(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m {secs:02d}s"


def _plural(n: int, unit: str) -> str:
    return f"{n} {unit}" + ("" if n == 1 else "s")


@dataclass
class _Game:
    """What has been seen of one game."""

    id: str
    started: float
    you: int = 0
    names: list[str] = field(default_factory=list[str])   # empty if no view of the game was seen
    reported: set[int] = field(default_factory=set[int])
    rounds_won: int = 0
    inferred: bool = False   # a round's end was inferred from levels, so rounds_won may be short
    last: SeatView | None = None

    @property
    def team(self) -> int:
        return self.you % 2

    def who(self, seat: int | None) -> str:
        if seat is None or not self.names:
            return "unknown"
        if seat == self.you:
            return "you"
        return f"{self.names[seat]} ({'partner' if seat % 2 == self.team else 'opponent'})"

    def levels(self, view: SeatView) -> str:
        levels = view["match"]["levels"]
        return f"us {levels[self.team]}, them {levels[1 - self.team]}"


class Progress:
    """Follows one bot's games through their views and prints a line per
    event. ``say`` receives each line."""

    def __init__(self, base_url: str, say: Callable[[str], object], *, clock: Callable[[], float] = time.monotonic) -> None:
        self.base_url = base_url
        self.say = say
        self.clock = clock
        self.game: _Game | None = None

    # ------------------------------------------------------------ hooks for run()
    def waiting(self) -> None:
        self.say("Queued. Waiting for a table...")

    def position(self, place: int) -> None:
        self.say(f"Position in the queue: {place}.")

    def view(self, view: LastView) -> None:
        game = self._game(view)
        if "match" not in view:
            return
        number, before = view["match"]["round_no"], game.last
        result = view["round"]["last_result"]
        if view["phase"] in ("round_end", "over") and result is not None:
            self._round(game, view, result)
        elif before is not None and number > before["match"]["round_no"]:
            self._round_unseen(game, before, view)
        game.last = view

    def game_over(self, view: LastView) -> str:
        """The summary line for a finished game (also passed to ``say``).

        Only a finished view with a decisive ``games_won`` gives a result.
        A game that ended out of sight (``410 game_over`` with no final
        view) is reported as a result unknown, with the replay link."""
        game = self._game(view)
        took = duration(self.clock() - game.started)
        if view["status"] == "finished":
            line = f"Game over: {self._outcome(game, view)}, in {took}. Replay: {game_url(self.base_url, game.id)}"
        else:
            line = f"Game {game.id} ended without a result ({view['status']}) after {took}."
        self.say(line)
        self.game = None
        return line

    # ------------------------------------------------------------ lines
    def _game(self, view: LastView) -> _Game:
        """The game this view is from; a new one starts with a line about the seating."""
        if self.game is not None and self.game.id == view["game_id"]:
            return self.game
        game = self.game = _Game(view["game_id"], self.clock())
        if "seats" in view:
            game.you, game.names = view["you"], [seat["name"] for seat in view["seats"]]
            partner, *opponents = (game.names[(game.you + k) % 4] for k in (2, 1, 3))
            self.say(f"Seated in game {game.id}, seat {game.you}. Partner: {partner}. Opponents: {', '.join(opponents)}.")
        return game

    def _outcome(self, game: _Game, view: LastView) -> str:
        if "match" in view and len(set(view["match"]["games_won"])) == 2:
            won, rounds = view["match"]["games_won"], view["match"]["round_no"]
            seen_all = not game.inferred and game.reported == set(range(1, rounds + 1))
            tally = f", {game.rounds_won} won by your team" if seen_all else ""
            return f"{'won' if won[game.team] > won[1 - game.team] else 'lost'}. {_plural(rounds, 'round')}{tally}"
        gone = [game.who(seat) for seat in view.get("forfeited", [])]
        if gone:
            return f"{' and '.join(gone)} forfeited, so there is no winner"
        return "result unknown (the final score was not seen)"

    def _round(self, game: _Game, view: SeatView, result: RoundResult) -> None:
        number, trump = view["match"]["round_no"], view["round"]["trump"]
        if number in game.reported:
            return
        game.reported.add(number)
        won, change = result["winner_team"] == game.team, result["level_change"]
        game.rounds_won += won
        gain = f"{'' if won else 'them '}+{_plural(change, 'level')}" if change else "no level change"
        trump_text = f"Trump {trump['rank']} {SUITS[trump['suit']]}" if trump else "Trump unknown"
        self.say(f"Round {number}: {'won' if won else 'lost'}, {gain}. {trump_text}, banker {game.who(view['round']['banker'])}. "
                 f"Levels: {game.levels(view)}.")

    def _round_unseen(self, game: _Game, before: SeatView, after: SeatView) -> None:
        """A round whose end view was never fetched: report what changed."""
        number = before["match"]["round_no"]
        if number in game.reported:
            return
        game.reported.add(number)
        game.inferred = True   # and rounds_won is then never shown
        self.say(f"Round {number} ended. Levels: {game.levels(after)}.")
