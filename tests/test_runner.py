"""The offline runner plays full games with the example bots and catches bad ones."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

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
