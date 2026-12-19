"""A broken answer should cost one decision, not the rest of the game."""

import pytest

from open_shengji import LadderError, fallback, play_game
from test_client import PLAY, FixedBot, Script, _view, err, make_client


@pytest.mark.parametrize("answer", [
    None, [], {}, {"type": "unknown"}, {"type": "play", "cards": [object()]},
    {"type": "play", "cards": []}, {"type": "pass"}, {"type": "play", "cards": ["SA"], "extra": 1},
])
def test_bad_answer_falls_back_once_then_the_bot_plays_again(answer):
    class Bot:
        def decide(self, view):
            return answer if view["rev"] == 1 else {"type": "play", "cards": ["SA"]}

    script = Script([_view(1, PLAY), _view(1, PLAY), _view(2, PLAY), _view(3, None, status="finished")])
    client, _, _ = make_client(script)
    play_game(client, "g_1", Bot())
    assert script.actions == [(1, {"type": "play", "cards": ["S2"]}), (2, {"type": "play", "cards": ["SA"]})]


def test_mutating_bot_cannot_corrupt_fallback_or_routing():
    class Bot:
        def decide(self, view):
            view["game_id"] = "wrong"
            view["rev"] = 99
            view["round"]["hand"].clear()
            view["decision"].clear()
            raise ValueError("bot failed")

    deal = _view(1, {"type": "declare", "options": [["H2"]]}, phase="declare")
    deal["round"]["deal"]["final"] = False
    final = _view(2, {"type": "declare", "options": []}, phase="declare")
    bury = _view(3, {"type": "bury", "bury_count": 8}, phase="bury")
    play = _view(4, PLAY)
    script = Script([deal, final, bury, play, _view(5, None, status="finished")])
    client, server, _ = make_client(script)
    play_game(client, "g_1", Bot())
    assert script.actions == [(v["rev"], fallback(v)) for v in (final, bury, play)]
    assert all(path.startswith("/games/g_1/") for _, path, *_ in server.calls)


def test_server_shape_refusal_recovers_once_without_hiding_auth_failures():
    script = Script([_view(1, PLAY), _view(2, PLAY), _view(3, None, status="finished")],
                    refusals={1: err(400, "bad_action"), 3: err(401, "unauthorized")})
    client, _, _ = make_client(script)
    with pytest.raises(LadderError) as caught:
        play_game(client, "g_1", FixedBot({"type": "play", "cards": ["XX"]}))
    assert caught.value.status == 401
    assert script.actions[1] == (1, {"type": "play", "cards": ["S2"]})


def test_refused_fallback_is_not_resubmitted():
    script = Script([_view(1, PLAY), _view(2, None, status="finished")],
                    refusals={1: err(400, "bad_action"), 2: err(400, "bad_action")})
    client, _, _ = make_client(script)
    with pytest.raises(LadderError) as caught:
        play_game(client, "g_1", FixedBot({"type": "play", "cards": ["XX"]}))
    assert caught.value.code == "bad_action"
    assert len(script.actions) == 2


def test_rejected_live_declaration_falls_back_to_silence():
    deal = _view(1, {"type": "declare", "options": [["H2"]]}, phase="declare")
    deal["round"]["deal"]["final"] = False
    script = Script([deal, _view(2, None, status="finished")], refusals={1: err(400, "bad_action")})
    client, _, _ = make_client(script)
    play_game(client, "g_1", FixedBot({"type": "declare", "cards": ["XX"]}))
    assert len(script.actions) == 1
