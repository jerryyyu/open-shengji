# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
import random
from collections import Counter
from dataclasses import dataclass, field
from .cards import BJ, LJ, Ordering, card_rank, card_suit, is_joker, make_deck, total_points
from .combos import decompose
from .legal import IllegalPlay, beats, check_in_hand, uniform_suit, validate_follow, validate_lead

KITTY_SIZE = 8
HAND_SIZE = 25
KITTY_MULTIPLIER = 2


@dataclass
class TrickPlay:
    seat: int
    cards: list[str]


@dataclass
class Trick:
    leader: int
    plays: list[TrickPlay] = field(default_factory=list)
    winner: int | None = None
    points: int = 0
    incumbent: object = field(default=None, compare=False, repr=False)
    running_points: object = field(default=None, compare=False, repr=False)


class Round:
    def __init__(self, trump_rank: str, banker: int | None, rng: random.Random | None = None):
        rng = rng or random.Random()
        self.deck = make_deck()
        rng.shuffle(self.deck)
        self.hands: list[list[str]] = [[] for _ in range(4)]
        self.kitty: list[str] = self.deck[4 * HAND_SIZE :]
        self._deal_pos = 0
        self.trump_rank = trump_rank
        self.banker = banker
        self.first_round = banker is None
        self.phase = "deal"
        self.turn: int | None = None
        self.declarations: list[dict] = []
        self.declaration: dict | None = None
        self.passed: set[int] = set()
        self.ordering: Ordering | None = None
        self.trump_suit: str | None | str = None
        self.trump_is_nt = False
        self.buried: list[str] = []
        self.trick: Trick | None = None
        self.last_trick: Trick | None = None
        self.history: list[Trick] = []
        self.attacker_points = 0
        self.kitty_bonus = 0
        self.last_trick_winner: int | None = None
        self.message: str | None = None
        self.notice: dict | None = None
        self._notice_plays_left = 0
        self._notice_seq = 0

    def is_attacker(self, seat: int) -> bool:
        assert self.banker is not None
        return seat % 2 != self.banker % 2

    def deal_next(self) -> tuple[int, int, str]:
        assert self.phase == "deal"
        idx = self._deal_pos
        seat = idx % 4
        code = self.deck[idx]
        self.hands[seat].append(code)
        self._deal_pos += 1
        if self._deal_pos == 4 * HAND_SIZE:
            self.phase = "declare"
        return (seat, idx, code)

    def _declaration_strength(self, cards: list[str]) -> int | None:
        c = Counter(cards)
        if len(cards) == 1 and card_rank(cards[0]) == self.trump_rank:
            return 1
        if len(cards) == 2 and len(c) == 1:
            code = cards[0]
            if card_rank(code) == self.trump_rank:
                return 2
            if code == LJ:
                return 3
            if code == BJ:
                return 4
        return None

    def declare_options(self, seat: int) -> list[list[str]]:
        if self.phase not in ("deal", "declare"):
            return []
        current = self.declaration["strength"] if self.declaration else 0
        hand = Counter(self.hands[seat])
        options: list[list[str]] = []
        for code, n in sorted(hand.items()):
            if card_rank(code) == self.trump_rank:
                if current < 1:
                    options.append([code])
                if n >= 2 and current < 2:
                    options.append([code, code])
            if code == LJ and n >= 2 and (current < 3):
                options.append([code, code])
            if code == BJ and n >= 2 and (current < 4):
                options.append([code, code])
        return options

    def declare(self, seat: int, cards: list[str]) -> None:
        if self.phase not in ("deal", "declare"):
            raise IllegalPlay("Declarations are closed.")
        check_in_hand(self.hands[seat], cards)
        strength = self._declaration_strength(cards)
        current = self.declaration["strength"] if self.declaration else 0
        if strength is None or strength <= current:
            raise IllegalPlay("Not a valid (stronger) declaration.")
        previous = getattr(self, "declarations", None)
        if previous is None:
            previous = [self.declaration] if self.declaration else []
        self.declaration = {"seat": seat, "cards": list(cards), "strength": strength}
        self.declarations = [*previous, self.declaration]
        self.passed.clear()
        nt = is_joker(cards[0])
        label = "NT" if nt else f"{card_suit(cards[0])}{self.trump_rank}"
        self.message = f"Seat {seat} declared {label}" + (" (pair)" if len(cards) == 2 else "")

    def pass_declare(self, seat: int) -> None:
        if self.phase != "declare":
            raise IllegalPlay("Nothing to pass on.")
        self.passed.add(seat)

    def finalize_declare(self) -> None:
        assert self.phase == "declare"
        if self.declaration:
            code = self.declaration["cards"][0]
            self.trump_is_nt = is_joker(code)
            self.trump_suit = None if self.trump_is_nt else card_suit(code)
            if self.banker is None:
                self.banker = self.declaration["seat"]
        else:
            flipped = next((c for c in self.kitty if not is_joker(c)), None)
            self.trump_suit = card_suit(flipped) if flipped else None
            self.trump_is_nt = flipped is None
            if self.banker is None:
                self.banker = 0
            self.message = "No declaration — trump flipped from the kitty: " + (
                self.trump_suit or "NT"
            )
        self.ordering = Ordering(self.trump_suit, self.trump_rank)
        self.hands[self.banker].extend(self.kitty)
        self.phase = "bury"
        self.turn = self.banker

    def bury(self, seat: int, cards: list[str]) -> None:
        self._require(seat, "bury")
        if len(cards) != KITTY_SIZE:
            raise IllegalPlay(f"Bury exactly {KITTY_SIZE} cards.")
        check_in_hand(self.hands[seat], cards)
        self._remove(seat, cards)
        self.buried = list(cards)
        self.phase = "play"
        self.trick = Trick(leader=seat)
        self.turn = seat

    NOTICE_PLAYS = 8

    def _set_notice(self, seat: int, attempted: list[str], forced: list[str]) -> None:
        if getattr(self, "_trusted_rollout", False):
            return
        self._notice_seq += 1
        self.notice = {
            "id": self._notice_seq,
            "kind": "failed_throw",
            "seat": seat,
            "attempted": attempted,
            "forced": forced,
        }
        self._notice_plays_left = self.NOTICE_PLAYS

    def _age_notice(self) -> None:
        if self.notice is None:
            return
        self._notice_plays_left -= 1
        if self._notice_plays_left <= 0:
            self.notice = None

    def play(self, seat: int, cards: list[str]) -> None:
        self._require(seat, "play")
        assert self.trick is not None and self.ordering is not None
        self.message = None
        pending_notice = None
        if not self.trick.plays:
            others = [self.hands[s] for s in range(4) if s != seat]
            attempted = list(cards)
            cards, msg = validate_lead(cards, self.hands[seat], others, self.ordering)
            self.message = msg
            if msg is not None and list(cards) != attempted:
                pending_notice = (seat, attempted, list(cards))
        elif not getattr(self, "_trusted_rollout", False):
            lead = self.trick.plays[0].cards
            validate_follow(cards, self.hands[seat], lead, self.ordering)
        self._remove(seat, cards)
        self._age_notice()
        if pending_notice is not None:
            self._set_notice(*pending_notice)
        self.trick.plays.append(TrickPlay(seat, list(cards)))
        if getattr(self, "_trusted_rollout", False):
            played = self.trick.plays[-1].cards
            _pts = total_points(played)
            if len(self.trick.plays) == 1:
                self.trick.running_points = _pts
                _suit = uniform_suit(played, self.ordering)
                if _suit is not None:
                    self.trick.incumbent = (
                        seat,
                        _suit,
                        decompose(played, self.ordering).top_level(),
                    )
            else:
                if self.trick.running_points is not None:
                    self.trick.running_points += _pts
                if self.trick.incumbent is not None:
                    _w, _s, _t = self.trick.incumbent
                    _won, _top = beats(played, self.trick.plays[0].cards, _s, _t, self.ordering)
                    if _won:
                        self.trick.incumbent = (seat, self.ordering.eff_suit(played[0]), _top)
        if len(self.trick.plays) == 4:
            self._resolve_trick()
        else:
            self.turn = (seat + 1) % 4

    def _resolve_trick(self) -> None:
        assert self.trick and self.ordering
        if getattr(self, "_trusted_rollout", False) and self.trick.incumbent is not None:
            winner = self.trick.incumbent[0]
        else:
            lead = self.trick.plays[0].cards
            inc_suit = uniform_suit(lead, self.ordering)
            assert inc_suit is not None
            inc_top = decompose(lead, self.ordering).top_level()
            winner = self.trick.plays[0].seat
            for tp in self.trick.plays[1:]:
                won, top = beats(tp.cards, lead, inc_suit, inc_top, self.ordering)
                if won:
                    winner, inc_top = (tp.seat, top)
                    inc_suit = self.ordering.eff_suit(tp.cards[0])
        pts = (
            self.trick.running_points
            if getattr(self, "_trusted_rollout", False) and self.trick.running_points is not None
            else total_points((c for tp in self.trick.plays for c in tp.cards))
        )
        self.trick.winner, self.trick.points = (winner, pts)
        if self.is_attacker(winner):
            self.attacker_points += pts
        self.last_trick = self.trick
        self.history.append(self.trick)
        if not any(self.hands):
            self.last_trick_winner = winner
            if self.is_attacker(winner):
                mult = KITTY_MULTIPLIER * len(self.trick.plays[0].cards)
                self.kitty_bonus = total_points(self.buried) * mult
                self.attacker_points += self.kitty_bonus
            self.phase = "round_end"
            self.turn = None
            self.trick = None
        else:
            self.trick = Trick(leader=winner)
            self.turn = winner

    def _require(self, seat: int, phase: str) -> None:
        if self.phase != phase:
            raise IllegalPlay(f"Not in {phase} phase.")
        if self.turn != seat:
            raise IllegalPlay("Not your turn.")

    def _remove(self, seat: int, cards: list[str]) -> None:
        hand = self.hands[seat]
        for c in cards:
            hand.remove(c)

    def sorted_hand(self, seat: int) -> list[str]:
        if self.ordering:
            return sorted(self.hands[seat], key=self.ordering.sort_key)
        from .cards import natural_sort_key

        return sorted(self.hands[seat], key=natural_sort_key)


def actual_play_after(rnd, seat: int, prev_last) -> list[str]:
    if rnd.trick and rnd.trick.plays:
        for p in reversed(rnd.trick.plays):
            if p.seat == seat:
                return list(p.cards)
    if rnd.last_trick is not None and rnd.last_trick is not prev_last:
        for p in rnd.last_trick.plays:
            if p.seat == seat:
                return list(p.cards)
    if rnd.last_trick is not None:
        for p in rnd.last_trick.plays:
            if p.seat == seat:
                return list(p.cards)
    return []
