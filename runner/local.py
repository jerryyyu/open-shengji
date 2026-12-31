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
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "engine", ROOT / "sdk" / "python"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from shengji_engine.actions import Action, autoplay, decode  # noqa: E402
from shengji_engine.game import Game, RoundResult  # noqa: E402
from shengji_engine.legal import IllegalPlay  # noqa: E402
from shengji_engine.round import Round  # noqa: E402
from shengji_engine.view import LadderSeat, Strikes, seat_view  # noqa: E402

from open_shengji import Bot  # noqa: E402
from open_shengji.loop import DEAL_THINK_S, MARGIN_S  # noqa: E402

DEADLINE_S = 30.0
# The ladder bar: full games won against greedy, over both seatings.
BAR_START_LEVEL = "2"
BAR_WIN_RATE = 0.55
BAR_GAMES = 200
BAR_OPPONENT = "greedy"
Report = dict[str, Any]   # a part of the results, as ``--report json`` writes them
BUILTIN = {"random": ROOT / "examples" / "random_bot.py:RandomBot",
           "greedy": ROOT / "examples" / "greedy_bot.py:GreedyBot"}


def load_bot(spec: str) -> Bot:
    """A bot from ``random``, ``greedy``, ``file.py:Class`` or ``module:Class``."""
    where, _, name = str(BUILTIN.get(spec, spec)).rpartition(":")
    if not where or not name:
        raise SystemExit(f"bad seat {spec!r}: use random, greedy, file.py:Class or module:Class")
    module = _load_file(where) if where.endswith(".py") else importlib.import_module(where)
    return getattr(module, name)()


def _load_file(path: str) -> ModuleType:
    # Annotation resolution looks up the defining module, including
    # while dataclass decorators run. Each seat gets a fresh namespace.
    name = f"_shengji_bot_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = sys.modules[name] = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


@dataclass
class SeatStats:
    """``times`` has the seconds of every decision, and ``errors`` why each rejected one was."""

    times: list[float] = field(default_factory=list[float])
    errors: list[str] = field(default_factory=list[str])
    slow: int = 0

    @property
    def decisions(self) -> int:
        return len(self.times)

    @property
    def rejected(self) -> int:
        return len(self.errors)

    def add(self, other: SeatStats) -> None:
        self.times += other.times
        self.errors += other.errors
        self.slow += other.slow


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
        self.record = [] if record is None else record
        self._clock: set[int] = set()

    def deadline_ms(self, seat: int) -> int | None:
        return int(self.deadline_s * 1000) if seat in self._clock else None

    def strikes(self, seat: int) -> Strikes:  # noqa: ARG002 - what ``seat_view`` calls
        return Strikes()

    @property
    def rnd(self) -> Round:
        assert self.game.round is not None
        return self.game.round

    def ask(self, seat: int, kind: Literal["deal", "window", "bury", "play"]) -> Action | None:
        """The bot's answer to its current decision, checked for shape. A
        malformed answer or a bot exception is rejected here, once, and comes
        back as None, so callers reject only well-formed wrong answers."""
        self._clock = set() if kind == "deal" else {seat}
        view = seat_view(self, seat)
        stats = self.stats[seat]
        action = None
        start = time.perf_counter()
        try:
            action = decode(self.bots[seat].decide(json.loads(json.dumps(view))))
        except Exception as exc:  # noqa: BLE001 - a bot's failure is counted, not fatal
            self.reject(seat, f"{type(exc).__name__}: {exc}")
        took = time.perf_counter() - start
        stats.times.append(took)
        stats.slow += took > (DEAL_THINK_S if kind == "deal" else self.slow_deadline_s - MARGIN_S)
        return action

    def reject(self, seat: int, why: str) -> None:
        self.stats[seat].errors.append(why)

    def log(self, seat: int, kind: str, cards: list[str], *, auto: bool = False) -> None:
        self.rev += 1
        self.record.append({"round_no": self.game.round_no, "rev": self.rev, "seat": seat, "kind": kind,
                            "cards": cards, "auto": auto})

    # ------------------------------------------------------------ phases
    def deal(self) -> None:
        rnd = self.rnd
        while True:
            rnd.deal_next()
            self.rev += 1
            if rnd.phase != "deal":
                return
            for seat in range(4):
                if rnd.declare_options(seat):
                    self.declare(seat, self.ask(seat, "deal"), "a declaration on offer")

    def window(self) -> None:
        rnd = self.rnd
        rnd.turn = 0
        while rnd.turn is not None:
            seat = rnd.turn
            action = self.ask(seat, "window")
            if not self.declare(seat, action, "a pass or a declaration on offer"):
                rnd.pass_declare(seat)
                self.log(seat, "pass", [], auto=action != Action("pass"))
            rnd.turn = next((s % 4 for s in range(seat + 1, seat + 5) if s % 4 not in rnd.passed), None)

    def declare(self, seat: int, action: Action | None, wanted: str) -> bool:
        """Make the declaration the bot answered with, if it is one on offer."""
        if action is None or action.type == "pass":
            return False
        cards = list(action.cards)
        if action.type != "declare" or cards not in self.rnd.declare_options(seat):
            self.reject(seat, f"not {wanted}: {action}")
            return False
        self.rnd.declare(seat, cards)
        self.log(seat, "declare", cards)
        return True

    def decide(self, seat: int, kind: Literal["bury", "play"]) -> None:
        """One bury or play: the bot's if the engine accepts it, else autoplay."""
        act = self.rnd.bury if kind == "bury" else self.rnd.play
        action = self.ask(seat, kind)
        if action is not None and action.type != kind:
            self.reject(seat, f"expected a {kind} action, got {action.type}")
        elif action is not None:
            cards = list(action.cards)
            try:
                act(seat, cards)
            except IllegalPlay as exc:
                self.reject(seat, f"illegal {kind} {cards}: {exc}")
            else:
                self.log(seat, kind, cards)
                return
        cards = list(autoplay(self.rnd, seat, kind).cards)
        act(seat, cards)
        self.log(seat, kind, cards, auto=True)

    def play_round(self) -> RoundResult:
        seed = hashlib.sha256(f"{self.seed}:{self.game_id}:{self.game.round_no + 1}".encode()).digest()
        self.game.rng.seed(int.from_bytes(seed, "big"))
        rnd = self.game.start_round()
        self.rev += 1
        self.deal()
        self.window()
        rnd.finalize_declare()
        self.rev += 1
        # the generated engine leaves this attribute without a full type
        self.decide(rnd.banker, "bury")  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType, reportArgumentType]
        while rnd.phase == "play":
            assert rnd.turn is not None
            self.decide(rnd.turn, "play")
        result = self.game.finish_round()
        self.rev += 1
        return result

    def play(self) -> list[RoundResult]:
        rounds: list[RoundResult] = []
        while not self.game.game_over:
            rounds.append(self.play_round())
        self.status = "finished"
        return rounds


@dataclass
class Seating:
    """The games of one seating. With ``shift`` 1, every bot sits one seat on from where it was given."""

    shift: int
    names: list[str]
    games: list[list[RoundResult]]   # the rounds of each game
    stats: list[SeatStats]

    def games_won(self, team: int) -> int:
        return sum(rounds[-1].winner_team == team for rounds in self.games)

    def rounds(self) -> list[RoundResult]:
        return [r for rounds in self.games for r in rounds]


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
    return round(1000 * xs[round(p / 100 * (len(xs) - 1))], 3)


def seatings(specs: list[str], both: bool) -> list[list[str]]:  # noqa: FBT001 - the only option
    """The seatings to play: as given, then (with ``both``) every bot moved
    one seat on, so the pair in seats 0+2 plays from 1+3 on the same deals."""
    return [specs, [specs[3], specs[0], specs[1], specs[2]]] if both else [specs]


def side_name(spec: str) -> str:
    return Path(spec.rsplit(":", maxsplit=1)[-1]).name


def share(part: float, whole: int) -> float:
    return part / whole if whole else 0.0


def summarize(specs: list[str], runs: list[Seating]) -> Report:
    """Results per side. Side 0 is the pair given in seats 0 and 2, side 1
    the pair in seats 1 and 3, wherever later seatings put them."""
    return {"seats": specs, "seatings": len(runs), "games": sum(len(run.games) for run in runs),
            "sides": [summarize_side(specs, side, runs) for side in (0, 1)]}


def summarize_side(specs: list[str], side: int, runs: list[Seating]) -> Report:
    stats = SeatStats()
    by_seating: list[Report] = []
    gains: list[int] = []   # the levels of each round: more than zero, or zero, if this side won it
    lost: list[int] = []
    for run in runs:
        team = (side + run.shift) % 2
        by_seating.append({"seats": [team, team + 2], "games": len(run.games), "games_won": run.games_won(team)})
        for r in run.rounds():
            (gains if r.winner_team == team else lost).append(r.level_change)
        stats.add(run.stats[team])
        stats.add(run.stats[team + 2])
    games, won = sum(row["games"] for row in by_seating), sum(row["games_won"] for row in by_seating)
    rounds = len(gains) + len(lost)
    return {
        "bots": [side_name(specs[side]), side_name(specs[side + 2])],
        "games": games, "games_won": won, "win_rate": share(won, games), "ci95": list(wilson(won, games)),
        "rounds": rounds, "rounds_won": len(gains), "round_win_rate": share(len(gains), rounds),
        "levels_per_round": share(sum(gains), rounds), "net_levels_per_round": share(sum(gains) - sum(lost), rounds),
        "decisions": stats.decisions, "rejected": stats.rejected, "slow": stats.slow,
        "decision_ms": {"p50": percentile_ms(stats.times, 50), "p99": percentile_ms(stats.times, 99),
                        "max": round(1000 * max(stats.times, default=0.0), 3)},
        "errors": stats.errors[:5],
        "by_seating": by_seating,
    }


def verdict(summary: Report, opponent: str, *, start_level: str = BAR_START_LEVEL, deadline_s: float = DEADLINE_S) -> Report:
    """READY when the bot in side 0 clears the ladder bar."""
    bot = summary["sides"][0]
    missed = {
        f"the bar is measured against {BAR_OPPONENT}, not {opponent}": opponent != BAR_OPPONENT,
        f"games started at level {start_level}; the bar is full games from {BAR_START_LEVEL}": start_level != BAR_START_LEVEL,
        f"views showed a {deadline_s:g} s deadline; the bar uses the ladder's {DEADLINE_S:g} s": deadline_s != DEADLINE_S,
        f"{bot['games']} games played; the bar needs at least {BAR_GAMES}": bot["games"] < BAR_GAMES,
        f"won {100 * bot['win_rate']:.1f}% of games; the bar is {100 * BAR_WIN_RATE:.0f}%": bot["win_rate"] < BAR_WIN_RATE,
        f"{bot['rejected']} rejected decisions; the bar is 0": bot["rejected"] > 0,
        f"{bot['slow']} slow decisions; the bar is 0": bot["slow"] > 0,
    }
    reasons = [reason for reason, is_missed in missed.items() if is_missed]
    return {"ready": not reasons, "reasons": reasons,
            "bar": {"opponent": BAR_OPPONENT, "min_games": BAR_GAMES, "min_win_rate": BAR_WIN_RATE,
                    "rejected": 0, "slow": 0, "seatings": "both, on the same deals",
                    "start_level": BAR_START_LEVEL, "deadline_s": DEADLINE_S},
            "run": {"start_level": start_level, "deadline_s": deadline_s}}


def report(run: Seating) -> str:
    """One seating's games, seat by seat."""
    rounds_won = Counter(r.winner_team for r in run.rounds())
    lines = [f"{len(run.games)} games, {rounds_won.total()} rounds", "",
             f"{'seat':<5}{'bot':<24}{'team':>5}{'games won':>11}{'rounds won':>12}{'rejected':>10}{'slow':>6}"
             f"{'avg ms':>9}{'max ms':>9}"]
    for seat, (name, st) in enumerate(zip(run.names, run.stats, strict=True)):
        team = seat % 2
        lines.append(f"{seat:<5}{name:<24}{team:>5}{run.games_won(team):>11}{rounds_won[team]:>12}{st.rejected:>10}"
                     f"{st.slow:>6}{1000 * share(sum(st.times), st.decisions):>9.1f}{1000 * max(st.times, default=0.0):>9.1f}")
    lines += [f"seat {seat} ({name}): {error}" for seat, name in enumerate(run.names) for error in run.stats[seat].errors[:3]]
    return "\n".join(lines)


def side_label(side: Report) -> str:
    return " + ".join(dict.fromkeys(side["bots"]))


def side_report(summary: Report) -> str:
    lines = [f"{'side':<28}{'games won':>17}{'95% CI':>14}{'rounds won':>19}{'levels/rd':>11}{'rejected':>10}"
             f"{'slow':>6}{'p50 ms':>9}{'p99 ms':>9}"]
    for side in summary["sides"]:
        lo, hi = side["ci95"]
        ms = side["decision_ms"]
        ci = f"{100 * lo:.1f}-{100 * hi:.1f}%"
        lines.append(
            f"{side_label(side):<28}{side['games_won']:>6}/{side['games']:<4}{100 * side['win_rate']:>5.1f}%"
            f"{ci:>14}"
            f"{side['rounds_won']:>8}/{side['rounds']:<4}{100 * side['round_win_rate']:>5.1f}%"
            f"{side['levels_per_round']:>11.3f}{side['rejected']:>10}{side['slow']:>6}"
            f"{ms['p50'] or 0:>9.2f}{ms['p99'] or 0:>9.2f}")
    if summary["seatings"] > 1:
        bot = summary["sides"][0]
        parts = [f"seats {s['seats'][0]}+{s['seats'][1]}: {s['games_won']}/{s['games']}" for s in bot["by_seating"]]
        lines.append(f"{side_label(bot)} by seating: " + ", ".join(parts))
    lines += [f"{side_label(side)}: {error}" for side in summary["sides"] for error in side["errors"][:3]]
    return "\n".join(lines)


def verdict_line(v: Report, summary: Report) -> str:
    bot = summary["sides"][0]
    if v["ready"]:
        return (f"READY: won {100 * bot['win_rate']:.1f}% of {bot['games']} games against {BAR_OPPONENT} "
                f"over both seatings (bar {100 * BAR_WIN_RATE:.0f}% of at least {BAR_GAMES}), "
                f"0 rejected, 0 slow.")
    return "NOT READY: " + "; ".join(v["reasons"]) + "."


def play_seating(specs: list[str], games: int, args: argparse.Namespace, shift: int) -> Seating:
    bots = [load_bot(s) for s in specs]
    run = Seating(shift, [side_name(s) for s in specs], [], [SeatStats() for _ in range(4)])
    for n in range(games):
        table = LocalTable(bots, run.names, seed=args.seed, game_no=n, start_level=args.start_level,
                           deadline_s=args.deadline, slow_deadline_s=DEADLINE_S if args.bot else None)
        run.games.append(table.play())
        for total, st in zip(run.stats, table.stats, strict=True):
            total.add(st)
        if args.record:
            args.record.mkdir(parents=True, exist_ok=True)
            suffix = f"-seating{shift}" if shift else ""
            rows = "".join(json.dumps(row) + "\n" for row in table.record)
            (args.record / f"game-{n}{suffix}.jsonl").write_text(rows, encoding="utf-8")
    return run


def parse(argv: list[str] | None) -> tuple[argparse.Namespace, list[str], bool, int]:
    """The options, the four bots, whether to play both seatings, and the games in each."""
    parser = argparse.ArgumentParser(description="Play four bots against each other offline.")
    parser.add_argument("--bot", help="check this bot against the ladder bar: it plays --vs in both seatings")
    parser.add_argument("--vs", default=BAR_OPPONENT, help=f"the opponent for --bot (default {BAR_OPPONENT})")
    parser.add_argument("--seats", default="",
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
        specs, both, total = [args.bot, args.vs] * 2, True, BAR_GAMES
    else:
        specs, both, total = [s.strip() for s in (args.seats or "greedy,random,greedy,random").split(",")], args.both_seatings, 1
    if len(specs) != 4:
        parser.error("--seats needs exactly four bots")
    total = total if args.games is None else args.games
    if total < 1 or (both and total % 2):
        parser.error("--games must be positive, and even when both seatings are played")
    return args, specs, both, total // 2 if both else total


def main(argv: list[str] | None = None) -> int:
    args, specs, both, games = parse(argv)
    runs = [play_seating(seating, games, args, shift) for shift, seating in enumerate(seatings(specs, both))]
    summary = summarize(specs, runs)
    if args.bot:
        summary["verdict"] = verdict(summary, args.vs, start_level=args.start_level, deadline_s=args.deadline)
    for run in runs:
        if both:
            print(f"Seating {run.shift + 1}: " + ", ".join(f"{s}={n}" for s, n in enumerate(run.names)))
        print(report(run) + "\n")
    if both:
        print(side_report(summary))
    if "verdict" in summary:
        print("\n" + verdict_line(summary["verdict"], summary))
    if args.report == "json":
        args.out.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    if "verdict" in summary:
        return 0 if summary["verdict"]["ready"] else 1
    return 1 if any(st.rejected for run in runs for st in run.stats) else 0


if __name__ == "__main__":
    sys.exit(main())
