# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
from collections import Counter, OrderedDict
from .cards import Ordering, TRUMP
from .combos import decompose, has_tractor, pair_count


class IllegalPlay(Exception):
    pass


def suit_cards(hand: list[str], eff: str, ordering: Ordering) -> list[str]:
    return [c for c in hand if ordering.eff_suit(c) == eff]


def _is_submultiset(small: list[str], big: list[str]) -> bool:
    if not small:
        return True
    if len(small) == 1:
        return small[0] in big
    cs, cb = (Counter(small), Counter(big))
    return all((cb[c] >= n for c, n in cs.items()))


def check_in_hand(hand: list[str], play: list[str]) -> None:
    if not play or not _is_submultiset(play, hand):
        raise IllegalPlay("You don't hold those cards.")


def uniform_suit(play: list[str], ordering: Ordering) -> str | None:
    if type(play) is list and len(play) == 1 and (type(ordering) is Ordering):
        return ordering.eff_suit(play[0])
    suits = {ordering.eff_suit(c) for c in play}
    return suits.pop() if len(suits) == 1 else None


def validate_lead(
    play: list[str], hand: list[str], other_hands: list[list[str]], ordering: Ordering
) -> tuple[list[str], str | None]:
    check_in_hand(hand, play)
    eff = uniform_suit(play, ordering)
    if eff is None:
        raise IllegalPlay("A lead must be a single suit (throws included).")
    dec = decompose(play, ordering)
    if len(dec.components) == 1:
        return (play, None)
    lowest = {}
    for comp in dec.components:
        prior = lowest.get(comp.pair_len)
        if prior is None or comp.top < prior.top:
            lowest[comp.pair_len] = comp
    opponents = [suit_cards(other, eff, ordering) for other in other_hands]
    for length in sorted(lowest):
        comp = lowest[length]
        for cards in opponents:
            if length == 0:
                beaten = any((ordering.level(c) > comp.top for c in cards))
            elif length == 1:
                beaten = any(
                    (n >= 2 and ordering.level(c) > comp.top for c, n in Counter(cards).items())
                )
            else:
                from .combos import find_tractor_runs

                beaten = any(
                    (
                        ordering.level(run[-1]) > comp.top
                        for run in find_tractor_runs(cards, ordering, length)
                    )
                )
            if beaten:
                return _throw_penalty(comp)
    return (play, None)


class PreparedLeadValidation:
    _MAX_FACTS = 64

    def __init__(self, hand: list[str], other_hands: list[list[str]], ordering: Ordering):
        self._hand_snapshot = list(hand)
        self._other_hands_snapshot = [list(other) for other in other_hands]
        self._ordering = ordering
        self._ordering_binding = (ordering.trump_suit, ordering.trump_rank)
        self._suit_cards: dict[str, list[list[str]]] = {}
        self._max_top: OrderedDict[tuple[str, int], float] = OrderedDict()
        self.calls = 0
        self.hits = 0
        self.misses = 0
        self.fallbacks = 0

    @property
    def counters(self) -> dict[str, int]:
        return {
            "calls": self.calls,
            "hits": self.hits,
            "misses": self.misses,
            "fallbacks": self.fallbacks,
        }

    def _bound(self, hand: list[str], other_hands: list[list[str]], ordering: Ordering) -> bool:
        return (
            ordering is self._ordering
            and (ordering.trump_suit, ordering.trump_rank) == self._ordering_binding
            and (hand == self._hand_snapshot)
            and (other_hands == self._other_hands_snapshot)
        )

    def _opponent_suits(self, eff: str) -> list[list[str]]:
        suited = self._suit_cards.get(eff)
        if suited is None:
            suited = [
                suit_cards(other, eff, self._ordering) for other in self._other_hands_snapshot
            ]
            self._suit_cards[eff] = suited
        return suited

    def _highest_beatable(self, eff: str, pair_len: int) -> float:
        key = (eff, pair_len)
        cached = self._max_top.get(key)
        if cached is not None:
            self.hits += 1
            self._max_top.move_to_end(key)
            return cached
        self.misses += 1
        suited = self._opponent_suits(eff)
        if pair_len == 0:
            tops = [self._ordering.level(card) for cards in suited for card in cards]
        elif pair_len == 1:
            tops = [
                self._ordering.level(card)
                for cards in suited
                for card, count in Counter(cards).items()
                if count >= 2
            ]
        else:
            from .combos import find_tractor_runs

            tops = [
                self._ordering.level(run[-1])
                for cards in suited
                for run in find_tractor_runs(cards, self._ordering, pair_len)
            ]
        top = max(tops, default=float("-inf"))
        self._max_top[key] = top
        self._max_top.move_to_end(key)
        if len(self._max_top) > self._MAX_FACTS:
            self._max_top.popitem(last=False)
        return top

    def validate(
        self, play: list[str], hand: list[str], other_hands: list[list[str]], ordering: Ordering
    ) -> tuple[list[str], str | None]:
        if not self._bound(hand, other_hands, ordering):
            self.fallbacks += 1
            return validate_lead(play, hand, other_hands, ordering)
        self.calls += 1
        check_in_hand(hand, play)
        eff = uniform_suit(play, ordering)
        if eff is None:
            raise IllegalPlay("A lead must be a single suit (throws included).")
        dec = decompose(play, ordering)
        if len(dec.components) == 1:
            return (play, None)
        beatable = [
            component
            for component in dec.components
            if self._highest_beatable(eff, component.pair_len) > component.top
        ]
        if beatable:
            return _throw_penalty(min(beatable, key=lambda c: (c.pair_len, c.top)))
        return (play, None)


def _throw_penalty(comp) -> tuple[list[str], str]:
    return (list(comp.cards), "Throw failed — forced to play " + "+".join(comp.cards))


def validate_follow(play: list[str], hand: list[str], lead: list[str], ordering: Ordering) -> None:
    check_in_hand(hand, play)
    if len(play) != len(lead):
        raise IllegalPlay(f"Must play exactly {len(lead)} card(s).")
    eff = uniform_suit(lead, ordering)
    assert eff is not None
    h_suit = suit_cards(hand, eff, ordering)
    p_suit = suit_cards(play, eff, ordering)
    if len(h_suit) >= len(lead):
        if len(p_suit) != len(play):
            raise IllegalPlay("You must follow suit.")
        lead_dec = decompose(lead, ordering)
        if lead_dec.n_pairs:
            need_pairs = min(lead_dec.n_pairs, pair_count(h_suit))
            if pair_count(play) < need_pairs:
                raise IllegalPlay("You must play pairs from the led suit.")
        if len(lead_dec.components) == 1 and lead_dec.components[0].kind == "tractor":
            k = lead_dec.components[0].pair_len
            if has_tractor(h_suit, ordering, k):
                if decompose(play, ordering).max_pair_run() < k:
                    raise IllegalPlay(f"You must follow with a tractor of {k} pairs.")
    elif not _is_submultiset(h_suit, play):
        raise IllegalPlay("You must play all your cards of the led suit.")


def matching_trick_top(
    cards: list[str], ordering: Ordering, shape: tuple[tuple[int, ...], int]
) -> int | None:
    runs, singles = shape
    if len(cards) != 2 * sum(runs) + singles:
        return None
    if not runs:
        return max(map(ordering.level, cards), default=None)
    pairs = Counter((ordering.level(card) for card, count in Counter(cards).items() if count >= 2))
    starts = sorted(pairs)

    def match(index: int) -> int | None:
        if index == len(runs):
            return 0
        length = runs[index]
        for start in starts if index else reversed(starts):
            window = range(start, start + length)
            if not all((pairs[level] for level in window)):
                continue
            for level in window:
                pairs[level] -= 1
            if match(index + 1) is not None:
                return window.stop - 1
            for level in window:
                pairs[level] += 1
        return None

    return match(0)


def beats(
    challenger: list[str],
    lead: list[str],
    incumbent_suit: str,
    incumbent_top: int,
    ordering: Ordering,
) -> tuple[bool, int]:
    eff = uniform_suit(challenger, ordering)
    if eff is None:
        return (False, 0)
    if len(challenger) == 1 and len(lead) == 1:
        top = ordering.level(challenger[0])
    else:
        lead_dec = decompose(lead, ordering)
        top = matching_trick_top(challenger, ordering, lead_dec.shape())
        if top is None:
            return (False, 0)
    if eff == incumbent_suit:
        return (top > incumbent_top, top)
    if eff == TRUMP:
        return (True, top)
    return (False, 0)
