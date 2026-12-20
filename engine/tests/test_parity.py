"""The exported engine replays the server's golden games exactly.

Each line of ``fixtures/games.jsonl`` is one game played to its end on the
server engine. The test deals the same seeded decks, applies the same
decisions in the ladder's order (the deal with declarations between cards, the
final window from seat 0, the burial, every play) and checks, at each step:
the deck, the deciding seat's view, the legal list it was shown, the cards the
engine actually played, each trick's winner and points, and every round result.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from shengji_engine.enumerate import enumerate_legal
from shengji_engine.game import Game
from shengji_engine.round import HAND_SIZE, actual_play_after
from shengji_engine.view import LadderSeat, Strikes, seat_view

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
LEGAL_CAP = 256


def digest(obj: object) -> str:
    data = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()[:16]


def load_games() -> list[dict[str, Any]]:
    with open(FIXTURES / "games.jsonl") as f:
        return [json.loads(line) for line in f if line.strip()]


class FixtureTable:
    """A table whose rev is the number of decisions taken so far."""

    def __init__(self, game: Game) -> None:
        self.game_id = "g_fixture"
        self.rev = 0
        self.status = "active"
        self.engine = "fixture"
        self.game = game
        self.seats = tuple(LadderSeat(bot_id=f"b_seat{s}", name=f"Seat {s}", house=False) for s in range(4))

    def deadline_ms(self, seat: int) -> int | None:
        return None

    def strikes(self, seat: int) -> Strikes:
        return Strikes()


class Replay:
    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record
        self.game = Game(rng=random.Random(record["seed"]), start_level=record["start_level"], games_to_win=1)
        self.table = FixtureTable(self.game)
        self.done = 0
        self.labels: dict[str, Any] = {}

    def view(self, seat: int, label: str | None = None) -> str:
        self.table.rev = self.done
        view = seat_view(self.table, seat)
        if label is not None:
            if label not in self.labels and view["decision"] is not None:
                assert seat_view(self.table, seat, can_act=False) == {**view, "decision": None}
            self.labels.setdefault(label, view)
        return digest(view)

    def check(self, want: dict[str, Any], got: dict[str, Any], where: str) -> None:
        assert got == want, f"seed {self.record['seed']} {where}: want {want} got {got}"
        self.done += 1

    def deal(self, rnd: Any, events: list[dict[str, Any]], where: str) -> None:
        for dealt in range(1, 4 * HAND_SIZE + 1):
            rnd.deal_next()
            if rnd.phase == "declare":
                rnd.turn = 0
                continue
            for seat in range(4):
                if not rnd.declare_options(seat):
                    continue
                sha = self.view(seat, "declare_deal")
                nxt = events[0] if events else None
                if nxt and nxt["e"] == "declare" and nxt["seat"] == seat and nxt["dealt"] == dealt:
                    rnd.declare(seat, list(nxt["cards"]))
                    got = {"e": "declare", "seat": seat, "cards": nxt["cards"], "dealt": dealt, "view": sha}
                    self.check(events.pop(0), got, where)

    def window(self, rnd: Any, events: list[dict[str, Any]], where: str) -> None:
        while rnd.turn is not None:
            seat = rnd.turn
            sha = self.view(seat, "declare_window")
            cards = events[0]["cards"]
            if cards:
                rnd.declare(seat, list(cards))
            else:
                rnd.pass_declare(seat)
            rnd.turn = next(((seat + k) % 4 for k in range(1, 5) if (seat + k) % 4 not in rnd.passed), None)
            self.check(events.pop(0), {"e": "window", "seat": seat, "cards": cards, "view": sha}, where)

    def play(self, rnd: Any, events: list[dict[str, Any]], where: str) -> None:
        while rnd.phase == "play":
            seat = rnd.turn
            legal = enumerate_legal(rnd, seat, cap=LEGAL_CAP)
            sha = self.view(seat, "play_lead" if not rnd.trick.plays else "play_follow")
            cards = list(events[0]["cards"])
            before = rnd.last_trick
            rnd.play(seat, cards)
            got: dict[str, Any] = {"e": "play", "seat": seat, "cards": cards, "view": sha,
                                   "legal": [legal.count, legal.complete, digest(legal.actions)]}
            played = actual_play_after(rnd, seat, before)
            if sorted(played) != sorted(cards):
                got["played"] = played
                self.view(seat, "failed_throw")
            if rnd.last_trick is not before:
                got["trick"] = [rnd.last_trick.winner, rnd.last_trick.points]
            self.check(events.pop(0), got, where)

    def round(self, want: dict[str, Any], number: int) -> None:
        where = f"round {number}"
        rnd = self.game.start_round()
        assert digest(rnd.deck) == want["deck"], f"seed {self.record['seed']} {where}: deck differs"
        events = list(want["events"])
        self.deal(rnd, events, where)
        self.window(rnd, events, where)
        rnd.finalize_declare()
        banker = rnd.banker
        sha = self.view(banker, "bury")
        event = events.pop(0)
        rnd.bury(banker, list(event["cards"]))
        self.check(event, {"e": "bury", "seat": banker, "cards": event["cards"], "view": sha}, where)
        self.play(rnd, events, where)
        assert not events, f"seed {self.record['seed']} {where}: {len(events)} events left over"
        result = json.loads(json.dumps(asdict(self.game.finish_round())))
        assert result == want["result"], f"seed {self.record['seed']} {where}: result differs"
        assert self.view(0, "round_end") == want["end_view"], f"seed {self.record['seed']} {where}: end view"

    def run(self) -> None:
        for number, want in enumerate(self.record["rounds"], start=1):
            assert not self.game.game_over, f"seed {self.record['seed']}: game ended early"
            self.round(want, number)
        assert self.game.game_over, f"seed {self.record['seed']}: game did not end"
        final = {"levels": list(self.game.levels), "games_won": list(self.game.games_won)}
        assert final == self.record["final"]


GAMES = load_games()


@pytest.mark.parametrize("record", GAMES, ids=[f"seed{g['seed']}-from{g['start_level']}" for g in GAMES])
def test_golden_game(record: dict[str, Any]) -> None:
    Replay(record).run()


def test_full_views_match() -> None:
    """``views.json`` holds one complete view of each kind; the replay must
    show the same views at the same moments."""
    want = json.loads((FIXTURES / "views.json").read_text())
    seen: dict[str, Any] = {}
    for record in GAMES:
        replay = Replay(record)
        replay.run()
        for label, view in replay.labels.items():
            seen.setdefault(label, view)
        if set(want) <= set(seen):
            break
    for label, view in want.items():
        assert json.loads(json.dumps(seen[label])) == view, label


def test_manifest_matches_files() -> None:
    root = FIXTURES.parent
    manifest = json.loads((root / "MANIFEST.json").read_text())
    for name, entry in manifest["files"].items():
        data = (root / manifest["package"] / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"], name
    for name, sha in manifest["fixtures"].items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == sha, name
