"""A simple greedy bot that uses the rules engine to judge its plays.

- Declares a suit once it holds plenty of that suit.
- Buries its shortest plain suits, keeping points and high cards.
- Leads its strongest plain-suit pair or tractor, or an ace, and otherwise
  something low.
- When following: gives points to a partner who is winning, wins the trick
  as cheaply as it can, and otherwise throws away its least useful cards.

Play on the ladder:
    python examples/greedy_bot.py --register "My Greedy Bot"
    OPEN_SHENGJI_KEY=osj_... python examples/greedy_bot.py --games 1

Play offline:
    python runner/local.py --seats greedy,random,greedy,random
"""

from __future__ import annotations

import sys
from collections import Counter
from typing import Any

from open_shengji import Action, View
from open_shengji.cli import main
from shengji_engine.cards import JOKERS, TRUMP, Ordering, card_rank, points, total_points
from shengji_engine.combos import decompose
from shengji_engine.legal import beats, uniform_suit

# share of the hand a suit needs before the bot declares it
DECLARE_SHARE_DEAL = 0.4
DECLARE_SHARE_FINAL = 0.3


def ordering_of(view: View) -> Ordering:
    trump = view["round"]["trump"]
    return Ordering(None if trump["suit"] == "NT" else trump["suit"], view["round"]["trump_rank"])


def winner_so_far(plays: list[dict[str, Any]], o: Ordering) -> tuple[int, str, int]:
    """(seat, effective suit, top level) of the play currently winning the
    trick, compared the way the engine resolves a trick."""
    lead = plays[0]["cards"]
    suit = uniform_suit(lead, o)
    assert suit is not None
    seat, top = plays[0]["seat"], decompose(lead, o).top_level()
    for play in plays[1:]:
        won, new_top = beats(play["cards"], lead, suit, top, o)
        if won:
            seat, suit, top = play["seat"], o.eff_suit(play["cards"][0]), new_top
    return seat, suit, top


def cost(cards: list[str], o: Ordering) -> tuple[int, int, int]:
    """How much a play gives away: points, then trumps, then card levels."""
    return (total_points(cards), sum(o.is_trump(c) for c in cards), sum(o.level(c) for c in cards))


class GreedyBot:
    def decide(self, view: View) -> Action:
        kind = view["decision"]["type"]
        if kind == "declare":
            return self.declare(view)
        if kind == "bury":
            return self.bury(view)
        return self.play(view)

    def declare(self, view: View) -> Action:
        hand = view["round"]["hand"]
        rank = view["round"]["trump_rank"]
        if not hand:
            return {"type": "pass"}

        def support(option: list[str]) -> int:
            trumps = sum(1 for c in hand if c in JOKERS or card_rank(c) == rank)
            if option[0] in JOKERS:
                return trumps
            return trumps + sum(1 for c in hand if c[0] == option[0][0] and card_rank(c) != rank)

        best = max(view["decision"]["options"], key=lambda opt: (support(opt), len(opt)), default=None)
        final = view["round"]["deal"]["final"]
        share = DECLARE_SHARE_FINAL if final else DECLARE_SHARE_DEAL
        if best is None or len(hand) < 6 or support(best) < share * len(hand):
            return {"type": "pass"}
        return {"type": "declare", "cards": best}

    def bury(self, view: View) -> Action:
        o = ordering_of(view)
        hand = view["round"]["hand"]
        length = Counter(o.eff_suit(c) for c in hand)
        pairs = {c for c, n in Counter(hand).items() if n >= 2}

        def keep(code: str) -> tuple[bool, bool, bool, int, int]:
            # lower sorts first and is buried first
            return (o.is_trump(code), points(code) > 0, code in pairs, length[o.eff_suit(code)], o.level(code))

        return {"type": "bury", "cards": sorted(hand, key=keep)[: view["decision"]["bury_count"]]}

    def play(self, view: View) -> Action:
        o = ordering_of(view)
        legal = [list(a) for a in view["decision"]["legal"]["actions"]]
        plays = view["round"]["trick"]["plays"]
        choice = self.lead(legal, o) if not plays else self.follow(view, legal, plays, o)
        return {"type": "play", "cards": choice}

    def lead(self, legal: list[list[str]], o: Ordering) -> list[str]:
        """A plain-suit pair or tractor with a high top, then a plain ace,
        then the cheapest single."""
        top_plain = len(o.plain_ranks) - 1
        shaped = [a for a in legal if len(a) > 1 and len(decompose(a, o).components) == 1
                  and not o.is_trump(a[0]) and decompose(a, o).components[0].pair_len >= 1]
        strong = [a for a in shaped if decompose(a, o).top_level() >= top_plain - 2]
        if strong:
            return max(strong, key=lambda a: (len(a), decompose(a, o).top_level()))
        aces = [a for a in legal if len(a) == 1 and not o.is_trump(a[0]) and o.level(a[0]) == top_plain]
        if aces:
            return aces[0]
        singles = [a for a in legal if len(a) == 1] or legal
        return min(singles, key=lambda a: cost(a, o))

    def follow(self, view: View, legal: list[list[str]], plays: list[dict[str, Any]], o: Ordering) -> list[str]:
        you = view["you"]
        lead = plays[0]["cards"]
        seat, suit, top = winner_so_far(plays, o)
        last = len(plays) == 3
        on_table = sum(total_points(p["cards"]) for p in plays)
        strong = suit == TRUMP or top >= len(o.plain_ranks) - 2
        if seat == (you + 2) % 4 and (last or strong):
            # partner is winning and likely to stay winning: add points
            return max(legal, key=lambda a: (total_points(a), -sum(o.level(c) for c in a)))
        winning = [a for a in legal if beats(a, lead, suit, top, o)[0]]
        if winning and (on_table >= 10 or last or not o.is_trump(winning[0][0])):
            return min(winning, key=lambda a: (sum(o.is_trump(c) for c in a), sum(o.level(c) for c in a)))
        return min(legal, key=lambda a: cost(a, o))


if __name__ == "__main__":
    sys.exit(main(GreedyBot()))
