"""Types shared by the client and bots. A view is plain JSON (see SPEC.md, "The view")."""

from __future__ import annotations

from typing import Any, Literal, TypedDict

View = dict[str, Any]
ActionType = Literal["declare", "pass", "bury", "play"]


class _ActionBase(TypedDict):
    type: ActionType


class Action(_ActionBase, total=False):
    """``{"type": "pass"}``, or ``{"type": "declare" | "bury" | "play", "cards": [...]}``."""

    cards: list[str]
