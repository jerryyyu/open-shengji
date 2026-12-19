# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal
from .cards import Ordering, make_deck, points
from .enumerate import enumerate_legal
from .round import HAND_SIZE, KITTY_SIZE, Round

LEGAL_CAP = 256
CARD_CODES = frozenset(make_deck())
DECK_COUNTS = Counter(make_deck())
ActionType = Literal["declare", "pass", "bury", "play"]
DecisionType = Literal["declare", "bury", "play"]
ACTION_TYPES: tuple[ActionType, ...] = ("declare", "pass", "bury", "play")
MAX_CARDS = HAND_SIZE + KITTY_SIZE
MAX_DECLARE = 2


class BadAction(ValueError):
    pass


@dataclass(frozen=True)
class Action:
    type: ActionType
    cards: tuple[str, ...] = ()


def _cards(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise BadAction("cards must be a list of card codes")
    if not 0 < len(value) <= MAX_CARDS:
        raise BadAction(f"cards must hold 1 to {MAX_CARDS} codes")
    out: list[str] = []
    for code in value:
        if not isinstance(code, str) or code not in CARD_CODES:
            raise BadAction(f"unknown card code: {code!r}")
        out.append(code)
    over = [c for c, n in Counter(out).items() if n > DECK_COUNTS[c]]
    if over:
        raise BadAction(f"more copies than the deck holds: {sorted(over)}")
    return tuple(out)


def decode(action: object) -> Action:
    if not isinstance(action, dict):
        raise BadAction("action must be an object")
    kind = action.get("type")
    if kind not in ACTION_TYPES:
        raise BadAction(f"type must be one of {', '.join(ACTION_TYPES)}")
    allowed = {"type"} if kind == "pass" else {"type", "cards"}
    extra = sorted((str(k) for k in action if k not in allowed))
    if extra:
        raise BadAction(f"unexpected keys: {extra}")
    if kind == "pass":
        return Action("pass")
    cards = _cards(action.get("cards"))
    if kind == "bury" and len(cards) != KITTY_SIZE:
        raise BadAction(f"bury takes exactly {KITTY_SIZE} cards")
    if kind == "declare" and len(cards) > MAX_DECLARE:
        raise BadAction("declare takes one or two cards")
    return Action(kind, cards)


def legal_block(rnd: Round, seat: int) -> dict[str, Any]:
    legal = enumerate_legal(rnd, seat, cap=LEGAL_CAP)
    return {
        "kind": legal.kind,
        "actions": legal.actions,
        "count": legal.count,
        "complete": legal.complete,
    }


def _strength(ordering: Ordering, code: str) -> tuple[bool, int, str]:
    return (ordering.is_trump(code), ordering.level(code), code)


def autoplay(rnd: Round, seat: int, decision: DecisionType) -> Action:
    if decision == "declare":
        return Action("pass")
    ordering = rnd.ordering
    assert ordering is not None
    if decision == "bury":
        ranked = sorted(rnd.hands[seat], key=lambda c: (points(c) > 0, *_strength(ordering, c)))
        return Action("bury", tuple(ranked[:KITTY_SIZE]))
    actions = enumerate_legal(rnd, seat, cap=LEGAL_CAP).actions

    def low(action: list[str]) -> tuple[int, list[tuple[bool, int, str]]]:
        return (len(action), sorted((_strength(ordering, c) for c in action), reverse=True))

    return Action("play", tuple(min(actions, key=low)))
