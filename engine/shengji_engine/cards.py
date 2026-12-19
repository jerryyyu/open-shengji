# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations

RANKS = ["2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K", "A"]
SUITS = "SHDC"
LJ = "LJ"
BJ = "BJ"
JOKERS = (LJ, BJ)
TRUMP = "T"


def make_deck() -> list[str]:
    one = [s + r for s in SUITS for r in RANKS] + [LJ, BJ]
    return one * 2


def is_joker(code: str) -> bool:
    return code in JOKERS


def card_suit(code: str) -> str | None:
    return None if is_joker(code) else code[0]


def card_rank(code: str) -> str | None:
    return None if is_joker(code) else code[1:]


def points(code: str) -> int:
    r = card_rank(code)
    if r == "5":
        return 5
    if r in ("10", "K"):
        return 10
    return 0


def total_points(codes) -> int:
    return sum((points(c) for c in codes))


class Ordering:
    def __init__(self, trump_suit: str | None, trump_rank: str):
        self.trump_suit = trump_suit
        self.trump_rank = trump_rank
        self.plain_ranks = [r for r in RANKS if r != trump_rank]
        self._plain_level = {r: i for i, r in enumerate(self.plain_ranks)}
        self._n_plain_trump = len(self.plain_ranks) if trump_suit else 0
        self._eff: dict[str, str] = {}
        self._lvl: dict[str, int] = {}
        suit_order = {"S": 0, "H": 1, "C": 2, "D": 3, TRUMP: 4}
        self._key: dict[str, tuple[int, int, str]] = {}
        for code in sorted(set(make_deck())):
            eff = TRUMP if self._compute_is_trump(code) else code[0]
            lvl = self._compute_level(code)
            self._eff[code] = eff
            self._lvl[code] = lvl
            self._key[code] = (suit_order[eff], lvl, code)

    def _compute_is_trump(self, code: str) -> bool:
        if is_joker(code):
            return True
        if card_rank(code) == self.trump_rank:
            return True
        return self.trump_suit is not None and code[0] == self.trump_suit

    def _compute_level(self, code: str) -> int:
        if not self._compute_is_trump(code):
            return self._plain_level[card_rank(code)]
        base = self._n_plain_trump
        if code == BJ:
            return base + 3 if self.trump_suit else base + 2
        if code == LJ:
            return base + 2 if self.trump_suit else base + 1
        if card_rank(code) == self.trump_rank:
            if self.trump_suit is None:
                return base
            return base + 1 if code[0] == self.trump_suit else base
        return self._plain_level[card_rank(code)]

    def is_trump(self, code: str) -> bool:
        return self._eff[code] == TRUMP

    def eff_suit(self, code: str) -> str:
        return self._eff[code]

    def level(self, code: str) -> int:
        return self._lvl[code]

    def sort_key(self, code: str) -> tuple[int, int, str]:
        return self._key[code]


def natural_sort_key(code: str) -> tuple[int, int]:
    if code == BJ:
        return (4, 1)
    if code == LJ:
        return (4, 0)
    return ({"S": 0, "H": 1, "C": 2, "D": 3}[code[0]], RANKS.index(code[1:]))
