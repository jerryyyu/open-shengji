"""The play loop stays inside the server's view and action limits through whole
rounds, without slowing the bot's answers (dogfood bug B2: 411 view 429s in
three games, each adding a 1 s sleep to the decision behind it)."""

from __future__ import annotations

import pytest

from fake_ladder import Bot, Clock, FakeTable
from open_shengji import Client, Retry, play_game
from open_shengji import client as transport
from open_shengji import loop
from test_client import FakeServer


def play(monkeypatch, **table_args):
    clock = Clock()
    monkeypatch.setattr(transport, "time", clock.module())
    monkeypatch.setattr(loop, "time", clock.module())
    table = FakeTable(clock, **table_args)
    client = Client("osj_test", base_url="https://example.test/api/ladder", opener=FakeServer(table.handler),
                    sleep=clock.sleep, retry=Retry(attempts=8))
    final = play_game(client, "g_fake", Bot())
    assert final["status"] == "finished"
    return table.stats


@pytest.mark.parametrize("deal_card_s", [0.25, 2.0])
def test_a_game_meets_no_rate_limit_and_answers_quickly(monkeypatch, deal_card_s):
    stats = play(monkeypatch, rounds=3, deal_card_s=deal_card_s)
    assert stats.view_429 == 0 and stats.action_429 == 0
    # final window and 25 plays a round, plus one declaration during each deal
    assert len(stats.latency_s) == 3 * 26
    assert stats.actions == 3 * 27
    # The pacing can hold a view back for part of a window, never a whole one.
    assert stats.percentile(50) <= 0.5
    assert max(stats.latency_s) < transport.VIEW_WINDOW_S


def test_fast_opponents_are_paced_not_refused(monkeypatch):
    # All three other seats answer at once: revs arrive faster than any
    # polling rate the server allows.
    stats = play(monkeypatch, rounds=2, house_s=(0.0, 0.001, 0.001, 0.001))
    assert stats.view_429 == 0 and stats.action_429 == 0
    assert max(stats.latency_s) < transport.VIEW_WINDOW_S
