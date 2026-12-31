"""A simple greedy bot that uses the rules engine to judge its plays.

- Declares a suit once it holds plenty of that suit.
- Buries its shortest plain suits, keeping points and high cards.
- Leads its strongest plain-suit pair or tractor, or an ace, and otherwise
  something low.
- When following: gives points to a partner who is winning, wins the trick
  as cheaply as it can, and otherwise throws away its least useful cards.

Play on the ladder:
    python examples/greedy_bot.py --register "My Greedy Bot"
    OPEN_SHENGJI_KEY=osj_... python examples/greedy_bot.py

Play offline:
    python runner/local.py --seats greedy,random,greedy,random
"""

from __future__ import annotations

import sys
from collections import Counter

from open_shengji import Action, View
from open_shengji.cli import main
from open_shengji.types import Play
from shengji_engine.cards import JOKERS, TRUMP, Ordering, card_rank, points
from shengji_engine.combos import decompose
from shengji_engine.legal import beats, uniform_suit

# share of the hand a suit needs before the bot declares it
DECLARE_SHARE_DEAL = 0.4
DECLARE_SHARE_FINAL = 0.3


def ordering_of(view: View) -> Ordering:
    trump = view["round"]["trump"]
    assert trump is not None, "trump is fixed before the first bury or play"
    return Ordering(None if trump["suit"] == "NT" else trump["suit"], trump["rank"])


def winner_so_far(plays: list[Play], o: Ordering) -> tuple[int, str, int]:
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


def points_in(cards: list[str]) -> int:
    return sum(points(c) for c in cards)


def cost(cards: list[str], o: Ordering) -> tuple[int, int, int]:
    """How much a play gives away: points, then trumps, then card levels."""
    return (points_in(cards), sum(o.is_trump(c) for c in cards), sum(o.level(c) for c in cards))


class GreedyBot:
    def decide(self, view: View) -> Action:
        decision, hand = view["decision"], view["round"]["hand"]
        if decision["type"] == "declare":
            return self.declare(view, decision["options"])
        o = ordering_of(view)
        if decision["type"] == "bury":
            return {"type": "bury", "cards": self.bury(hand, o)[: decision["bury_count"]]}
        legal, trick = decision["legal"]["actions"], view["round"]["trick"]
        plays = trick["plays"] if trick else []
        return {"type": "play", "cards": self.follow(view["you"], legal, plays, o) if plays else self.lead(legal, o)}

    def declare(self, view: View, options: list[list[str]]) -> Action:
        hand, rank = view["round"]["hand"], view["round"]["trump_rank"]
        if len(hand) < 6 or not options:
            return {"type": "pass"}

        def support(option: list[str]) -> int:
            """The trumps this hand would hold; a joker makes no suit trump."""
            return sum(c in JOKERS or card_rank(c) == rank or c[0] == option[0][0] for c in hand)

        best = max(options, key=lambda option: (support(option), len(option)))
        share = DECLARE_SHARE_FINAL if view["round"]["deal"]["final"] else DECLARE_SHARE_DEAL
        if support(best) < share * len(hand):
            return {"type": "pass"}
        return {"type": "declare", "cards": best}

    def bury(self, hand: list[str], o: Ordering) -> list[str]:
        """The hand in the order to bury it."""
        length = Counter(o.eff_suit(c) for c in hand)
        copies = Counter(hand)
        return sorted(hand, key=lambda c: (o.is_trump(c), points(c) > 0, copies[c] > 1, length[o.eff_suit(c)], o.level(c)))

    def lead(self, legal: list[list[str]], o: Ordering) -> list[str]:
        """A plain-suit pair or tractor with a high top, then a plain ace,
        then the cheapest single."""
        top_plain = len(o.plain_ranks) - 1
        strong: list[tuple[int, int, list[str]]] = []
        for action in legal:
            shape = decompose(action, o)
            pairs = len(shape.components) == 1 and shape.components[0].pair_len >= 1
            if pairs and not o.is_trump(action[0]) and shape.top_level() >= top_plain - 2:
                strong.append((len(action), shape.top_level(), action))
        if strong:
            return max(strong, key=lambda found: found[:2])[2]
        aces = [a for a in legal if len(a) == 1 and not o.is_trump(a[0]) and o.level(a[0]) == top_plain]
        if aces:
            return aces[0]
        singles = [a for a in legal if len(a) == 1] or legal
        return min(singles, key=lambda a: cost(a, o))

    def follow(self, you: int, legal: list[list[str]], plays: list[Play], o: Ordering) -> list[str]:
        lead = plays[0]["cards"]
        seat, suit, top = winner_so_far(plays, o)
        last = len(plays) == 3
        on_table = sum(points_in(p["cards"]) for p in plays)
        strong = suit == TRUMP or top >= len(o.plain_ranks) - 2
        if seat == (you + 2) % 4 and (last or strong):
            # partner is winning and likely to stay winning: add points
            return max(legal, key=lambda a: (points_in(a), -sum(o.level(c) for c in a)))
        winning = [a for a in legal if beats(a, lead, suit, top, o)[0]]
        if winning and (on_table >= 10 or last or not o.is_trump(winning[0][0])):
            return min(winning, key=lambda a: (sum(o.is_trump(c) for c in a), sum(o.level(c) for c in a)))
        return min(legal, key=lambda a: cost(a, o))


if __name__ == "__main__":
    sys.exit(main(GreedyBot()))
