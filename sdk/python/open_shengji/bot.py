"""The bot interface and the safe fallback moves the SDK plays for it."""

from __future__ import annotations

from typing import Protocol

from .types import Action, View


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


def fallback(view: View) -> Action:
    """A legal move needing no thought: pass a declaration, bury eight
    cards from the front of the sorted hand keeping points back, and make
    the first listed legal play."""
    decision = view["decision"]
    if decision["type"] == "declare":
        return {"type": "pass"}
    if decision["type"] == "bury":
        points_last = sorted(view["round"]["hand"], key=lambda card: card[1:] in ("5", "10", "K"))
        return {"type": "bury", "cards": points_last[: decision["bury_count"]]}
    return {"type": "play", "cards": list(decision["legal"]["actions"][0])}
