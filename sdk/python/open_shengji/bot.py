"""The bot interface and the safe fallback moves the SDK plays for it."""

from __future__ import annotations

from typing import Protocol

from .types import Action, View

POINTS = {"5": 5, "10": 10, "K": 10}


class Bot(Protocol):
    """Anything with ``decide``. It is called with a view whose ``decision``
    is not None, and returns one action (see SPEC.md, "Actions").

    During the deal it is called after each dealt card for as long as the
    seat holds a declaration it could make; return ``{"type": "pass"}`` to
    stay silent. ``decide`` should return well inside
    ``decision["deadline_ms"]``: the SDK plays a fallback move when it does
    not.
    """

    def decide(self, view: View) -> Action: ...


def card_points(code: str) -> int:
    return POINTS.get(code[1:], 0) if code not in ("LJ", "BJ") else 0


def fallback(view: View) -> Action:
    """A legal move needing no thought: pass a declaration, bury eight
    cards from the front of the sorted hand keeping points back, and make
    the first listed legal play."""
    decision = view["decision"]
    kind = decision["type"]
    if kind == "declare":
        return {"type": "pass"}
    if kind == "bury":
        hand = view["round"]["hand"]
        ranked = sorted(range(len(hand)), key=lambda i: (card_points(hand[i]) > 0, i))
        return {"type": "bury", "cards": [hand[i] for i in ranked[: decision["bury_count"]]]}
    return {"type": "play", "cards": list(decision["legal"]["actions"][0])}
