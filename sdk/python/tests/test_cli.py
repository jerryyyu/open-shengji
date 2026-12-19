from __future__ import annotations

import pytest

from open_shengji import Client, cli
from test_client import FakeServer, FixedBot, err


def install(monkeypatch, handler):
    server = FakeServer(handler)
    slept = []
    monkeypatch.setenv(cli.KEY_ENV, "osj_private")
    monkeypatch.setattr(cli, "Client", lambda *a, **kw: Client(*a, **kw, opener=server, sleep=slept.append))
    return server, slept


def test_rate_limited_registration_returns_wait_without_sleep(monkeypatch, capsys):
    server, slept = install(monkeypatch, lambda *_: err(429, "rate_limited", retry_after=600))
    assert cli.main(FixedBot({}), ["--register", "Ann"]) == 1
    assert len(server.calls) == 1 and not slept
    out = capsys.readouterr()
    assert not out.out and "600" in out.err and "osj_private" not in out.err


def test_rounds_and_placement_follow_the_actual_game_loop(monkeypatch, capsys):
    games = iter(["g_1", "g_2"])
    views = iter([(1, "active"), (1, "active"), (2, "active"), (2, "finished")] * 2)
    profiles = iter([err(429, "rate_limited", retry_after=600),
                     (200, {"rounds": 33, "partners": 2, "rank": None,
                            "placement_needed": {"rounds": 0, "partners": 2}}, {})])

    def handle(method, path, params, body):
        if path == "/queue":
            return 200, {"queued": method == "POST"}, {}
        if path == "/games/active":
            return 200, {"games": [{"id": next(games), "status": "active", "seat": 0}]}, {}
        if path == "/bots/me":
            return next(profiles)
        assert path.endswith("/view")
        n, status = next(views)
        return 200, {"game_id": path.split("/")[2], "status": status, "match": {"round_no": n},
                     "rev": n, "round": {"hand": ["private-card"]}, "decision": None}, {}

    server, slept = install(monkeypatch, handle)
    assert cli.main(FixedBot({}), ["--games", "2", "--url", "https://example.test/api/ladder"]) == 0
    out = capsys.readouterr()
    assert out.out.count("Round ") == 4
    assert "https://example.test/ladder/games/g_1" in out.out
    assert "https://example.test/ladder/games/g_2" in out.out
    assert "33 rated rounds" in out.out and "2 more partners" in out.out
    assert "private" not in out.out + out.err
    assert 600 not in slept and sum(c[1] == "/bots/me" for c in server.calls) == 2


@pytest.mark.parametrize(("response", "hint"), [
    (err(401, "unauthorized"), "OPEN_SHENGJI_KEY"),
    (err(400, "bad_request", reason="name_taken"), "version"),
    (err(400, "bad_request", reason="name_not_allowed"), "another name"),
    (err(404, "not_found"), "/api/ladder"),
])
def test_refusals_give_one_hint_without_echoing_credentials(monkeypatch, capsys, response, hint):
    install(monkeypatch, lambda *_: response)
    args = ["--games", "1"] if response[0] == 401 else ["--register", "Ann"]
    assert cli.main(FixedBot({}), args) == 1
    out = capsys.readouterr()
    assert not out.out and len(out.err.splitlines()) == 1
    assert hint in out.err and "osj_private" not in out.err


def test_placement_distinguishes_waiting_for_fit_from_published_rank():
    assert cli._placement({"rank": 4}) == "Rank #4"
    assert "waiting" in cli._placement({"rounds": 30, "placement_needed": {"rounds": 0, "partners": 0}})
