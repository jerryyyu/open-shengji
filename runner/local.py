"""Play four bots against each other offline, with the ladder's rules and views.

    python runner/local.py --bot my_bot.py:MyBot                 # the ladder bar: READY or NOT READY
    python runner/local.py --bot my_bot.py:MyBot --report json   # the same, also written to report.json
    python runner/local.py --seats greedy,random,greedy,random --games 4 --seed 1

A seat is ``random``, ``greedy`` (the examples), ``path/to/file.py:Class`` or
``package.module:Class``. The class is built with no arguments and must have
``decide(view) -> action`` (see SPEC.md). Each game is one full game to A, as
on the ladder.

``--bot`` checks a bot against the bar for the ladder: it plays ``--games``
games (200 by default) against ``--vs`` (greedy by default), half with the
bot in seats 0 and 2 and half, on the same deals, in seats 1 and 3, so the
seat advantage cancels. The bot is READY when it wins at least 55% of the
games, over at least 200 full games from level 2 under the ladder's 30 s
deadline, with 0 rejected and 0 slow decisions; the exit status is 0 only
then. ``--deadline`` and ``--start-level`` still work with ``--bot``, for
exploring, but such a run is never READY, and its slow decisions are
counted against the ladder's budget whatever deadline the views show.

The table follows the server's order: the deal card by card (every seat
holding a declaration is asked after each card), the final window from seat
0, the burial, then every play. Views come from the same code the server
uses. A rejected action (bad shape, a bot exception or illegal) is replaced
by the ladder's autoplay and counted once. A slow decision is one the SDK
would cut off: longer than the deadline less the SDK's margin, or, for a
declaration during the deal, longer than the SDK lets the bot think between
cards. With ``--seats`` the deadline is ``--deadline``, and any rejection
makes the runner exit 1.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import importlib.util
import json
import math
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

from open_shengji.loop import DEAL_THINK_S, MARGIN_S  # noqa: E402

DEADLINE_S = 30.0
# The ladder bar: full games won against greedy, over both seatings.
BAR_START_LEVEL = "2"
BAR_WIN_RATE = 0.55
BAR_GAMES = 200
BAR_OPPONENT = "greedy"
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
    times: list[float] = field(default_factory=list)

    def add(self, other: SeatStats) -> None:
        for f in ("decisions", "rejected", "slow", "think_s"):
            setattr(self, f, getattr(self, f) + getattr(other, f))
        self.max_think_s = max(self.max_think_s, other.max_think_s)
        self.errors += other.errors
        self.times += other.times


class LocalTable:
    """One game for four bots; it supplies what ``seat_view`` reads."""

    def __init__(self, bots: list[Bot], names: list[str], *, seed: int, game_no: int, start_level: str,
                 deadline_s: float, slow_deadline_s: float | None = None,
                 record: list[dict[str, Any]] | None = None) -> None:
        self.game_id = f"g_local{game_no}"
        self.rev = 0
        self.status = "active"
        self.engine = "local"
        self.game = Game(rng=random.Random(0), start_level=start_level, games_to_win=1)
        self.seats = tuple(LadderSeat(bot_id=f"b_local{s}", name=names[s], house=False) for s in range(4))
        self.bots = bots
        self.seed = seed
        self.deadline_s = deadline_s
        # the deadline that slow decisions are counted against
        self.slow_deadline_s = deadline_s if slow_deadline_s is None else slow_deadline_s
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
        stats.times.append(took)
        stats.slow += took > (DEAL_THINK_S if kind == "deal" else self.slow_deadline_s - MARGIN_S)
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


def wilson(wins: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """The 95% Wilson score interval for a win rate."""
    if n == 0:
        return 0.0, 1.0
    p = wins / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def percentile_ms(times: list[float], p: float) -> float | None:
    if not times:
        return None
    xs = sorted(times)
    return round(1000 * xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))], 3)


def seatings(specs: list[str], both: bool) -> list[list[str]]:
    """The seatings to play: as given, then (with ``both``) every bot moved
    one seat on, so the pair in seats 0+2 plays from 1+3 on the same deals."""
    return [specs, [specs[3], specs[0], specs[1], specs[2]]] if both else [specs]


def side_name(spec: str) -> str:
    return Path(spec.split(":")[-1]).name


def summarize(specs: list[str], runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Results per side. Side 0 is the pair given in seats 0 and 2, side 1
    the pair in seats 1 and 3, wherever later seatings put them."""
    sides = []
    for side in (0, 1):
        stats = SeatStats()
        games = won = rounds = rounds_won = levels = their_levels = 0
        by_seating = []
        for run in runs:
            team = (side + run["shift"]) % 2
            seat_won = sum(g["winner_team"] == team for g in run["games"])
            by_seating.append({"seats": [team, team + 2], "games": len(run["games"]), "games_won": seat_won})
            games += len(run["games"])
            won += seat_won
            for g in run["games"]:
                for r in g["rounds"]:
                    rounds += 1
                    if r["winner_team"] == team:
                        rounds_won += 1
                        levels += r["level_change"]
                    else:
                        their_levels += r["level_change"]
            for seat in (team, team + 2):
                stats.add(run["stats"][seat])
        lo, hi = wilson(won, games)
        sides.append({
            "bots": [side_name(specs[side]), side_name(specs[side + 2])],
            "games": games, "games_won": won, "win_rate": won / games if games else 0.0, "ci95": [lo, hi],
            "rounds": rounds, "rounds_won": rounds_won, "round_win_rate": rounds_won / rounds if rounds else 0.0,
            "levels_per_round": levels / rounds if rounds else 0.0,
            "net_levels_per_round": (levels - their_levels) / rounds if rounds else 0.0,
            "decisions": stats.decisions, "rejected": stats.rejected, "slow": stats.slow,
            "decision_ms": {"p50": percentile_ms(stats.times, 50), "p99": percentile_ms(stats.times, 99),
                            "max": round(1000 * stats.max_think_s, 3)},
            "errors": stats.errors[:5],
            "by_seating": by_seating,
        })
    return {"seats": specs, "seatings": len(runs), "games": sum(len(r["games"]) for r in runs), "sides": sides}


def verdict(summary: dict[str, Any], opponent: str, *, start_level: str = BAR_START_LEVEL,
            deadline_s: float = DEADLINE_S) -> dict[str, Any]:
    """READY when the bot in side 0 clears the ladder bar."""
    bot = summary["sides"][0]
    reasons = []
    if opponent != BAR_OPPONENT:
        reasons.append(f"the bar is measured against {BAR_OPPONENT}, not {opponent}")
    if start_level != BAR_START_LEVEL:
        reasons.append(f"games started at level {start_level}; the bar is full games from {BAR_START_LEVEL}")
    if deadline_s != DEADLINE_S:
        reasons.append(f"views showed a {deadline_s:g} s deadline; the bar uses the ladder's {DEADLINE_S:g} s")
    if bot["games"] < BAR_GAMES:
        reasons.append(f"{bot['games']} games played; the bar needs at least {BAR_GAMES}")
    if bot["win_rate"] < BAR_WIN_RATE:
        reasons.append(f"won {100 * bot['win_rate']:.1f}% of games; the bar is {100 * BAR_WIN_RATE:.0f}%")
    if bot["rejected"]:
        reasons.append(f"{bot['rejected']} rejected decisions; the bar is 0")
    if bot["slow"]:
        reasons.append(f"{bot['slow']} slow decisions; the bar is 0")
    return {"ready": not reasons, "reasons": reasons,
            "bar": {"opponent": BAR_OPPONENT, "min_games": BAR_GAMES, "min_win_rate": BAR_WIN_RATE,
                    "rejected": 0, "slow": 0, "seatings": "both, on the same deals",
                    "start_level": BAR_START_LEVEL, "deadline_s": DEADLINE_S},
            "run": {"start_level": start_level, "deadline_s": deadline_s}}


def seat_table(names: list[str], games: list[dict[str, Any]], stats: list[SeatStats]) -> list[str]:
    wins: dict[int, int] = defaultdict(int)
    rounds_won: dict[int, int] = defaultdict(int)
    for g in games:
        wins[g["winner_team"]] += 1
        for r in g["rounds"]:
            rounds_won[r["winner_team"]] += 1
    lines = [f"{'seat':<5}{'bot':<24}{'team':>5}{'games won':>11}{'rounds won':>12}{'rejected':>10}{'slow':>6}"
             f"{'avg ms':>9}{'max ms':>9}"]
    for s, name in enumerate(names):
        st = stats[s]
        avg = 1000 * st.think_s / st.decisions if st.decisions else 0.0
        lines.append(f"{s:<5}{name:<24}{s % 2:>5}{wins[s % 2]:>11}{rounds_won[s % 2]:>12}{st.rejected:>10}"
                     f"{st.slow:>6}{avg:>9.1f}{1000 * st.max_think_s:>9.1f}")
    return lines


def report(names: list[str], games: list[dict[str, Any]], stats: list[SeatStats]) -> str:
    """One seating's games, seat by seat."""
    rounds = sum(len(g["rounds"]) for g in games)
    lines = [f"{len(games)} games, {rounds} rounds", "", *seat_table(names, games, stats)]
    for s, name in enumerate(names):
        for line in stats[s].errors[:3]:
            lines.append(f"seat {s} ({name}): {line}")
    return "\n".join(lines)


def side_report(summary: dict[str, Any]) -> str:
    lines = [f"{'side':<28}{'games won':>17}{'95% CI':>14}{'rounds won':>19}{'levels/rd':>11}{'rejected':>10}"
             f"{'slow':>6}{'p50 ms':>9}{'p99 ms':>9}"]
    for side in summary["sides"]:
        lo, hi = side["ci95"]
        ms = side["decision_ms"]
        label = " + ".join(dict.fromkeys(side["bots"]))
        ci = f"{100 * lo:.1f}-{100 * hi:.1f}%"
        lines.append(
            f"{label:<28}{side['games_won']:>6}/{side['games']:<4}{100 * side['win_rate']:>5.1f}%"
            f"{ci:>14}"
            f"{side['rounds_won']:>8}/{side['rounds']:<4}{100 * side['round_win_rate']:>5.1f}%"
            f"{side['levels_per_round']:>11.3f}{side['rejected']:>10}{side['slow']:>6}"
            f"{ms['p50'] or 0:>9.2f}{ms['p99'] or 0:>9.2f}")
    if summary["seatings"] > 1:
        bot = summary["sides"][0]
        parts = [f"seats {s['seats'][0]}+{s['seats'][1]}: {s['games_won']}/{s['games']}" for s in bot["by_seating"]]
        lines.append(f"{' + '.join(dict.fromkeys(bot['bots']))} by seating: " + ", ".join(parts))
    for side in summary["sides"]:
        for line in side["errors"][:3]:
            lines.append(f"{' + '.join(dict.fromkeys(side['bots']))}: {line}")
    return "\n".join(lines)


def verdict_line(v: dict[str, Any], summary: dict[str, Any]) -> str:
    bot = summary["sides"][0]
    if v["ready"]:
        return (f"READY: won {100 * bot['win_rate']:.1f}% of {bot['games']} games against {BAR_OPPONENT} "
                f"over both seatings (bar {100 * BAR_WIN_RATE:.0f}% of at least {BAR_GAMES}), "
                f"0 rejected, 0 slow.")
    return "NOT READY: " + "; ".join(v["reasons"]) + "."


def play_seating(specs: list[str], games: int, args: argparse.Namespace, shift: int) -> dict[str, Any]:
    bots = [load_bot(s) for s in specs]
    names = [side_name(s) for s in specs]
    stats = [SeatStats() for _ in range(4)]
    played = []
    for n in range(games):
        record: list[dict[str, Any]] | None = [] if args.record else None
        table = LocalTable(bots, names, seed=args.seed, game_no=n, start_level=args.start_level,
                           deadline_s=args.deadline, slow_deadline_s=DEADLINE_S if args.bot else None,
                           record=record)
        rounds = table.play()
        played.append({"rounds": rounds, "winner_team": rounds[-1]["winner_team"]})
        for total, st in zip(stats, table.stats):
            total.add(st)
        if args.record:
            args.record.mkdir(parents=True, exist_ok=True)
            suffix = f"-seating{shift}" if shift else ""
            with open(args.record / f"game-{n}{suffix}.jsonl", "w") as f:
                f.writelines(json.dumps(row) + "\n" for row in record or [])
    return {"specs": specs, "names": names, "shift": shift, "games": played, "stats": stats}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Play four bots against each other offline.")
    parser.add_argument("--bot", help="check this bot against the ladder bar: it plays --vs in both seatings")
    parser.add_argument("--vs", default=BAR_OPPONENT, help=f"the opponent for --bot (default {BAR_OPPONENT})")
    parser.add_argument("--seats", default=None,
                        help="four comma-separated bots for seats 0-3 (teams: 0+2 and 1+3); "
                             "default greedy,random,greedy,random")
    parser.add_argument("--both-seatings", action="store_true",
                        help="with --seats: also play every deal with each bot moved one seat on")
    parser.add_argument("--games", type=int, default=None,
                        help=f"games in all, over every seating (default {BAR_GAMES} with --bot, else 1)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--start-level", default=BAR_START_LEVEL,
                        help="both teams' starting level (2 to A; with --bot, any but 2 makes the run NOT READY)")
    parser.add_argument("--deadline", type=float, default=DEADLINE_S,
                        help=f"seconds per decision (default {DEADLINE_S:g}, the ladder's; with --bot, "
                             "any other value makes the run NOT READY)")
    parser.add_argument("--record", type=Path, help="write each game's actions to DIR/game-N.jsonl")
    parser.add_argument("--report", choices=["text", "json"], default="text",
                        help="json: also write the results to --out")
    parser.add_argument("--out", type=Path, default=Path("report.json"), help="where --report json writes")
    args = parser.parse_args(argv)
    if args.bot and args.seats:
        parser.error("use --bot or --seats, not both")
    if args.bot:
        specs = [args.bot, args.vs, args.bot, args.vs]
        both = True
    else:
        specs = [s.strip() for s in (args.seats or "greedy,random,greedy,random").split(",")]
        both = args.both_seatings
        if len(specs) != 4:
            parser.error("--seats needs exactly four bots")
    total = args.games if args.games is not None else (BAR_GAMES if args.bot else 1)
    if total < 1 or (both and total % 2):
        parser.error("--games must be positive, and even when both seatings are played")
    per_seating = total // 2 if both else total
    runs = [play_seating(seating, per_seating, args, shift)
            for shift, seating in enumerate(seatings(specs, both))]
    summary = summarize(specs, runs)
    if args.bot:
        summary["verdict"] = verdict(summary, args.vs, start_level=args.start_level, deadline_s=args.deadline)
    for run in runs:
        if len(runs) > 1:
            print(f"Seating {run['shift'] + 1}: " + ", ".join(f"{s}={n}" for s, n in enumerate(run["names"])))
        print(report(run["names"], run["games"], run["stats"]))
        print()
    if len(runs) > 1 or args.bot:
        print(side_report(summary))
    if args.bot:
        print()
        print(verdict_line(summary["verdict"], summary))
    if args.report == "json":
        args.out.write_text(json.dumps(summary, indent=1) + "\n")
        print(f"wrote {args.out}")
    if args.bot:
        return 0 if summary["verdict"]["ready"] else 1
    return 1 if any(st.rejected for run in runs for st in run["stats"]) else 0


if __name__ == "__main__":
    sys.exit(main())
