"""Play four bots against each other offline, with the ladder's rules and views.

    python runner/local.py --seats greedy,random,greedy,random --games 4 --seed 1
    python runner/local.py --seats my_bot.py:MyBot,random,random,random

A seat is ``random``, ``greedy`` (the examples), ``path/to/file.py:Class`` or
``package.module:Class``. The class is built with no arguments and must have
``decide(view) -> action`` (see SPEC.md). Each game is one full game to A, as
on the ladder.

The table follows the server's order: the deal card by card (every seat
holding a declaration is asked after each card), the final window from seat
0, the burial, then every play. Views come from the same code the server
uses. A rejected action (bad shape, a bot exception or illegal) is replaced
by the ladder's autoplay and counted once; a decision slower than the
deadline is counted too. A bot ready for the ladder shows 0 of both, and any
rejection makes the runner exit 1.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import random
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "engine", ROOT / "sdk" / "python"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from shengji_engine.actions import autoplay, decode  # noqa: E402
from shengji_engine.game import Game  # noqa: E402
from shengji_engine.legal import IllegalPlay  # noqa: E402
from shengji_engine.round import HAND_SIZE, Round  # noqa: E402
from shengji_engine.view import LadderSeat, Strikes, seat_view  # noqa: E402

DEADLINE_S = 30.0
BUILTIN = {"random": ROOT / "examples" / "random_bot.py:RandomBot",
           "greedy": ROOT / "examples" / "greedy_bot.py:GreedyBot"}


class Bot(Protocol):
    def decide(self, view: dict[str, Any]) -> dict[str, Any]: ...


def load_bot(spec: str) -> Bot:
    """A bot from ``random``, ``greedy``, ``file.py:Class`` or ``module:Class``."""
    target = str(BUILTIN.get(spec, spec))
    where, _, name = target.rpartition(":")
    if not where or not name:
        raise SystemExit(f"bad seat {spec!r}: use random, greedy, file.py:Class or module:Class")
    if where.endswith(".py"):
        # Annotation resolution looks up the defining module, including
        # while dataclass decorators run. Each seat gets a fresh namespace.
        module_name = f"_shengji_bot_{uuid.uuid4().hex}"
        loaded = importlib.util.spec_from_file_location(module_name, where)
        if loaded is None or loaded.loader is None:
            raise SystemExit(f"cannot load {where}")
        module = importlib.util.module_from_spec(loaded)
        sys.modules[module_name] = module
        try:
            loaded.loader.exec_module(module)
        except BaseException:
            sys.modules.pop(module_name, None)
            raise
    else:
        module = importlib.import_module(where)
    return getattr(module, name)()


@dataclass
class SeatStats:
    decisions: int = 0
    rejected: int = 0
    slow: int = 0
    think_s: float = 0.0
    max_think_s: float = 0.0
    errors: list[str] = field(default_factory=list)


class LocalTable:
    """One game for four bots; it supplies what ``seat_view`` reads."""

    def __init__(self, bots: list[Bot], names: list[str], *, seed: int, game_no: int, start_level: str,
                 deadline_s: float, record: list[dict[str, Any]] | None = None) -> None:
        self.game_id = f"g_local{game_no}"
        self.rev = 0
        self.status = "active"
        self.engine = "local"
        self.game = Game(rng=random.Random(0), start_level=start_level, games_to_win=1)
        self.seats = tuple(LadderSeat(bot_id=f"b_local{s}", name=names[s], house=False) for s in range(4))
        self.bots = bots
        self.seed = seed
        self.deadline_s = deadline_s
        self.stats = [SeatStats() for _ in range(4)]
        self.record = record
        self._clock: set[int] = set()

    def deadline_ms(self, seat: int) -> int | None:
        return int(self.deadline_s * 1000) if seat in self._clock else None

    def strikes(self, seat: int) -> Strikes:
        return Strikes()

    @property
    def rnd(self) -> Round:
        assert self.game.round is not None
        return self.game.round

    def ask(self, seat: int, kind: str) -> tuple[dict[str, Any], Any]:
        """The bot's answer to its current decision, checked for shape. A
        malformed answer or a bot exception is rejected here, once, and comes
        back as None, so callers reject only well-formed wrong answers."""
        if kind != "deal":
            self._clock = {seat}
        view = seat_view(self, seat)
        self._clock = set()
        stats = self.stats[seat]
        start = time.perf_counter()
        try:
            raw = self.bots[seat].decide(json.loads(json.dumps(view)))
            action = decode(raw)
        except Exception as exc:  # noqa: BLE001 - a bot's failure is counted, not fatal
            action = None
            self.reject(seat, f"{type(exc).__name__}: {exc}")
        took = time.perf_counter() - start
        stats.decisions += 1
        stats.think_s += took
        stats.max_think_s = max(stats.max_think_s, took)
        stats.slow += kind != "deal" and took > self.deadline_s
        return view, action

    def reject(self, seat: int, why: str) -> None:
        self.stats[seat].rejected += 1
        self.stats[seat].errors.append(why)

    def log(self, seat: int, kind: str, cards: list[str], auto: bool = False) -> None:
        self.rev += 1
        if self.record is not None:
            self.record.append({"round_no": self.game.round_no, "rev": self.rev, "seat": seat, "kind": kind,
                                "cards": cards, "auto": auto})

    # ------------------------------------------------------------ phases
    def deal(self) -> None:
        rnd = self.rnd
        for _ in range(4 * HAND_SIZE):
            rnd.deal_next()
            self.rev += 1
            if rnd.phase == "declare":
                rnd.turn = 0
                return
            for seat in range(4):
                if not rnd.declare_options(seat):
                    continue
                _, action = self.ask(seat, "deal")
                if action is None or action.type == "pass":
                    continue
                if action.type != "declare" or list(action.cards) not in rnd.declare_options(seat):
                    self.reject(seat, f"not a declaration on offer: {action}")
                    continue
                rnd.declare(seat, list(action.cards))
                self.log(seat, "declare", list(action.cards))

    def window(self) -> None:
        rnd = self.rnd
        while rnd.turn is not None:
            seat = rnd.turn
            _, action = self.ask(seat, "window")
            if action is not None and action.type == "declare" and list(action.cards) in rnd.declare_options(seat):
                rnd.declare(seat, list(action.cards))
                self.log(seat, "declare", list(action.cards))
            else:
                if action is not None and action.type != "pass":
                    self.reject(seat, f"not a pass or a declaration on offer: {action}")
                rnd.pass_declare(seat)
                self.log(seat, "pass", [], auto=action is None or action.type != "pass")
            rnd.turn = next(((seat + k) % 4 for k in range(1, 5) if (seat + k) % 4 not in rnd.passed), None)

    def decide(self, seat: int, kind: str) -> None:
        """One bury or play: the bot's if the engine accepts it, else autoplay."""
        rnd = self.rnd
        _, action = self.ask(seat, kind)
        if action is not None and action.type == kind:
            try:
                (rnd.bury if kind == "bury" else rnd.play)(seat, list(action.cards))
            except IllegalPlay as exc:
                self.reject(seat, f"illegal {kind} {list(action.cards)}: {exc}")
            else:
                self.log(seat, kind, list(action.cards))
                return
        elif action is not None:
            self.reject(seat, f"expected a {kind} action, got {action.type}")
        fallback = autoplay(rnd, seat, kind)
        (rnd.bury if kind == "bury" else rnd.play)(seat, list(fallback.cards))
        self.log(seat, kind, list(fallback.cards), auto=True)

    def play_round(self) -> dict[str, Any]:
        seed = hashlib.sha256(f"{self.seed}:{self.game_id}:{self.game.round_no + 1}".encode()).digest()
        self.game.rng.seed(int.from_bytes(seed, "big"))
        rnd = self.game.start_round()
        self.rev += 1
        self.deal()
        self.window()
        rnd.finalize_declare()
        self.rev += 1
        assert rnd.banker is not None
        self.decide(rnd.banker, "bury")
        while rnd.phase == "play":
            assert rnd.turn is not None
            self.decide(rnd.turn, "play")
        result = self.game.finish_round()
        self.rev += 1
        return {"banker": rnd.banker, "attacker_points": result.attacker_points, "winner_team": result.winner_team,
                "level_change": result.level_change, "levels": list(result.new_levels)}

    def play(self) -> list[dict[str, Any]]:
        rounds = []
        while not self.game.game_over:
            rounds.append(self.play_round())
        self.status = "finished"
        return rounds


def report(names: list[str], games: list[dict[str, Any]], stats: list[SeatStats]) -> str:
    wins = defaultdict(int)
    rounds_won = defaultdict(int)
    rounds = 0
    for g in games:
        wins[g["winner_team"]] += 1
        for r in g["rounds"]:
            rounds += 1
            rounds_won[r["winner_team"]] += 1
    lines = [f"{len(games)} games, {rounds} rounds", "",
             f"{'seat':<5}{'bot':<24}{'team':>5}{'games won':>11}{'rounds won':>12}{'rejected':>10}{'slow':>6}"
             f"{'avg ms':>9}{'max ms':>9}"]
    for s, name in enumerate(names):
        st = stats[s]
        avg = 1000 * st.think_s / st.decisions if st.decisions else 0.0
        lines.append(f"{s:<5}{name:<24}{s % 2:>5}{wins[s % 2]:>11}{rounds_won[s % 2]:>12}{st.rejected:>10}"
                     f"{st.slow:>6}{avg:>9.1f}{1000 * st.max_think_s:>9.1f}")
    for s, name in enumerate(names):
        for line in stats[s].errors[:3]:
            lines.append(f"seat {s} ({name}): {line}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Play four bots against each other offline.")
    parser.add_argument("--seats", default="greedy,random,greedy,random",
                        help="four comma-separated bots for seats 0-3 (teams: 0+2 and 1+3)")
    parser.add_argument("--games", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--start-level", default="2", help="both teams' starting level (2 to A)")
    parser.add_argument("--deadline", type=float, default=DEADLINE_S, help="seconds per decision")
    parser.add_argument("--record", type=Path, help="write each game's actions to DIR/game-N.jsonl")
    args = parser.parse_args(argv)
    specs = [s.strip() for s in args.seats.split(",")]
    if len(specs) != 4:
        parser.error("--seats needs exactly four bots")
    bots = [load_bot(s) for s in specs]
    names = [Path(s.split(":")[-1]).name for s in specs]
    stats = [SeatStats() for _ in range(4)]
    games = []
    for n in range(args.games):
        record: list[dict[str, Any]] | None = [] if args.record else None
        table = LocalTable(bots, names, seed=args.seed, game_no=n, start_level=args.start_level,
                           deadline_s=args.deadline, record=record)
        rounds = table.play()
        games.append({"rounds": rounds, "winner_team": rounds[-1]["winner_team"]})
        for total, st in zip(stats, table.stats):
            for f in ("decisions", "rejected", "slow", "think_s"):
                setattr(total, f, getattr(total, f) + getattr(st, f))
            total.max_think_s = max(total.max_think_s, st.max_think_s)
            total.errors += st.errors
        if args.record:
            args.record.mkdir(parents=True, exist_ok=True)
            with open(args.record / f"game-{n}.jsonl", "w") as f:
                f.writelines(json.dumps(row) + "\n" for row in record or [])
    print(report(names, games, stats))
    return 1 if any(st.rejected for st in stats) else 0


if __name__ == "__main__":
    sys.exit(main())
