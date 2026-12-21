"""The offline runner plays full games with the example bots and catches bad ones."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("local_runner", ROOT / "runner" / "local.py")
assert spec is not None and spec.loader is not None
local = importlib.util.module_from_spec(spec)
sys.modules["local_runner"] = local
spec.loader.exec_module(local)


class IllegalBot:
    """Always plays its first card, legal or not, and buries too few."""

    def decide(self, view: dict[str, Any]) -> dict[str, Any]:
        kind = view["decision"]["type"]
        if kind == "declare":
            return {"type": "pass"}
        if kind == "bury":
            return {"type": "bury", "cards": view["round"]["hand"][:3]}
        return {"type": "play", "cards": view["round"]["hand"][:1]}


def test_example_bots_finish_games_with_no_rejections(capsys):
    assert local.main(["--seats", "greedy,random,greedy,random", "--games", "3", "--seed", "7"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("3 games")


def test_illegal_bot_is_rejected_and_autoplayed():
    bots = [IllegalBot(), local.load_bot("random"), local.load_bot("random"), local.load_bot("random")]
    table = local.LocalTable(bots, ["bad", "r", "r", "r"], seed=1, game_no=0, start_level="K", deadline_s=30.0)
    rounds = table.play()
    assert rounds and table.game.game_over
    assert table.stats[0].rejected > 0
    assert all(s.rejected == 0 for s in table.stats[1:])


def test_views_carry_a_deadline_only_when_a_clock_runs():
    seen: list[tuple[str, bool, Any]] = []

    class Spy:
        def decide(self, view: dict[str, Any]) -> dict[str, Any]:
            d = view["decision"]
            seen.append((d["type"], view["round"]["deal"]["final"], d["deadline_ms"]))
            return local.load_bot("random").decide(view)

    table = local.LocalTable([Spy(), Spy(), Spy(), Spy()], ["s"] * 4, seed=2, game_no=0, start_level="A",
                             deadline_s=30.0)
    table.play_round()
    assert all(ms is None for kind, final, ms in seen if kind == "declare" and not final)
    assert all(ms == 30000 for kind, final, ms in seen if kind != "declare" or final)
    assert {"declare", "bury", "play"} <= {kind for kind, _, _ in seen}


def test_record_writes_actions(tmp_path):
    assert local.main(["--seats", "random,random,random,random", "--start-level", "A", "--record",
                       str(tmp_path)]) == 0
    lines = (tmp_path / "game-0.jsonl").read_text().splitlines()
    assert any('"kind": "bury"' in line for line in lines)


EMPTY_BOT = '''
class EmptyBot:
    """Passes every declaration and answers every bury and play with {}."""

    def decide(self, view):
        return {"type": "pass"} if view["decision"]["type"] == "declare" else {}
'''


def test_malformed_answers_fail_the_cli(tmp_path, capsys):
    bot = tmp_path / "empty_bot.py"
    bot.write_text(EMPTY_BOT)
    seats = f"{bot}:EmptyBot,greedy,greedy,greedy"
    assert local.main(["--seats", seats, "--seed", "1"]) == 1
    row = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("0 "))
    rejected = int(row.split()[5])
    assert rejected > 0


class RaisingBot:
    def decide(self, view: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")


class MalformedBot:
    def decide(self, view: dict[str, Any]) -> dict[str, Any]:
        return {}


def test_every_malformed_answer_or_exception_is_rejected_exactly_once():
    for bad in (RaisingBot(), MalformedBot()):
        kinds: list[str] = []

        class Spy:
            def decide(self, view: dict[str, Any], bad: Any = bad, kinds: list[str] = kinds) -> dict[str, Any]:
                kind = view["decision"]["type"]
                if kind == "declare":
                    kind += "/final" if view["round"]["deal"]["final"] else "/deal"
                kinds.append(kind)
                return bad.decide(view)

        bots = [Spy(), local.load_bot("random"), local.load_bot("random"), local.load_bot("random")]
        table = local.LocalTable(bots, ["bad", "r", "r", "r"], seed=1, game_no=0, start_level="K", deadline_s=30.0)
        table.play()
        st = table.stats[0]
        assert {"declare/deal", "declare/final", "bury", "play"} <= set(kinds)
        assert st.decisions == len(kinds) > 0
        assert st.rejected == st.decisions
        assert len(st.errors) == st.decisions


def test_both_seatings_play_the_same_deals():
    hands: dict[int, list[tuple[int, tuple[str, ...]]]] = {0: [], 1: []}

    def spy(shift: int) -> Any:
        class Spy:
            def decide(self, view: dict[str, Any]) -> dict[str, Any]:
                if view["decision"]["type"] == "declare" and view["round"]["deal"]["final"]:
                    hands[shift].append((view["you"], tuple(view["round"]["hand"])))
                return local.load_bot("random").decide(view)
        return Spy()

    for shift in (0, 1):
        table = local.LocalTable([spy(shift) for _ in range(4)], ["s"] * 4, seed=5, game_no=3, start_level="A",
                                 deadline_s=30.0)
        table.play_round()
    assert sorted(hands[0]) == sorted(hands[1]) and len(hands[0]) >= 4
    assert local.seatings(["a", "b", "c", "d"], True) == [["a", "b", "c", "d"], ["d", "a", "b", "c"]]


def summary(won: int, games: int = 200, rejected: int = 0, slow: int = 0) -> dict[str, Any]:
    side = {"games": games, "games_won": won, "win_rate": won / games, "rejected": rejected, "slow": slow}
    return {"sides": [side]}


def test_ready_needs_55_percent_of_200_games_with_no_rejected_or_slow_decisions():
    assert local.verdict(summary(110), "greedy")["ready"]
    assert not local.verdict(summary(109), "greedy")["ready"]
    assert not local.verdict(summary(110, games=198), "greedy")["ready"]
    assert not local.verdict(summary(150, rejected=1), "greedy")["ready"]
    assert not local.verdict(summary(150, slow=1), "greedy")["ready"]
    assert local.verdict(summary(150), "random")["reasons"] == ["the bar is measured against greedy, not random"]


def test_wilson_interval():
    lo, hi = local.wilson(365, 400)
    assert round(100 * lo, 1) == 88.1 and round(100 * hi, 1) == 93.6  # the dogfood report's numbers
    assert local.wilson(0, 0) == (0.0, 1.0)


def test_bot_mode_reports_json_and_exits_1_when_not_ready(tmp_path, capsys):
    out = tmp_path / "report.json"
    rc = local.main(["--bot", "greedy", "--vs", "random", "--games", "2", "--start-level", "A",
                     "--report", "json", "--out", str(out)])
    text = capsys.readouterr().out
    assert rc == 1 and "NOT READY" in text
    data = json.loads(out.read_text())
    bot, opp = data["sides"]
    assert data["games"] == 2 and data["seatings"] == 2
    assert [s["seats"] for s in bot["by_seating"]] == [[0, 2], [1, 3]]
    assert bot["games_won"] + opp["games_won"] == 2
    assert bot["rounds_won"] + opp["rounds_won"] == bot["rounds"]
    assert {"p50", "p99", "max"} <= set(bot["decision_ms"])
    assert 0 <= bot["ci95"][0] <= bot["win_rate"] <= bot["ci95"][1] <= 1
    assert not data["verdict"]["ready"] and data["verdict"]["bar"]["min_games"] == 200


def test_bot_mode_counts_games_over_both_seatings_and_can_be_ready(monkeypatch, capsys):
    monkeypatch.setattr(local, "BAR_GAMES", 2)
    monkeypatch.setattr(local, "BAR_OPPONENT", "random")
    monkeypatch.setattr(local, "BAR_START_LEVEL", "A")
    rc = local.main(["--bot", "greedy", "--vs", "random", "--games", "2", "--start-level", "A"])
    out = capsys.readouterr().out
    assert rc == 0 and "\nREADY: won 100.0% of 2 games" in out
    assert "by seating: seats 0+2:" in out


def test_odd_games_are_refused_with_both_seatings(capsys):
    with pytest.raises(SystemExit):
        local.main(["--bot", "greedy", "--games", "3"])


def test_a_deal_declaration_slower_than_the_live_budget_is_slow(monkeypatch):
    monkeypatch.setattr(local, "DEAL_THINK_S", -1.0)
    bots = [local.load_bot("random") for _ in range(4)]
    table = local.LocalTable(bots, ["r"] * 4, seed=1, game_no=0, start_level="A", deadline_s=30.0)
    table.play_round()
    assert sum(s.slow for s in table.stats) > 0


class SlowWindowBot:
    """Greedy, except that each final-window decision takes 28 s on the
    runner's clock: under the live 30 s deadline, past the SDK's 27 s."""

    clock: ClassVar[list[float]] = [0.0]

    def __init__(self) -> None:
        self.inner = local.load_bot("greedy")

    def decide(self, view: dict[str, Any]) -> dict[str, Any]:
        decision = view["decision"]
        if decision["type"] == "declare" and decision["deadline_ms"] is not None:
            SlowWindowBot.clock[0] += 28.0
        return self.inner.decide(view)


@pytest.fixture
def slow_window(monkeypatch):
    from types import ModuleType, SimpleNamespace

    module = ModuleType("slow_window_bot")
    module.SlowWindowBot = SlowWindowBot  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "slow_window_bot", module)
    SlowWindowBot.clock[0] = 0.0
    monkeypatch.setattr(local, "time", SimpleNamespace(perf_counter=lambda: SlowWindowBot.clock[0]))
    monkeypatch.setattr(local, "BAR_GAMES", 2)
    monkeypatch.setattr(local, "BAR_OPPONENT", "random")
    monkeypatch.setattr(local, "BAR_START_LEVEL", "A", raising=False)
    return "slow_window_bot:SlowWindowBot"


@pytest.mark.parametrize("deadline", [None, "60"])
def test_a_longer_local_deadline_cannot_certify_a_decision_live_play_cuts_off(slow_window, tmp_path, capsys,
                                                                             deadline):
    out = tmp_path / "report.json"
    args = ["--bot", slow_window, "--vs", "random", "--games", "2", "--start-level", "A",
            "--report", "json", "--out", str(out)]
    rc = local.main(args + (["--deadline", deadline] if deadline else []))
    text = capsys.readouterr().out
    data = json.loads(out.read_text())
    assert rc == 1 and "NOT READY" in text
    assert data["sides"][0]["slow"] >= 2 and not data["verdict"]["ready"]
    assert any("slow decisions" in r for r in data["verdict"]["reasons"])
    assert data["verdict"]["run"]["deadline_s"] == float(deadline or 30)
    if deadline:
        assert any("60 s deadline" in r for r in data["verdict"]["reasons"])


def test_custom_deadlines_still_time_exploratory_seat_runs(slow_window, capsys):
    seats = f"{slow_window},random,{slow_window},random"
    assert local.main(["--seats", seats, "--games", "1", "--start-level", "A", "--deadline", "60"]) == 0
    text = capsys.readouterr().out
    bot_row = next(line for line in text.splitlines() if line.startswith("0 "))
    assert bot_row.split()[-3] == "0"  # the slow column: 28 s fits a 60 s deadline


def test_a_custom_start_level_is_never_ready(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(local, "BAR_GAMES", 2)
    monkeypatch.setattr(local, "BAR_OPPONENT", "random")
    out = tmp_path / "report.json"
    rc = local.main(["--bot", "greedy", "--vs", "random", "--games", "2", "--start-level", "A",
                     "--report", "json", "--out", str(out)])
    data = json.loads(out.read_text())
    assert rc == 1 and data["sides"][0]["games_won"] == 2
    assert data["verdict"]["reasons"] == ["games started at level A; the bar is full games from 2"]
    assert data["verdict"]["run"]["start_level"] == "A" and data["verdict"]["bar"]["start_level"] == "2"
    assert "NOT READY: games started at level A" in capsys.readouterr().out
