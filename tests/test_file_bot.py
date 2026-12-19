"""File bots can inspect their own annotations without replacing other modules."""

from __future__ import annotations

import sys
from typing import get_type_hints

import pytest

from runner.local import load_bot


def test_file_bot_has_its_own_module_per_seat(tmp_path):
    path = tmp_path / "random.py"
    path.write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "class Choice: pass\n"
        "@dataclass\n"
        "class Bot:\n"
        "    choice: Choice = Choice()\n"
    )
    original = sys.modules["random"]
    a, b = (load_bot(f"{path}:Bot") for _ in range(2))
    assert type(a.choice) is not type(b.choice)
    for bot in (a, b):
        assert get_type_hints(type(bot))["choice"] is type(bot.choice)
    assert sys.modules["random"] is original


def test_failed_file_load_does_not_leave_a_partial_module(tmp_path):
    path = tmp_path / "unfinished.py"
    path.write_text("raise RuntimeError(__name__)\n")
    with pytest.raises(RuntimeError) as error:
        load_bot(f"{path}:Bot")
    assert str(error.value) not in sys.modules
