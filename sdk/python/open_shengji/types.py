"""Types shared by the client and bots, as the JSON of SPEC.md.

A decision is a union told apart by its ``type``, so checking ``decision["type"]`` tells a type checker which fields it has.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict, TypeGuard, cast, final

ActionType = Literal["declare", "pass", "bury", "play"]
Status = Literal["active", "paused", "finished", "failed"]


class _ActionBase(TypedDict):
    type: ActionType


class Action(_ActionBase, total=False):
    """``{"type": "pass"}``, or ``{"type": "declare" | "bury" | "play", "cards": [...]}``."""

    cards: list[str]


class DeclareDecision(TypedDict):
    """``deadline_ms`` is None during the deal, when no clock runs."""

    type: Literal["declare"]
    deadline_ms: int | None
    options: list[list[str]]


class BuryDecision(TypedDict):
    type: Literal["bury"]
    deadline_ms: int
    bury_count: int


class Legal(TypedDict):
    """``count`` is None if there are too many to count; ``complete`` says whether ``actions`` holds them all."""

    kind: Literal["lead", "follow"]
    actions: list[list[str]]
    count: int | None
    complete: bool


class PlayDecision(TypedDict):
    type: Literal["play"]
    deadline_ms: int
    legal: Legal


Decision = DeclareDecision | BuryDecision | PlayDecision


class SeatInfo(TypedDict):
    seat: int
    bot_id: str
    name: str
    team: int
    house: bool


class Match(TypedDict):
    round_no: int
    levels: list[str]
    games_won: list[int]


class Trump(TypedDict):
    suit: Literal["S", "H", "D", "C", "NT"]
    rank: str
    declarer: int | None


class Deal(TypedDict):
    dealt: int
    final: bool


class Declaration(TypedDict):
    seat: int
    cards: list[str]
    strength: int


class Play(TypedDict):
    seat: int
    cards: list[str]
    shape: Literal["single", "pair", "tractor", "throw"]


class Trick(TypedDict):
    leader: int
    plays: list[Play]


class FinishedTrick(Trick):
    winner: int
    points: int


class FailedThrow(TypedDict):
    id: int
    kind: Literal["failed_throw"]
    seat: int
    attempted: list[str]
    forced: list[str]
    trick: int | None


class RoundResult(TypedDict):
    attacker_points: int
    kitty_points: int
    kitty_cards: list[str]
    winner_team: int
    level_change: int
    next_banker: int
    new_levels: list[str]
    game_over: bool
    games_won: list[int]
    point_scored: bool


class Round(TypedDict):
    trump_rank: str
    banker: int | None
    trump: Trump | None
    deal: Deal
    declarations: list[Declaration]
    passed: list[int]
    turn: int | None
    hand: list[str]
    hand_counts: list[int]
    kitty: list[str] | None
    buried: list[str] | None
    trick: Trick | None
    tricks: list[FinishedTrick]
    attacker_points: int
    notice: FailedThrow | None
    last_result: RoundResult | None


class _Forfeit(TypedDict, total=False):
    forfeited: list[int]


class _Table(_Forfeit):
    spec: str
    engine: str
    game_id: str
    rev: int
    status: Status
    you: int
    seats: list[SeatInfo]
    match: Match
    phase: Literal["declare", "bury", "play", "round_end", "over"]
    round: Round
    strikes: dict[str, int]


class View(_Table):
    """What a bot is asked with: a seat view that has a decision to make."""

    decision: Decision


class SeatView(_Table):
    """What the server answers: ``decision`` is None while the seat has nothing to decide."""

    decision: Decision | None


@final
class UnseenEnd(TypedDict):
    """Stands in for the last view of a game that ended between two requests."""

    game_id: str
    status: Literal["finished"]
    decision: None


LastView = SeatView | UnseenEnd


def needs_decision(view: SeatView) -> TypeGuard[View]:
    return view["decision"] is not None


def as_object(value: object) -> dict[str, Any]:
    """``value`` if it is a JSON object, else an empty one. For text from outside, whose fields are then checked one by one."""
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}
