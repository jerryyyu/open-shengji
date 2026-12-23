"""Two promises of the SDK's command line and the language-model example, tried at every request they make:

- when it stops without a warning, the bot is out of the queue on the server and every seat it got was played;
- a refusal from a server reaches the screen and the log only in our own words, and shown data (names, ids) holds
  neither the key nor control characters.
"""

from __future__ import annotations

import http.server
import json
import logging
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "examples")]

import llm_bot  # noqa: E402
from greedy_bot import GreedyBot  # noqa: E402
from open_shengji import Client, cli, status  # noqa: E402

KEY = "osj_fake_ladder_secret"
SAID = "WORDS-FROM-THE-SERVER"
NOTE = "Not confirmed"
PROFILE = {"bot": {"id": "b1", "name": "Me"}, "queue": {"queued": True, "paused": False, "position": 1},
           "forfeit_cooldown_until": None, "games": []}


class Ladder:
    """One bot, one game: joining makes a table, and the game is over at its third view. ``fail`` maps a request to
    (first, last, answer): those of its calls get the answer instead. An answer is (status, body[, headers]),
    raw bytes to send as they are, or None to hang up. A failed join still makes the table when ``seated`` is set."""

    def __init__(self):
        self.calls, self.fail, self.seated, self.table, self.over, self.names = [], {}, True, False, False, ["A", "B", "C", "D"]
        self.early = False    # whether the seat is from before this run
        self.queued = False   # what the server thinks
        self.t = 0.0          # the SDK's clock: only its own waits move it
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                call = f"{self.command} {self.path.partition('?')[0].removeprefix('/api/ladder')}"
                outer.calls.append(call)
                first, last, bad = outer.fail.get(call, (0, 0, None))
                failing = first <= outer.calls.count(call) <= last
                reply = outer.reply(call, failing)
                if failing:
                    reply = bad
                if reply is None:
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if isinstance(reply, bytes):
                    self.wfile.write(reply)
                    self.close_connection = True
                    return
                code, body, *headers = reply
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                for k, v in (headers[0] if headers else {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = answer

            def log_message(self, *_args):
                pass

        self.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}/api/ladder"

    def sleep(self, seconds):
        self.t += max(0.0, seconds)

    def reply(self, call, failing):
        if call == "POST /queue" and (self.seated or not failing):
            self.table = self.queued = True
        if call == "DELETE /queue" and not failing:
            self.queued = False
        if call == "GET /games/active":
            # the table shows up at the second look after joining
            live = self.table and not self.over and (self.early or self.calls.count(call) > 1)
            return 200, {"games": [{"id": "g1", "status": "active", "seat": 0}] if live else []}
        if call == "GET /games/g1/view":
            views = self.calls.count(call)
            if views >= 3 and not failing:
                self.over = True
            decision = {"type": "play", "deadline_ms": 30000, "legal": {"kind": "lead", "actions": [["S3"]], "count": 1, "complete": True}}
            return 200, {"game_id": "g1", "you": 0, "rev": views, "status": "finished" if self.over else "active", "phase": "play",
                         "decision": decision if views == 2 else None, "seats": [{"name": n} for n in self.names],
                         "match": {"round_no": 1, "levels": ["2", "2"], "games_won": [1, 0] if self.over else [0, 0]},
                         "round": {"hand": ["S3"], "notice": None, "declarations": [], "trick": {"plays": []}, "tricks": [], "deal": {"final": True}}}
        if call == "POST /bots":
            return 201, {"bot": {"id": "b9", "name": "Me"}, "api_key": "osj_new"}
        return {"GET /bots/me": (200, PROFILE), "GET /bots/b1": (200, {"standing": {}}), "POST /queue": (200, {"queued": True}),
                "DELETE /queue": (200, {"queued": False}), "POST /games/g1/action": (200, {"ok": True})}.get(call, (404, {}))


class Fake:
    def ask(self, rules, table, timeout_s):
        return llm_bot.Reply('{"cards": []}', 10, 10)


def settled_or_said(ladder, text):
    return NOTE in text or not ladder.queued and (ladder.over or not ladder.table)


def play_example(url, *more):
    return llm_bot.main(["--games", "1", "--tokens", "9000000", "--url", url], model=Fake())


def play_sdk(url, *more):
    return cli.main(GreedyBot(), ["--games", "1", "--url", url, *more])


@pytest.fixture
def ladder(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPEN_SHENGJI_KEY", KEY)
    server = Ladder()
    # the SDK waits on a clock of its own; the model's threads and the sockets keep the real one
    clock = SimpleNamespace(monotonic=lambda: server.t, sleep=server.sleep, time=time.time)
    monkeypatch.setattr("open_shengji.loop.time", clock)
    monkeypatch.setattr("open_shengji.client.time", clock)
    monkeypatch.setitem(Client.__init__.__kwdefaults__, "sleep", server.sleep)
    yield server
    server.http.shutdown()
    server.http.server_close()


ERROR = {"error": {"code": "not_found", "message": SAID}}
FAILURES = {"404": (404, ERROR), "403": (403, ERROR), "500": (500, ERROR), "429": (429, {"error": {"code": "rate_limited"}}, {"Retry-After": "1"}),
            "not json": (200, b"<html>"), "wrong json": (200, []), "hung up": None, "not http": b"HTTP/1.1 " + SAID.encode() + b"\r\n\r\n"}
REQUESTS = ["GET /bots/me", "POST /queue", "DELETE /queue", "GET /games/active", "GET /games/g1/view", "POST /games/g1/action"]


# ------------------------------------------------------------------ seats
@pytest.mark.parametrize("play", [play_example, play_sdk])
@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("request_,first,last", [(r, *when) for r in REQUESTS for when in ((1, 1), (2, 2), (1, 999), (2, 999), (3, 999))])
def test_a_seat_is_played_or_reported(ladder, capfd, play, failure, request_, first, last):
    ladder.fail[request_] = (first, last, FAILURES[failure])
    play(ladder.url)
    out, err = capfd.readouterr()
    assert settled_or_said(ladder, out + err), (ladder.calls, out, err)
    if play is play_example and first == last == 1 and request_ == "GET /games/active":
        # it may have been queued by an earlier run, and seated during that look; so it stops without joining
        assert "may have been missed" in err and "POST /queue" not in ladder.calls and ladder.calls[-1] == "GET /games/active"
    elif play is play_example and first == last:
        # one bad answer, whatever it was, costs neither the seat nor a second join
        assert ladder.over and NOTE not in err, (ladder.calls, out, err)
        assert ladder.calls.count("POST /queue") == 1
    assert SAID not in out + err


@pytest.mark.parametrize("play", [play_example, play_sdk])
@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("request_", REQUESTS)
@pytest.mark.parametrize("last", [1, 999])
def test_a_seat_from_an_earlier_run_is_played_or_reported(ladder, capfd, play, failure, request_, last):
    ladder.table = ladder.early = True
    ladder.fail[request_] = (1, last, FAILURES[failure])
    play(ladder.url)
    out, err = capfd.readouterr()
    assert settled_or_said(ladder, out + err), (ladder.calls, out, err)
    if play is play_example and (last == 1 or request_ in ("GET /bots/me", "POST /queue", "DELETE /queue")):
        assert ladder.over, "it looks for a seat first, so none of these can cost it"


@pytest.mark.parametrize("play", [play_example, play_sdk])
@pytest.mark.parametrize("failure", FAILURES)
def test_failing_to_leave_the_queue_never_costs_the_seat(ladder, capfd, caplog, play, failure):
    ladder.fail["DELETE /queue"] = (1, 999, FAILURES[failure])
    assert play(ladder.url) == 1
    assert ladder.over and ladder.calls.count("POST /queue") == 1
    assert NOTE in capfd.readouterr().err and "could not leave the queue" in caplog.text


@pytest.mark.parametrize("play", [play_example, play_sdk])
def test_a_slow_leave_holds_the_seat_up_for_a_few_seconds_only(ladder, play):
    real, waited = ladder.reply, []

    def reply(call, failing):
        if call == "DELETE /queue" and not waited:
            began = time.monotonic()
            while "GET /games/g1/view" not in ladder.calls and time.monotonic() - began < 15:
                threading.Event().wait(0.02)
            waited.append(time.monotonic() - began)
        return real(call, failing)

    ladder.reply = reply
    play(ladder.url)
    assert ladder.over and waited[0] < 6


@pytest.mark.parametrize("play", [play_example, play_sdk])
def test_a_seat_made_before_a_late_leave_is_played_too(ladder, play):
    """The first leave fails, and by the end of the game the ladder has made another table."""
    real = ladder.reply

    def reply(call, failing):
        if call == "GET /games/active" and ladder.over and "GET /games/g2/view" not in ladder.calls:
            return 200, {"games": [{"id": "g2", "status": "active", "seat": 0}]}
        if call == "GET /games/g2/view":
            return 410, {"error": {"code": "game_over"}}
        return real(call, failing)

    ladder.reply = reply
    ladder.fail["DELETE /queue"] = (1, 1, FAILURES["500"])
    play(ladder.url)
    assert ladder.over and "GET /games/g2/view" in ladder.calls and ladder.calls.count("POST /queue") == 1


def test_ctrl_c_in_a_game_says_how_to_take_the_seat_back(ladder, capfd, monkeypatch):
    monkeypatch.setattr(cli.Progress, "view", lambda *_a: None)
    monkeypatch.setattr(GreedyBot, "decide", lambda *_a: None)

    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("open_shengji.loop.Thinker.decide", interrupted)
    assert play_sdk(ladder.url) == 130
    assert NOTE in capfd.readouterr().err


@pytest.mark.parametrize("seated", [False, True])
def test_a_place_in_the_queue_from_an_earlier_run_is_given_up(ladder, capfd, monkeypatch, seated):
    """No game is wanted, but the first look has just told the ladder that the bot is there."""
    ladder.queued, real = True, ladder.reply

    def reply(call, failing):
        if call == "DELETE /queue" and seated:
            ladder.table = ladder.early = True     # the matchmaker was a moment faster
        return real(call, failing)

    ladder.reply = reply
    assert llm_bot.main(["--games", "1", "--tokens", "1", "--url", ladder.url], model=Fake()) == 0
    assert "DELETE /queue" in ladder.calls and "POST /queue" not in ladder.calls and ladder.calls[-1] == "GET /games/active"
    assert not ladder.queued and ladder.over is seated and NOTE not in capfd.readouterr().err


def test_a_leave_told_to_wait_does_not_hold_up_the_seat(ladder):
    seen, real = [], ladder.reply
    ladder.reply = lambda call, failing: seen.append((call, ladder.t)) or real(call, failing)
    ladder.fail = {"GET /games/active": (2, 2, FAILURES["500"]), "DELETE /queue": (1, 3, (429, {"error": {"code": "rate_limited"}}, {"Retry-After": "60"}))}
    play_example(ladder.url)
    leaves = [t for call, t in seen if call == "DELETE /queue"]
    assert ladder.over and next(t for call, t in seen if call.endswith("/view")) < 25
    assert all(b - a >= 60 for a, b in zip(leaves[:4], leaves[1:4])), "and the leave still waits as long as it was told to"


def test_a_join_told_to_wait_waits_and_the_looks_go_on(ladder):
    seen, real = [], ladder.reply
    ladder.reply = lambda call, failing: seen.append((call, ladder.t)) or real(call, failing)
    ladder.seated = False
    ladder.fail["POST /queue"] = (1, 1, (429, {"error": {"code": "rate_limited"}}, {"Retry-After": "60"}))
    assert play_example(ladder.url) == 0 and ladder.over
    first, second = (t for call, t in seen if call == "POST /queue")
    assert second - first >= 60 and sum(first < t < second for call, t in seen if call == "GET /games/active") > 10


@pytest.mark.parametrize("answer", [{"games": {}}, {"games": None}, {}, [], {"games": [None]}, {"games": [{"id": 1, "status": "active"}]}, {"games": [{"id": "g1"}]}])
def test_an_odd_last_look_is_not_an_empty_one(ladder, answer):
    ladder.queued, real = True, ladder.reply

    def reply(call, failing):
        if call == "DELETE /queue":
            ladder.table = ladder.early = True
        return real(call, failing)

    ladder.reply = reply
    ladder.fail["GET /games/active"] = (2, 2, (200, answer))
    assert llm_bot.main(["--games", "1", "--tokens", "1", "--url", ladder.url], model=Fake()) == 0
    assert ladder.over


def test_a_stop_after_the_decision_to_join_still_prevents_it(ladder, monkeypatch):
    real_run, real_why, client = llm_bot.run, llm_bot.LadderRun.why_stop, []

    def why_stop(run):
        why = real_why(run)
        if not run.stopping:
            run.stop(client[0])
        return why

    monkeypatch.setattr(llm_bot, "run", lambda c, *args, **kwargs: client.append(c) or real_run(c, *args, **kwargs))
    monkeypatch.setattr(llm_bot.LadderRun, "why_stop", why_stop)
    assert play_example(ladder.url) == 0
    assert "POST /queue" not in ladder.calls and not ladder.queued


@pytest.mark.parametrize("play", [play_example, play_sdk])
def test_no_game_is_played_in_place_of_one_that_was_missed(ladder, capfd, play):
    """The first game ends while a look fails. If the bot stayed in the queue, the fourth look would find another."""
    real, made = ladder.reply, []

    def reply(call, failing):
        if call == "POST /queue":
            made.append("first")
        if call == "GET /games/active" and failing:
            ladder.table = False
        if call == "GET /games/active" and ladder.calls.count(call) == 4 and ladder.queued:
            made.append("in its place")
            ladder.table = True
        return real(call, failing)

    ladder.reply = reply
    ladder.fail["GET /games/active"] = (2, 2, FAILURES["500"])
    assert play(ladder.url) == 1
    assert made == ["first"] and not ladder.queued and ladder.calls[-2:] == ["DELETE /queue", "GET /games/active"]
    err = capfd.readouterr().err
    assert "may have been missed" in err and NOTE not in err


def test_a_closed_screen_does_not_stop_the_game(ladder, monkeypatch):
    def closed(*_args, **_kwargs):
        raise BrokenPipeError

    monkeypatch.setattr("builtins.print", closed)
    play_example(ladder.url)
    assert ladder.over


# ------------------------------------------------------------------ server text
CODES = ["network_error", "illegal_action", "ladder_paused", SAID, None]


def said(code):
    return {"error": {"code": code, "message": SAID, "reason": SAID, "rev": SAID, "attempts_left": SAID, "retry_after": SAID}}


def register(url, *more):
    return cli.main(GreedyBot(), ["--register", "Name", "--url", url, *more])


def register_example(url, *more):
    return llm_bot.main(["--register", "Name", "--url", url])


def show_status(url, *more):
    return status.main(["--url", url])


@pytest.mark.parametrize("code", CODES)
@pytest.mark.parametrize("http_status", [302, 400, 401, 409, 429, 500])
@pytest.mark.parametrize("command,requests", [
    (register, ["POST /bots"]), (register_example, ["POST /bots"]), (show_status, ["GET /bots/me"]), (play_sdk, REQUESTS), (play_example, REQUESTS)])
def test_no_refusal_is_repeated(ladder, capfd, caplog, monkeypatch, tmp_path, command, requests, http_status, code):
    caplog.set_level(logging.DEBUG, logger="open_shengji")
    caplog.set_level(logging.DEBUG, logger="llm_bot")
    for request in requests:
        for verbose in ([], ["-v"]):
            ladder.calls, ladder.table, ladder.over = [], False, False
            ladder.fail = {request: (1, 3, (http_status, said(code), {"Retry-After": SAID if http_status == 409 else "nan" if code is None else "1"}))}
            command(ladder.url, *verbose)
            out, err = capfd.readouterr()
            assert SAID not in out + err + caplog.text, (request, verbose, out, err)
            assert KEY not in out + err + caplog.text


@pytest.mark.parametrize("answer", [b"HTTP/1.1 " + SAID.encode() + b"\r\n\r\n", SAID.encode() + b"\r\n\r\n", (200, SAID.encode()), (200, SAID), (200, {SAID: SAID}),
                                    (500, SAID.encode()), b"HTTP/1.1 500 " + SAID.encode() + b"\r\nContent-Length: 0\r\n\r\n"])
@pytest.mark.parametrize("command,requests", [
    (register, ["POST /bots"]), (register_example, ["POST /bots"]), (show_status, ["GET /bots/me"]), (play_sdk, REQUESTS), (play_example, REQUESTS)])
def test_no_broken_answer_is_repeated(ladder, capfd, caplog, command, requests, answer):
    for request in requests:
        for verbose in ([], ["-v"]):
            ladder.calls, ladder.table, ladder.over = [], False, False
            ladder.fail = {request: (1, 9, answer)}
            command(ladder.url, *verbose)
            out, err = capfd.readouterr()
            assert SAID not in out + err + caplog.text, (request, verbose, out, err)


@pytest.mark.parametrize("play", [play_example, play_sdk])
def test_shown_names_hold_no_key_and_no_control_characters(ladder, capfd, play):
    ladder.names = ["A", f"\x1b[2J{KEY}\n", "C", "x" * 5000]
    play(ladder.url)
    out, err = capfd.readouterr()
    assert "Seated in game g1" in out and KEY not in out + err and "\x1b" not in out + err
    assert max(map(len, out.splitlines())) < 1000


@pytest.mark.parametrize("code", [500, 502, 504, 0])
def test_an_unclear_registration_says_so(ladder, capfd, code):
    ladder.fail["POST /bots"] = (1, 1, (code, said("network_error")) if code else None)
    assert register(ladder.url) == 1
    assert "could not be confirmed" in capfd.readouterr().err


@pytest.mark.parametrize("name,bot_id,key", [
    ("Me", "b9-osj_new", "osj_new"), ("Me", "b9\nX=1", "osj_new"), ("Me", "", "osj_new"), ("Me", 9, "osj_new"), ("Me", "b9", "osj_new\nX=1"),
    ("Me", "b9", ""), ("Me", "b9", None), ("Me", "\x1b[2J", "osj_new"), ("Me", "x" * 500, "osj_new")])
def test_a_malformed_registration_is_neither_shown_nor_saved(ladder, capfd, tmp_path, name, bot_id, key):
    ladder.fail["POST /bots"] = (1, 1, (201, {"bot": {"id": bot_id, "name": name}, "api_key": key}))
    assert register(ladder.url, "--save-env") == 1
    out, err = capfd.readouterr()
    assert not out and "malformed" in err and "osj_new" not in err and not (tmp_path / ".env").exists()


def test_a_key_echoed_in_the_name_is_shown_once(ladder, capfd):
    ladder.fail["POST /bots"] = (1, 1, (201, {"bot": {"id": "b9", "name": "osj_new"}, "api_key": "osj_new"}))
    assert register(ladder.url) == 0
    assert capfd.readouterr().out.count("osj_new") == 1


def test_a_registration_still_shows_its_key_once(ladder, capfd):
    assert register(ladder.url, "-v") == 0
    assert capfd.readouterr().out.count("osj_new") == 1


def test_a_key_with_a_line_break_is_refused_without_showing_it(ladder, capfd, monkeypatch):
    monkeypatch.setenv("OPEN_SHENGJI_KEY", KEY + "\nX")
    assert play_sdk(ladder.url, "-v") == 1
    out, err = capfd.readouterr()
    assert KEY not in out + err and not ladder.calls


@pytest.mark.parametrize("spec", ["anthropic:x", "openai:x"])
@pytest.mark.parametrize("answer", [b"HTTP/1.1 " + SAID.encode() + b"\r\n\r\n", (200, SAID.encode()), (200, SAID), (400, said(SAID)), (429, said("rate_limit_error")),
                                    (500, SAID.encode()), (200, {"content": SAID, "choices": SAID, "model": SAID, "usage": SAID}), None])
def test_no_provider_text_is_repeated(ladder, capfd, caplog, monkeypatch, spec, answer):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-fake-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-fake-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", ladder.url)
    monkeypatch.setenv("OPENAI_BASE_URL", ladder.url)
    ladder.fail = {r: (1, 999, answer) for r in ("POST /v1/messages", "POST /chat/completions")}
    assert llm_bot.main(["--model", spec, "--tokens", "200000", "--practice"]) == 0
    out, err = capfd.readouterr()
    assert SAID not in out + err + caplog.text and "sk-fake-key" not in out + err + caplog.text and "fallback" in out
