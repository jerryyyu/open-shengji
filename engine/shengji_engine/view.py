# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol
from .actions import legal_block
from .game import Game
from .round import HAND_SIZE, KITTY_SIZE, Round
from .table_view import round_core, trick_json

SPEC_VERSION = "0.1"
DEAL_CARDS = 4 * HAND_SIZE
PHASES = {
    "deal": "declare",
    "declare": "declare",
    "bury": "bury",
    "play": "play",
    "round_end": "round_end",
    "game_over": "over",
}


@dataclass(frozen=True)
class LadderSeat:
    bot_id: str
    name: str
    house: bool


@dataclass(frozen=True)
class Strikes:
    in_row: int = 0
    match: int = 0
    limit_in_row: int = 3


class TableLike(Protocol):
    @property
    def game_id(self) -> str: ...

    @property
    def rev(self) -> int: ...

    @property
    def status(self) -> str: ...

    @property
    def engine(self) -> str: ...

    @property
    def game(self) -> Game: ...

    @property
    def seats(self) -> Sequence[LadderSeat]: ...

    def deadline_ms(self, seat: int) -> int | None: ...

    def strikes(self, seat: int) -> Strikes: ...


def _dealt(rnd: Round) -> int:
    if rnd.phase == "deal":
        return sum((len(h) for h in rnd.hands))
    return DEAL_CARDS


def _sort_codes(rnd: Round, codes: list[str]) -> list[str]:
    ordering = rnd.ordering
    assert ordering is not None
    return sorted(codes, key=ordering.sort_key)


def _notice(rnd: Round, notice: dict[str, Any] | None) -> dict[str, Any] | None:
    if notice is None or notice.get("kind") != "failed_throw":
        return notice
    return {**notice, "trick": throw_trick_index(rnd, notice["seat"], notice["forced"])}


def _round_block(rnd: Round, seat: int, core: dict[str, Any]) -> dict[str, Any]:
    banker = rnd.banker == seat
    return {
        "trump_rank": rnd.trump_rank,
        "banker": core["banker"],
        "trump": core["trump"],
        "deal": {"dealt": _dealt(rnd), "final": rnd.phase == "declare"},
        "declarations": [
            {"seat": d["seat"], "cards": list(d["cards"]), "strength": d["strength"]}
            for d in rnd.declarations
        ],
        "passed": core["passed"],
        "turn": core["turn"],
        "hand": core["hand"],
        "hand_counts": [len(h) for h in rnd.hands],
        "kitty": _sort_codes(rnd, rnd.kitty) if banker and rnd.phase == "bury" else None,
        "buried": _sort_codes(rnd, rnd.buried)
        if banker and rnd.phase in ("play", "round_end")
        else None,
        "trick": core["trick"],
        "tricks": [trick_json(t, rnd.ordering) for t in rnd.history],
        "attacker_points": core["attacker_points"],
        "notice": _notice(rnd, core["notice"]),
        "last_result": core["round_result"],
    }


def _decision(
    table: TableLike, rnd: Round, seat: int, *, options: list[list[str]]
) -> dict[str, Any] | None:
    phase = rnd.phase
    final_turn = phase == "declare" and seat not in rnd.passed and (rnd.turn in (None, seat))
    if phase == "deal" and options or final_turn:
        return {"type": "declare", "deadline_ms": table.deadline_ms(seat), "options": options}
    if phase == "bury" and rnd.banker == seat:
        return {"type": "bury", "deadline_ms": table.deadline_ms(seat), "bury_count": KITTY_SIZE}
    if phase == "play" and rnd.turn == seat:
        return {
            "type": "play",
            "deadline_ms": table.deadline_ms(seat),
            "legal": legal_block(rnd, seat),
        }
    return None


def seat_view(table: TableLike, seat: int, *, can_act: bool = True) -> dict[str, Any]:
    game = table.game
    rnd = game.round
    assert rnd is not None
    core = round_core(game, rnd, seat)
    over = game.game_over
    return {
        "spec": SPEC_VERSION,
        "game_id": table.game_id,
        "rev": table.rev,
        "status": table.status,
        "engine": table.engine,
        "you": seat,
        "seats": [
            {
                "seat": s,
                "bot_id": info.bot_id,
                "name": info.name,
                "team": s % 2,
                "house": info.house,
            }
            for s, info in enumerate(table.seats)
        ],
        "match": {
            "round_no": game.round_no,
            "levels": core["levels"],
            "games_won": core["games_won"],
        },
        "phase": PHASES[core["phase"]],
        "round": _round_block(rnd, seat, core),
        "decision": None
        if over or not can_act
        else _decision(table, rnd, seat, options=core["declare_options"]),
        "strikes": asdict(table.strikes(seat)),
    }


def _lead_matches(trick, seat: int, forced) -> bool:
    if trick is None or not trick.plays:
        return False
    lead = trick.plays[0]
    return lead.seat == seat and Counter(lead.cards) == Counter(forced)


def throw_trick_index(rnd: Round, seat: int, forced) -> int | None:
    age = rnd.NOTICE_PLAYS - rnd._notice_plays_left
    if not 0 <= age < rnd.NOTICE_PLAYS:
        return None
    committed = 4 * len(rnd.history) + (len(rnd.trick.plays) if rnd.trick else 0)
    index, position = divmod(committed - 1 - age, 4)
    if index < 0 or position != 0:
        return None
    trick = rnd.trick if index == len(rnd.history) else rnd.history[index]
    return index if _lead_matches(trick, seat, forced) else None
