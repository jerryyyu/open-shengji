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


def test_a_late_bot_cannot_overlap_the_next_game(monkeypatch):
    from threading import Event

    from open_shengji import loop, run

    release = Event()
    started = Event()
    thinkers = []

    class TrackedThinker(loop.Thinker):
        def __init__(self, bot):
            super().__init__(bot)
            thinkers.append(self)

    monkeypatch.setattr(loop, "Thinker", TrackedThinker)
    calls = []
    actions = []
    games = iter(["g_1", "g_2", "g_3"])

    class Bot:
        def decide(self, view):
            calls.append(view["game_id"])
            if view["game_id"] == "g_1":
                started.set()
                assert release.wait(5)
            return {"type": "play", "cards": ["SA"]}

    def handler(method, path, params, body):
        if path == "/queue":
            return 200, {"queued": method == "POST"}, {}
        if path == "/games/active":
            game = next(games, None)
            return 200, {"games": [{"id": game, "seat": 0, "status": "active"}] if game else []}, {}
        game = path.split("/")[2]
        if path.endswith("/view"):
            if params:
                return 200, {"status": "finished", "game_id": game}, {}
            decision = {**PLAY, "deadline_ms": 3100 if game == "g_1" else 30000}
            return 200, {**_view(1, decision), "game_id": game}, {}
        actions.append((game, body["action"]["cards"]))
        if game == "g_2":
            assert started.wait(1)
            release.set()
            thinkers[0]._busy.result(timeout=1)
        return 200, {"ok": True}, {}

    client, _, _ = make_client(handler)
    try:
        run(client, Bot(), games=3, poll_s=0.01)
    finally:
        release.set()
    assert calls == ["g_1", "g_3"]
    assert actions == [("g_1", ["S2"]), ("g_2", ["S2"]), ("g_3", ["SA"])]
