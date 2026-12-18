"""A bot that never declares, buries eight random cards and plays a random legal move.

Play on the ladder:
    python examples/random_bot.py --register "My Random Bot"
    OPEN_SHENGJI_KEY=osj_... python examples/random_bot.py --games 1

Play offline against itself:
    python runner/local.py --seats random,random,random,random
"""

from __future__ import annotations

import random
import sys

from open_shengji import Action, View
from open_shengji.cli import main


class RandomBot:
    def __init__(self, seed: int | None = None) -> None:
        self.rng = random.Random(seed)

    def decide(self, view: View) -> Action:
        decision = view["decision"]
        if decision["type"] == "declare":
            return {"type": "pass"}
        if decision["type"] == "bury":
            return {"type": "bury", "cards": self.rng.sample(view["round"]["hand"], decision["bury_count"])}
        return {"type": "play", "cards": list(self.rng.choice(decision["legal"]["actions"]))}


if __name__ == "__main__":
    sys.exit(main(RandomBot()))
