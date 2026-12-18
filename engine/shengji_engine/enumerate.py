# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
import copy
from collections import Counter
from dataclasses import dataclass
from typing import Iterator, Sequence
from .cards import TRUMP, Ordering
from .combos import find_tractor_runs
from .legal import IllegalPlay, suit_cards, uniform_suit, validate_follow, validate_lead
from .round import Round, Trick, TrickPlay

DEFAULT_CAP = 256
COUNT_CEILING = 2000000
SUIT_ORDER = ("S", "H", "C", "D", TRUMP)
MAX_TRACTOR = 12


@dataclass(frozen=True)
class LegalSet:
    kind: str
    actions: list[list[str]]
    count: int | None
    complete: bool

    def keys(self) -> set[tuple[str, ...]]:
        return {tuple(a) for a in self.actions}


def count_multiset_subsets(counts: Sequence[int], size: int) -> int:
    poly = [1]
    for m in counts:
        new = [0] * min(len(poly) + m, size + 1)
        for i, c in enumerate(poly):
            if c == 0:
                continue
            for k in range(m + 1):
                if i + k > size:
                    break
                new[i + k] += c
        poly = new
    return poly[size] if size < len(poly) else 0


def count_nonempty_submultisets(counts: Sequence[int]) -> int:
    total = 1
    for m in counts:
        total *= m + 1
    return total - 1


def multiset_subsets(cards: Sequence[str], size: int) -> Iterator[tuple[str, ...]]:
    cnt = Counter(cards)
    codes = sorted(cnt)
    out: list[str] = []

    def rec(i: int, left: int):
        if left == 0:
            yield tuple(out)
            return
        if i == len(codes):
            return
        for k in range(min(cnt[codes[i]], left), -1, -1):
            if k:
                out.extend([codes[i]] * k)
            yield from rec(i + 1, left - k)
            if k:
                del out[-k:]

    yield from rec(0, size)


def _lead_groups(hand: list[str], o: Ordering):
    for suit in SUIT_ORDER:
        cards = sorted(suit_cards(hand, suit, o))
        if cards:
            yield (suit, cards)


def iter_lead_actions(hand: list[str], o: Ordering) -> Iterator[tuple[str, ...]]:
    groups = list(_lead_groups(hand, o))
    seen: set[tuple[str, ...]] = set()

    def emit(key: tuple[str, ...]):
        if key not in seen:
            seen.add(key)
            yield key

    for _, cards in groups:
        for code in sorted(set(cards)):
            yield from emit((code,))
    for _, cards in groups:
        cnt = Counter(cards)
        for code in sorted(cnt):
            if cnt[code] >= 2:
                yield from emit((code, code))
    for _, cards in groups:
        for length in range(2, MAX_TRACTOR + 1):
            runs = find_tractor_runs(cards, o, length)
            if not runs:
                break
            for run in sorted((tuple(sorted(r)) for r in runs)):
                yield from emit(run)
    max_size = max((len(c) for _, c in groups), default=0)
    for size in range(2, max_size + 1):
        for _, cards in groups:
            if len(cards) < size:
                continue
            for key in multiset_subsets(cards, size):
                yield from emit(key)


def count_lead_actions(hand: list[str], o: Ordering) -> int:
    return sum(
        (
            count_nonempty_submultisets(list(Counter(cards).values()))
            for _, cards in _lead_groups(hand, o)
        )
    )


def _follow_case(hand: list[str], lead: list[str], o: Ordering):
    suit = uniform_suit(lead, o)
    assert suit is not None
    h_suit = sorted(suit_cards(hand, suit, o))
    n = len(lead)
    if len(h_suit) >= n:
        return ("in-suit", h_suit, None, n)
    off = list(hand)
    for c in h_suit:
        off.remove(c)
    return ("short" if h_suit else "void", h_suit, sorted(off), n)


def iter_follow_actions(hand: list[str], lead: list[str], o: Ordering) -> Iterator[tuple[str, ...]]:
    case, h_suit, off, n = _follow_case(hand, lead, o)
    if case == "in-suit":
        for key in multiset_subsets(h_suit, n):
            try:
                validate_follow(list(key), hand, lead, o)
            except IllegalPlay:
                continue
            yield key
    else:
        base = tuple(h_suit)
        for fill in multiset_subsets(off, n - len(base)):
            yield tuple(sorted(base + fill))


def count_follow_actions(hand: list[str], lead: list[str], o: Ordering) -> int | None:
    case, h_suit, off, n = _follow_case(hand, lead, o)
    if case == "in-suit":
        raw = count_multiset_subsets(list(Counter(h_suit).values()), n)
        if raw > COUNT_CEILING:
            return None
        return sum((1 for _ in iter_follow_actions(hand, lead, o)))
    return count_multiset_subsets(list(Counter(off).values()), n - len(h_suit))


def enumerate_legal(
    rnd: Round, seat: int, cap: int | None = DEFAULT_CAP, must_include: Sequence[Sequence[str]] = ()
) -> LegalSet:
    if rnd.phase != "play" or rnd.turn != seat or rnd.trick is None or (rnd.ordering is None):
        raise ValueError("enumerate_legal requires the acting seat in play phase")
    o = rnd.ordering
    hand = list(rnd.hands[seat])
    if not rnd.trick.plays:
        kind = "lead"
        it = iter_lead_actions(hand, o)
        count: int | None = count_lead_actions(hand, o)
    else:
        kind = "follow"
        lead = rnd.trick.plays[0].cards
        it = iter_follow_actions(hand, lead, o)
        count = count_follow_actions(hand, lead, o)
    actions: list[tuple[str, ...]] = []
    seen: set[tuple[str, ...]] = set()
    for key in it:
        if cap is not None and len(actions) >= cap:
            break
        actions.append(key)
        seen.add(tuple(sorted(key)))
    complete = count is not None and len(actions) == count
    for extra in must_include:
        key = tuple(sorted(extra))
        if not is_legal(rnd, seat, list(key)):
            raise ValueError(f"must_include action is illegal: {key}")
        if key in seen:
            continue
        if complete:
            raise ValueError(f"complete enumeration lacks a legal must_include action: {key}")
        actions.append(key)
        seen.add(key)
    return LegalSet(kind, [list(a) for a in actions], count, complete)


def resolve_lead(
    rnd: Round, seat: int, cards: Sequence[str], hands: Sequence[Sequence[str]] | None = None
) -> tuple[list[str], str | None]:
    hands = rnd.hands if hands is None else hands
    others = [list(hands[s]) for s in range(4) if s != seat]
    return validate_lead(list(cards), list(hands[seat]), others, rnd.ordering)


def forced_lead(
    rnd: Round, seat: int, cards: Sequence[str], hands: Sequence[Sequence[str]] | None = None
) -> list[str] | None:
    actual, message = resolve_lead(rnd, seat, cards, hands)
    if message is None or sorted(actual) == sorted(cards):
        return None
    return sorted(actual)


def is_legal(rnd: Round, seat: int, cards: Sequence[str]) -> bool:
    assert rnd.trick is not None and rnd.ordering is not None
    hand = rnd.hands[seat]
    try:
        if not rnd.trick.plays:
            validate_lead(list(cards), hand, [], rnd.ordering)
        else:
            validate_follow(list(cards), hand, rnd.trick.plays[0].cards, rnd.ordering)
    except IllegalPlay:
        return False
    return True


def bury_action_count(hand_before: Sequence[str], kitty_size: int = 8) -> int:
    return count_multiset_subsets(list(Counter(hand_before).values()), kitty_size)


def clone_for_probe(rnd: Round) -> Round:
    clone: Round = copy.copy(rnd)
    clone.hands = [list(h) for h in rnd.hands]
    clone.buried = list(rnd.buried)
    clone.history = list(rnd.history)
    clone.passed = set(rnd.passed)
    clone.trick = (
        None
        if rnd.trick is None
        else Trick(
            leader=rnd.trick.leader,
            plays=[TrickPlay(p.seat, list(p.cards)) for p in rnd.trick.plays],
            winner=rnd.trick.winner,
            points=rnd.trick.points,
        )
    )
    clone.message = None
    clone.__dict__.pop("_trusted_rollout", None)
    return clone


def engine_accepts(rnd: Round, seat: int, cards: Sequence[str]) -> bool:
    probe = clone_for_probe(rnd)
    try:
        probe.play(seat, list(cards))
    except IllegalPlay:
        return False
    return True


def brute_force_legal(
    rnd: Round, seat: int, *, max_size: int | None = None, sample: int | None = None, rng=None
) -> set[tuple[str, ...]]:
    assert rnd.trick is not None
    hand = list(rnd.hands[seat])
    if rnd.trick.plays:
        sizes = [len(rnd.trick.plays[0].cards)]
    else:
        top = len(hand) if max_size is None else min(max_size, len(hand))
        sizes = list(range(1, top + 1))
    candidates: list[tuple[str, ...]] = []
    for size in sizes:
        if size > len(hand):
            continue
        candidates.extend(multiset_subsets(hand, size))
    if sample is not None and len(candidates) > sample:
        assert rng is not None
        candidates = rng.sample(candidates, sample)
    return {key for key in candidates if engine_accepts(rnd, seat, key)}
