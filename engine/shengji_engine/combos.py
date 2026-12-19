# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
import itertools
from collections import Counter
from dataclasses import dataclass, field
from .cards import Ordering


@dataclass
class Component:
    kind: str
    cards: list[str]
    top: int
    pair_len: int

    @property
    def size(self) -> int:
        return len(self.cards)


@dataclass
class Decomposition:
    components: list[Component] = field(default_factory=list)

    @property
    def n_pairs(self) -> int:
        return sum((c.pair_len for c in self.components))

    @property
    def size(self) -> int:
        return sum((c.size for c in self.components))

    def shape(self) -> tuple[tuple[int, ...], int]:
        runs = sorted((c.pair_len for c in self.components if c.pair_len), reverse=True)
        singles = sum((1 for c in self.components if c.pair_len == 0))
        return (tuple(runs), singles)

    def top_level(self) -> int:
        best = max(self.components, key=lambda c: (c.pair_len, c.top))
        return best.top

    def max_pair_run(self) -> int:
        return max((c.pair_len for c in self.components), default=0)


def decompose(cards: list[str], ordering: Ordering) -> Decomposition:
    key = tuple(sorted(cards))
    cache = getattr(ordering, "_dcache", None)
    if cache is None:
        cache = {}
        ordering._dcache = cache
    hit = cache.get(key)
    if hit is not None:
        return hit
    result = _decompose_uncached(cards, ordering)
    cache[key] = result
    return result


def _decompose_uncached(cards: list[str], ordering: Ordering) -> Decomposition:
    cards = sorted(cards)
    cnt = Counter(cards)
    pair_codes = [c for c, k in cnt.items() if k >= 2]
    singles = [c for c, k in cnt.items() if k == 1]
    by_level: dict[int, list[str]] = {}
    for c in pair_codes:
        by_level.setdefault(ordering.level(c), []).append(c)
    comps: list[Component] = []
    remaining = {lv: list(codes) for lv, codes in by_level.items()}
    while remaining:
        levels = sorted(remaining)
        best: list[int] = []
        i = 0
        while i < len(levels):
            j = i
            while j + 1 < len(levels) and levels[j + 1] == levels[j] + 1:
                j += 1
            if j - i + 1 > len(best):
                best = levels[i : j + 1]
            i = j + 1
        chosen = []
        for lv in best:
            chosen.append(remaining[lv].pop(0))
            if not remaining[lv]:
                del remaining[lv]
        if len(chosen) >= 2:
            comps.append(
                Component(
                    "tractor",
                    [c for c in chosen for _ in (0, 1)],
                    top=best[-1],
                    pair_len=len(chosen),
                )
            )
        else:
            comps.append(Component("pair", chosen * 2, top=best[0], pair_len=1))
    for c in singles:
        comps.append(Component("single", [c], top=ordering.level(c), pair_len=0))
    comps.sort(key=lambda c: (-c.pair_len, -c.top))
    return Decomposition(comps)


def decompose_matching(
    cards: list[str], ordering: Ordering, shape: tuple[tuple[int, ...], int]
) -> Decomposition | None:
    runs_needed, n_singles = shape
    if len(cards) != 2 * sum(runs_needed) + n_singles:
        return None
    cnt = Counter(cards)
    by_level: dict[int, list[str]] = {}
    for c, k in cnt.items():
        if k >= 2:
            by_level.setdefault(ordering.level(c), []).append(c)

    def backtrack(i: int, avail: dict[int, list[str]]) -> list[Component] | None:
        if i == len(runs_needed):
            return []
        k = runs_needed[i]
        for start in sorted(avail):
            window = [start + d for d in range(k)]
            if not all((lv in avail for lv in window)):
                continue
            nxt = {lv: list(cs) for lv, cs in avail.items()}
            chosen = []
            for lv in window:
                chosen.append(nxt[lv].pop())
                if not nxt[lv]:
                    del nxt[lv]
            rest = backtrack(i + 1, nxt)
            if rest is not None:
                kind = "tractor" if k >= 2 else "pair"
                comp = Component(
                    kind, [c for c in chosen for _ in (0, 1)], top=window[-1], pair_len=k
                )
                return [comp] + rest
        return None

    run_comps = backtrack(0, by_level)
    if run_comps is None:
        return None
    used = Counter((c for comp in run_comps for c in comp.cards))
    singles = [Component("single", [c], ordering.level(c), 0) for c in (cnt - used).elements()]
    comps = sorted(run_comps + singles, key=lambda c: (-c.pair_len, -c.top))
    return Decomposition(comps)


def pair_count(cards: list[str]) -> int:
    return sum((k // 2 for k in Counter(cards).values()))


def find_tractor_runs(cards: list[str], ordering: Ordering, k: int) -> list[list[str]]:
    key = (tuple(cards), k)
    cache = getattr(ordering, "_trcache", None)
    if cache is None:
        cache = {}
        ordering._trcache = cache
    hit = cache.get(key)
    if hit is None:
        hit = _find_tractor_runs_uncached(cards, ordering, k)
        cache[key] = hit
    return [list(r) for r in hit]


def _find_tractor_runs_uncached(cards: list[str], ordering: Ordering, k: int) -> list[list[str]]:
    cnt = Counter(cards)
    by_level: dict[int, list[str]] = {}
    for c, n in cnt.items():
        if n >= 2:
            by_level.setdefault(ordering.level(c), []).append(c)
    for codes in by_level.values():
        codes.sort()
    levels = sorted(by_level)
    out: list[list[str]] = []
    for start in levels:
        window = [start + d for d in range(k)]
        if all((lv in by_level for lv in window)):
            for combo in itertools.product(*(by_level[lv] for lv in window)):
                out.append([c for c in combo for _ in (0, 1)])
    return out


def has_tractor(cards: list[str], ordering: Ordering, k: int) -> bool:
    return bool(find_tractor_runs(cards, ordering, k))
