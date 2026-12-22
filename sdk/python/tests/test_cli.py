"""What a builder sees from ``python my_bot.py``: progress lines, one-line errors, registration and .env."""

from __future__ import annotations

import os
import stat

import pytest

from open_shengji import Client, LadderError, cli
from open_shengji.progress import Progress
from test_client import FixedBot, err

NAMES = ["Mine", "House Random", "House Standard", "Greedy"]


def install(monkeypatch, tmp_path, handler, key="osj_private"):
    """Route the CLI's clients to ``handler``, from a clean directory."""
    from test_client import FakeServer

    server = FakeServer(handler)
    slept = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv(cli.URL_ENV, raising=False)
    if key:
        monkeypatch.setenv(cli.KEY_ENV, key)
    else:
        monkeypatch.delenv(cli.KEY_ENV, raising=False)
    monkeypatch.setattr(cli, "Client", lambda *a, **kw: Client(*a, **kw, opener=server, sleep=slept.append))
    monkeypatch.setattr("open_shengji.loop.time.sleep", slept.append)
    return server, slept


def game_view(game, rev, round_no, *, phase="play", status="active", levels=("2", "2"), result=None,
              games_won=(0, 0), trump=None):
    return {"game_id": game, "rev": rev, "status": status, "phase": phase, "you": 0, "decision": None,
            "seats": [{"seat": s, "name": n, "team": s % 2, "house": n.startswith("House")}
                      for s, n in enumerate(NAMES)],
            "match": {"round_no": round_no, "levels": list(levels), "games_won": list(games_won)},
            "round": {"hand": ["private-card"], "banker": 2,
                      "trump": trump or {"suit": "H", "rank": "2", "declarer": 2},
                      "last_result": result}}


def two_round_game(game):
    first = {"winner_team": 0, "level_change": 2, "game_over": False}
    last = {"winner_team": 1, "level_change": 1, "game_over": True}
    return [game_view(game, 1, 1),
            game_view(game, 2, 1, phase="round_end", levels=("4", "2"), result=first),
            game_view(game, 3, 2, levels=("4", "2"), trump={"suit": "S", "rank": "Q", "declarer": 1}),
            game_view(game, 4, 2, phase="over", status="finished", levels=("4", "3"), result=last,
                      games_won=(0, 1), trump={"suit": "S", "rank": "Q", "declarer": 1})]


ME = {"bot": {"id": "b_mine", "name": "Mine"}, "rounds": 2, "partners": 1, "rank": None,
      "placement_target": {"rounds": 30, "partners": 3}, "placement_needed": {"rounds": 28, "partners": 2}}


def ladder(views_by_game, me=ME):
    games = iter(list(views_by_game))
    views = {g: iter(v) for g, v in views_by_game.items()}

    def handle(method, path, params, body):
        path = path.rpartition("/api/ladder")[2] or path
        if path == "/queue":
            return 200, {"queued": method == "POST"}, {}
        if path == "/games/active":
            game = next(games, None)
            return 200, {"games": [{"id": game, "status": "active", "seat": 0}] if game else []}, {}
        if path == "/bots/me":
            return 200, me, {}
        game = path.split("/")[2]
        return 200, next(views[game]), {}

    return handle


def test_play_prints_seating_rounds_and_game_summary(monkeypatch, tmp_path, capsys):
    handle = ladder({"g_1": two_round_game("g_1")})
    install(monkeypatch, tmp_path, handle)
    url = "https://example.test/prefix/api/ladder"
    assert cli.main(FixedBot({}), ["--games", "1", "--url", url]) == 0
    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert lines[0] == "Playing as Mine (b_mine). Bot page: https://example.test/prefix/ladder/bots/b_mine"
    assert lines[1] == ("Seated in game g_1, seat 0. Partner: House Standard. "
                        "Opponents: House Random, Greedy.")
    assert lines[2] == ("Round 1: won, +2 levels. Trump 2 hearts, banker House Standard (partner). "
                        "Levels: us 4, them 2.")
    assert lines[3].startswith("Round 2: lost, them +1 level. Trump Q spades,")
    assert lines[4].startswith("Game over: lost. 2 rounds, 1 won by your team, in ")
    assert lines[4].endswith("Replay: https://example.test/prefix/ladder/games/g_1")
    assert lines[5] == "Placement: 2 of 30 rounds, 1 of 3 partners."
    assert "private" not in out.out + out.err


def test_waiting_is_announced_once_and_quiet_prints_nothing(monkeypatch, tmp_path, capsys):
    handle = ladder({"g_1": two_round_game("g_1")})
    calls = {"n": 0}

    def slow_start(method, path, params, body):
        if path == "/games/active" and calls["n"] < 2:
            calls["n"] += 1
            return 200, {"games": []}, {}
        return handle(method, path, params, body)

    install(monkeypatch, tmp_path, slow_start)
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    assert capsys.readouterr().out.count("Waiting for a table") == 1
    calls["n"] = 0
    install(monkeypatch, tmp_path, ladder({"g_2": two_round_game("g_2")}))
    assert cli.main(FixedBot({}), ["--games", "1", "--quiet"]) == 0
    assert capsys.readouterr().out == ""


def test_a_missed_round_end_still_gets_a_line(monkeypatch, tmp_path, capsys):
    views = two_round_game("g_1")
    del views[1]  # the round-1 end view is never fetched
    install(monkeypatch, tmp_path, ladder({"g_1": views}))
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    out = capsys.readouterr().out
    assert "Round 1 ended. Levels: us 4, them 2." in out
    assert "Round 2: lost" in out


def test_server_without_placement_fields_prints_no_placement(monkeypatch, tmp_path, capsys):
    install(monkeypatch, tmp_path, ladder({"g_1": two_round_game("g_1")}, me={"bot": {"id": "b_mine", "name": "M"}}))
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    out = capsys.readouterr()
    assert "Placement" not in out.out and out.err == ""


@pytest.mark.parametrize(("args", "response", "hint"), [
    (["--games", "1"], err(401, "unauthorized"), "Check OPEN_SHENGJI_KEY"),
    (["--register", "Ann"], err(400, "bad_request", reason="name_taken"), '"Ann v2"'),
    (["--register", "random"], err(400, "bad_request", reason="name_not_allowed"), "reserved"),
    (["--register", "Ann"], err(400, "bad_request"), "Registration refused"),
    (["--register", "Ann"], (404, {"detail": "Not Found"}, {}), "must end in /api/ladder"),
    (["--games", "1"], err(503, "ladder_paused"), "The ladder is paused"),
    (["--games", "1"], err(503, "ladder_disabled"), "not open"),
    (["--games", "1"], err(409, "forfeit_cooldown", reason="forfeit_cooldown", retry_after=7200),
     "paused for this bot after repeated forfeits; try again in 2 h"),
    (["--register", "Ann"], err(429, "rate_limited", retry_after=600),
     "Registration is rate limited from this network; try again in 10 min."),
])
def test_refusals_print_one_line_and_exit_1(monkeypatch, tmp_path, capsys, args, response, hint):
    server, slept = install(monkeypatch, tmp_path, lambda *_: response)
    monkeypatch.setattr(Client, "__init__", _no_retry(Client.__init__))
    assert cli.main(FixedBot({}), args) == 1
    out = capsys.readouterr()
    assert out.out == "" and len(out.err.splitlines()) == 1, out.err
    assert hint in out.err and "osj_private" not in out.err and "Traceback" not in out.err
    assert 600 not in slept


def _no_retry(init):
    def wrapped(self, *a, **kw):
        from open_shengji import Retry
        kw["retry"] = Retry(attempts=1)
        init(self, *a, **kw)
    return wrapped


def test_verbose_adds_the_traceback(monkeypatch, tmp_path, capsys):
    install(monkeypatch, tmp_path, lambda *_: err(401, "unauthorized"))
    assert cli.main(FixedBot({}), ["--games", "1", "-v"]) == 1
    err_text = capsys.readouterr().err
    assert "Traceback" in err_text and err_text.strip().endswith("--register NAME --save-env.")


def test_bad_url_and_missing_key_fail_before_any_request(monkeypatch, tmp_path, capsys):
    server, _ = install(monkeypatch, tmp_path, lambda *_: (200, {}, {}))
    assert cli.main(FixedBot({}), ["--games", "1", "--url", "https://playshengji.com"]) == 1
    assert "must end in /api/ladder" in capsys.readouterr().err
    assert cli.main(FixedBot({}), ["--games", "1", "--url", "ftp://h.test/api/ladder"]) == 1
    assert "must be http:// or https://" in capsys.readouterr().err
    install(monkeypatch, tmp_path, lambda *_: (200, {}, {}), key=None)
    assert cli.main(FixedBot({}), ["--games", "1"]) == 1
    assert "Set OPEN_SHENGJI_KEY" in capsys.readouterr().err
    assert server.calls == []


def test_network_failure_names_the_url(monkeypatch, tmp_path, capsys):
    def down(*_):
        raise LadderError(0, "network_error", "connection refused")

    install(monkeypatch, tmp_path, lambda *_: (200, {}, {}))
    monkeypatch.setattr(Client, "me", lambda self: down())
    assert cli.main(FixedBot({}), ["--games", "1", "--url", "http://localhost:9/api/ladder"]) == 1
    assert "Cannot reach http://localhost:9/api/ladder" in capsys.readouterr().err


def registered(method, path, params, body):
    assert (method, path) == ("POST", "/bots")
    return 201, {"bot": {"id": "b_new", "name": body["name"]}, "api_key": "osj_secret"}, {}


def test_registration_prints_id_key_and_page_and_saves_env(monkeypatch, tmp_path, capsys):
    install(monkeypatch, tmp_path, registered, key=None)
    (tmp_path / ".env").write_text("# mine\nOTHER=1\nBOT_PAGE=old\n")
    url = "http://127.0.0.1:8619/api/ladder"
    assert cli.main(FixedBot({}), ["--register", "Ann", "--url", url, "--save-env"]) == 0
    out = capsys.readouterr().out
    assert 'Registered "Ann" (b_new).' in out
    assert "Key (shown once, keep it secret): osj_secret" in out
    assert "Bot page: http://127.0.0.1:8619/ladder/bots/b_new" in out
    assert "Next: python " in out and "--games" not in out
    saved = cli.read_env_file(tmp_path / ".env")
    assert saved == {"OTHER": "1", "OPEN_SHENGJI_KEY": "osj_secret", "OPEN_SHENGJI_URL": url,
                     "BOT_PAGE": "http://127.0.0.1:8619/ladder/bots/b_new"}
    assert (tmp_path / ".env").read_text().startswith("# mine\n")


def test_new_env_file_is_private(monkeypatch, tmp_path, capsys):
    install(monkeypatch, tmp_path, registered, key=None)
    assert cli.main(FixedBot({}), ["--register", "Ann", "--save-env", "bot.env"]) == 0
    assert stat.S_IMODE(os.stat(tmp_path / "bot.env").st_mode) == 0o600


def test_save_env_never_overwrites_a_key_and_does_not_register(monkeypatch, tmp_path, capsys):
    server, _ = install(monkeypatch, tmp_path, registered, key=None)
    (tmp_path / ".env").write_text("OPEN_SHENGJI_KEY=osj_old\n")
    assert cli.main(FixedBot({}), ["--register", "Ann", "--save-env"]) == 1
    assert "already holds OPEN_SHENGJI_KEY" in capsys.readouterr().err
    assert server.calls == [] and (tmp_path / ".env").read_text() == "OPEN_SHENGJI_KEY=osj_old\n"


def test_key_and_url_are_read_from_env_file(monkeypatch, tmp_path, capsys):
    server, _ = install(monkeypatch, tmp_path, ladder({"g_1": two_round_game("g_1")}), key=None)
    (tmp_path / ".env").write_text("OPEN_SHENGJI_KEY=osj_from_file\nOPEN_SHENGJI_URL=http://h.test/api/ladder\n")
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    assert server.calls[0][4]["authorization"] == "Bearer osj_from_file"
    assert "http://h.test/ladder/games/g_1" in capsys.readouterr().out


def test_placement_line():
    assert cli.placement({"rank": 4, "standing": {"rating": 1121.4}}) == "Rank #4, rating 1121."
    assert cli.placement({"rank": 4}) == "Rank #4."
    assert cli.placement({"bot": {}}) is None
    done = {"rank": None, "rounds": 31, "partners": 3, "placement_target": {"rounds": 30, "partners": 3},
            "placement_needed": {"rounds": 0, "partners": 0}}
    assert cli.placement(done) == "Placement: 30 of 30 rounds, 3 of 3 partners; ranked at the next rating update."
    extra = {**done, "partners": 4, "placement_needed": {"rounds": 0, "partners": 0}, "standing": {"rating": 932.8}}
    assert cli.placement(extra) == ("Placement: 30 of 30 rounds, 3 of 3 partners; ranked at the next rating update. "
                                    "Provisional rating 933.")
    assert "rating 9" not in str(cli.placement({**done, "standing": {"rating": None}}))
    no_target = {"rank": None, "rounds": 5, "partners": 1, "placement_needed": {"rounds": 25, "partners": 2}}
    assert cli.placement(no_target) == "Placement: 5 rounds, 25 more needed, 1 partner, 2 more needed."


def test_a_view_the_progress_lines_cannot_read_does_not_stop_the_game(monkeypatch, tmp_path, capsys):
    views = two_round_game("g_1")
    views[1]["round"]["last_result"] = {"unexpected": True}
    del views[2]["seats"]
    install(monkeypatch, tmp_path, ladder({"g_1": views}))
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    assert "Game over" in capsys.readouterr().out


def test_a_game_over_without_its_final_score_is_a_result_unknown():
    # A lost last response: the active view was seen, then 410 game_over
    # gave the loop a finished view with no match block.
    lines = []
    progress = Progress("https://example.test/api/ladder", lines.append, clock=lambda: 0.0)
    active = game_view("g_1", 7, 3, games_won=(0, 0))
    active["you"] = 3
    progress.view(active)
    line = progress.game_over({"game_id": "g_1", "status": "finished", "decision": None})
    assert "result unknown" in line
    assert "won" not in line and "lost" not in line
    assert line.endswith("Replay: https://example.test/ladder/games/g_1")

    # a finished view whose score is not decisive is no result either
    progress.view(active)
    assert "result unknown" in progress.game_over(game_view("g_1", 8, 3, phase="over", status="finished"))


@pytest.mark.parametrize("first_seen", [0, 2])
def test_a_forfeited_game_says_who_gave_up_and_claims_no_count(monkeypatch, tmp_path, capsys, first_seen):
    # joined from the start, or late with an earlier round unseen: the SDK cannot know how many rounds count
    views = two_round_game("g_1")[first_seen:3] + [
        {**game_view("g_1", 4, 2, status="finished", levels=("4", "2")), "forfeited": [3]}]
    install(monkeypatch, tmp_path, ladder({"g_1": views}))
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    out = capsys.readouterr().out
    [line] = [x for x in out.splitlines() if x.startswith("Game over")]
    assert line.startswith("Game over: Greedy (opponent) forfeited, so there is no winner, in ")
    assert "/ladder/games/g_1" in line and "round" not in line


def test_a_complete_final_score_names_the_winner_for_either_team():
    for you, outcome in ((3, "won"), (0, "lost")):
        lines = []
        progress = Progress("https://example.test/api/ladder", lines.append, clock=lambda: 0.0)
        views = two_round_game("g_1")
        for v in views:
            v["you"] = you
            progress.view(v)
        assert progress.game_over(views[-1]).startswith(f"Game over: {outcome}. 2 rounds, ")


def test_an_inferred_round_drops_the_rounds_won_count(monkeypatch, tmp_path, capsys):
    views = two_round_game("g_1")
    del views[1]  # round 1's end is inferred from the levels
    install(monkeypatch, tmp_path, ladder({"g_1": views}))
    assert cli.main(FixedBot({}), ["--games", "1"]) == 0
    over = [line for line in capsys.readouterr().out.splitlines() if line.startswith("Game over")]
    assert len(over) == 1 and over[0].startswith("Game over: lost. 2 rounds, in ")


def test_an_unreadable_env_file_is_one_line_before_any_request(monkeypatch, tmp_path, capsys):
    server, _ = install(monkeypatch, tmp_path, registered, key=None)
    (tmp_path / ".env").write_bytes(b"OPEN_SHENGJI_KEY=\xff\n")
    for args in (["--help"], ["--games", "1"], ["--register", "Ann", "--save-env"]):
        assert cli.main(FixedBot({}), args) == 1
        err_text = capsys.readouterr().err
        assert err_text.count("\n") == 1 and ".env is not a UTF-8 text file" in err_text
        assert "Traceback" not in err_text
    other = tmp_path / "other.env"
    other.write_bytes(b"\xff")
    (tmp_path / ".env").unlink()
    assert cli.main(FixedBot({}), ["--register", "Ann", "--save-env", str(other)]) == 1
    assert "other.env is not a UTF-8 text file" in capsys.readouterr().err
    assert server.calls == []
