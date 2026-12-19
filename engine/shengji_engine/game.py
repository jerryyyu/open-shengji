# Exported from the playshengji.com rules engine. MIT License; see LICENSE.
from __future__ import annotations
import random
from dataclasses import dataclass
from .cards import RANKS
from .round import Round

A_INDEX = len(RANKS) - 1


@dataclass
class RoundResult:
    attacker_points: int
    kitty_points: int
    kitty_cards: list[str]
    winner_team: int
    level_change: int
    next_banker: int
    new_levels: tuple[str, str]
    game_over: bool
    games_won: tuple[int, int] = (0, 0)
    point_scored: bool = False


class Game:
    def __init__(
        self,
        rng: random.Random | None = None,
        start_level: str = RANKS[0],
        games_to_win: int | None = 1,
    ):
        self.rng = rng or random.Random()
        if start_level not in RANKS:
            raise ValueError(f"unknown start level: {start_level!r}")
        start = RANKS.index(start_level)
        self.level_idx = [start, start]
        self.start_idx = start
        self.games_to_win = games_to_win
        self.games_won = [0, 0]
        self.banker: int | None = None
        self.round: Round | None = None
        self.round_no = 0
        self.game_over = False
        self.result: RoundResult | None = None

    @property
    def levels(self) -> tuple[str, str]:
        return (RANKS[self.level_idx[0]], RANKS[self.level_idx[1]])

    def start_round(self) -> Round:
        assert not self.game_over
        trump_rank = RANKS[self.level_idx[self.banker % 2 if self.banker is not None else 0]]
        self.round = Round(trump_rank, self.banker, self.rng)
        self.round_no += 1
        self.result = None
        return self.round

    def finish_round(self) -> RoundResult:
        rnd = self.round
        assert rnd is not None and rnd.phase == "round_end" and (rnd.banker is not None)
        banker_team = rnd.banker % 2
        attacker_team = 1 - banker_team
        p = rnd.attacker_points
        if p >= 80:
            winner = attacker_team
            gain = (p - 80) // 40
            next_banker = (rnd.banker + 1) % 4
        else:
            winner = banker_team
            gain = 3 if p == 0 else 2 if p < 40 else 1
            next_banker = (rnd.banker + 2) % 4
        scored = winner == banker_team and self.level_idx[banker_team] == A_INDEX
        if scored:
            self.games_won[winner] += 1
            over = self.games_to_win is not None and self.games_won[winner] >= self.games_to_win
            if not over:
                self.level_idx = [self.start_idx, self.start_idx]
        else:
            over = False
            self.level_idx[winner] = min(A_INDEX, self.level_idx[winner] + gain)
        self.banker = next_banker
        self.game_over = over
        self.result = RoundResult(
            attacker_points=p,
            kitty_points=rnd.kitty_bonus,
            kitty_cards=list(rnd.buried),
            winner_team=winner,
            level_change=gain,
            next_banker=next_banker,
            new_levels=self.levels,
            game_over=over,
            games_won=(self.games_won[0], self.games_won[1]),
            point_scored=scored,
        )
        return self.result
