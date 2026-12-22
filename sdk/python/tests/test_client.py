from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.parse
from collections.abc import Callable
from email.message import Message
from types import SimpleNamespace
from typing import Any

import pytest

from open_shengji import client as transport
from open_shengji import Client, LadderError, Retry, fallback, play_game
from open_shengji.types import Action, View

Handler = Callable[[str, str, dict[str, Any], Any], tuple[int, Any, dict[str, str]]]


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class FakeServer:
    """Answers requests from a handler; records what was sent."""

    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str, dict[str, Any], Any, dict[str, str]]] = []

    def __call__(self, request: Any, timeout: float) -> FakeResponse:
        url = urllib.parse.urlsplit(request.full_url)
        params = dict(urllib.parse.parse_qsl(url.query))
        body = json.loads(request.data) if request.data else None
        headers = {k.lower(): v for k, v in request.header_items()}
        path = url.path.removeprefix("/api/ladder")
        self.calls.append((request.get_method(), path, params, body, headers))
        status, payload, extra = self.handler(request.get_method(), path, params, body)
        data = json.dumps(payload).encode()
        if status >= 400:
            msg = Message()
            for k, v in extra.items():
                msg[k] = v
            raise urllib.error.HTTPError(request.full_url, status, "error", msg, io.BytesIO(data))
        return FakeResponse(data)


def make_client(handler: Handler, key: str | None = "osj_test") -> tuple[Client, FakeServer, list[float]]:
    server = FakeServer(handler)
    slept: list[float] = []
    client = Client(key, base_url="https://example.test/api/ladder", opener=server, sleep=slept.append,
                    retry=Retry(attempts=4, base_s=0.1, max_s=1.0))
    return client, server, slept


def err(status: int, code: str, **extra: Any) -> tuple[int, Any, dict[str, str]]:
    headers = {"Retry-After": str(extra.pop("retry_after"))} if "retry_after" in extra else {}
    return status, {"error": {"code": code, "message": code.replace("_", " "), "rev": None, **extra}}, headers


@pytest.mark.parametrize(("paused", "until", "expected"), [
    (True, 1735689600, "2025-01-01 00:00:00 UTC (forfeit_cooldown_until=1735689600)"),
    (True, None, "Ladder paused."),
    (False, None, "Not queued."),
])
def test_queue_status_is_read_only(monkeypatch, capsys, paused, until, expected):
    from open_shengji import status

    body = {"queue": {"paused": paused, "queued": False}, "forfeit_cooldown_until": until}
    client, server, _ = make_client(lambda *_: (200, body, {}))
    monkeypatch.setenv("OPEN_SHENGJI_KEY", "osj_test")
    monkeypatch.setattr(status, "Client", lambda *a, **kw: client)
    assert status.main([]) == 0
    output = capsys.readouterr().out
    assert expected in output and "osj_test" not in output
    assert [(method, path) for method, path, *_ in server.calls] == [("GET", "/bots/me")]


@pytest.mark.parametrize("payload", [{"queue": {"paused": True, "queued": False}},
                                     {"queue": {"paused": True, "queued": False}, "forfeit_cooldown_until": True}])
def test_unknown_cooldown_is_not_a_ladder_pause(payload):
    client, _, _ = make_client(lambda *_: (200, payload, {}))
    with pytest.raises((KeyError, ValueError)):
        client.queue_status()


def test_status_reports_ladder_pause_without_retry(monkeypatch, capsys):
    from open_shengji import status

    def paused(*args, **kwargs):
        return Client(*args, **kwargs, opener=server)

    server = FakeServer(lambda *_: err(503, "ladder_paused"))
    monkeypatch.setenv("OPEN_SHENGJI_KEY", "osj_test")
    monkeypatch.setattr(status, "Client", paused)
    assert status.main([]) == 0
    assert capsys.readouterr().out.strip() == "Ladder paused."
    assert len(server.calls) == 1


def _status_against(monkeypatch, tmp_path, body, *, env_file=None, env=None):
    """Run the status CLI from a clean directory; return the clients it made and the server."""
    from open_shengji import status

    server = FakeServer(lambda *_: (200, body, {}))
    made: list[Client] = []

    def client(*args, **kwargs):
        made.append(Client(*args, **kwargs, opener=server))
        return made[-1]

    monkeypatch.chdir(tmp_path)
    for name in ("OPEN_SHENGJI_KEY", "OPEN_SHENGJI_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    if env_file is not None:
        (tmp_path / ".env").write_text(env_file)
    monkeypatch.setattr(status, "Client", client)
    return status.main([]), made, server


PLACING = {"queue": {"paused": False, "queued": True}, "forfeit_cooldown_until": None, "rank": None,
           "rounds": 12, "partners": 1, "placement_target": {"rounds": 30, "partners": 2},
           "placement_needed": {"rounds": 18, "partners": 1}}


def test_status_reads_key_and_url_from_env_file(monkeypatch, tmp_path, capsys):
    local = "http://127.0.0.1:8791/api/ladder"
    code, made, server = _status_against(
        monkeypatch, tmp_path, PLACING, env_file=f"OPEN_SHENGJI_KEY=osj_file\nOPEN_SHENGJI_URL={local}\n")
    assert code == 0
    assert [(c.key, c.base_url) for c in made] == [("osj_file", local)]
    assert server.calls[0][4]["authorization"] == "Bearer osj_file"
    assert capsys.readouterr().out.splitlines() == ["Queued.", "Placement: 12 of 30 rounds, 1 of 2 partners."]


def test_status_prints_the_place_in_line(monkeypatch, tmp_path, capsys):
    body = {**PLACING, "queue": {"paused": False, "queued": True, "position": 3}}
    code, _, _ = _status_against(monkeypatch, tmp_path, body, env={"OPEN_SHENGJI_KEY": "osj_env"})
    assert code == 0 and capsys.readouterr().out.splitlines()[0] == "Queued, position 3."


def test_status_environment_overrides_env_file(monkeypatch, tmp_path):
    code, made, _ = _status_against(monkeypatch, tmp_path, PLACING,
                                    env_file="OPEN_SHENGJI_KEY=osj_file\nOPEN_SHENGJI_URL=http://127.0.0.1:1/api/ladder\n",
                                    env={"OPEN_SHENGJI_KEY": "osj_env"})
    assert code == 0
    assert [(c.key, c.base_url) for c in made] == [("osj_env", "http://127.0.0.1:1/api/ladder")]


def test_status_prints_rank_once_placed(monkeypatch, tmp_path, capsys):
    body = {**PLACING, "rank": 4, "standing": {"rating": 1121.4}, "queue": {"paused": False, "queued": False}}
    code, _, _ = _status_against(monkeypatch, tmp_path, body, env={"OPEN_SHENGJI_KEY": "osj_env"})
    assert code == 0
    assert capsys.readouterr().out.splitlines() == ["Not queued.", "Rank #4, rating 1121."]


def test_status_reads_the_provisional_rating_from_the_public_page(monkeypatch, tmp_path, capsys):
    from open_shengji import status

    page = {"standing": {"rating": 932.8, "provisional": True}}
    me = {**PLACING, "bot": {"id": "b_mine", "name": "Mine"}}
    server = FakeServer(lambda _m, path, *_: (200, me if path == "/bots/me" else page, {}))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPEN_SHENGJI_KEY", "osj_env")
    monkeypatch.setattr(status, "Client", lambda *a, **kw: Client(*a, **kw, opener=server))
    assert status.main([]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == \
        "Placement: 12 of 30 rounds, 1 of 2 partners. Provisional rating 933."
    assert [path for _, path, *_ in server.calls] == ["/bots/me", "/bots/b_mine"]
    server.handler = lambda _m, path, *_: (200, me, {}) if path == "/bots/me" else err(429, "rate_limited")
    assert status.main([]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Placement: 12 of 30 rounds, 1 of 2 partners."


def test_status_prints_placement_during_cooldown(monkeypatch, tmp_path, capsys):
    body = {**PLACING, "queue": {"paused": True, "queued": True}, "forfeit_cooldown_until": 1735689600}
    code, _, _ = _status_against(monkeypatch, tmp_path, body, env={"OPEN_SHENGJI_KEY": "osj_env"})
    assert code == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Bot forfeit cooldown until 2025-01-01 00:00:00 UTC")
    assert out[1] == "Placement: 12 of 30 rounds, 1 of 2 partners."


def test_status_without_a_key_says_where_to_put_it(monkeypatch, tmp_path, capsys):
    code, made, _ = _status_against(monkeypatch, tmp_path, PLACING)
    assert code == 1 and made == []
    assert ".env" in capsys.readouterr().err


def test_status_refuses_a_url_without_the_api_suffix(monkeypatch, tmp_path, capsys):
    code, made, _ = _status_against(monkeypatch, tmp_path, PLACING,
                                    env_file="OPEN_SHENGJI_KEY=osj_file\nOPEN_SHENGJI_URL=http://127.0.0.1:8791\n")
    assert code == 1 and made == []
    assert "OPEN_SHENGJI_URL" in capsys.readouterr().err


def test_register_keeps_the_key_and_sends_no_auth():
    client, server, _ = make_client(
        lambda m, p, q, b: (201, {"bot": {"id": "b_1", "name": b["name"]}, "api_key": "osj_new"}, {}), key=None)
    reg = client.register("MyBot", "hello")
    assert (reg.bot_id, reg.name, reg.api_key) == ("b_1", "MyBot", "osj_new")
    assert client.key == "osj_new"
    assert "authorization" not in server.calls[0][4]
    assert server.calls[0][3] == {"name": "MyBot", "description": "hello"}


def test_key_is_sent_as_bearer():
    client, server, _ = make_client(lambda m, p, q, b: (200, {"games": []}, {}))
    assert client.active_games() == []
    assert server.calls[0][4]["authorization"] == "Bearer osj_test"


def test_keyed_route_without_key_refuses():
    client, _, _ = make_client(lambda m, p, q, b: (200, {}, {}), key=None)
    with pytest.raises(ValueError, match="API key"):
        client.me()


def test_rate_limit_waits_for_retry_after():
    answers = [err(429, "rate_limited", retry_after=7), (200, {"games": []}, {})]
    client, server, slept = make_client(lambda m, p, q, b: answers.pop(0))
    client.active_games()
    assert len(slept) == 1 and 7.0 <= slept[0] <= 8.0
    assert len(server.calls) == 2


def test_paused_table_backs_off_then_succeeds():
    answers = [err(503, "ladder_paused"), err(503, "ladder_paused"), (200, {"rev": 3}, {})]
    client, _, slept = make_client(lambda m, p, q, b: answers.pop(0))
    assert client.view("g_1") == {"rev": 3}
    assert len(slept) == 2 and all(0 < s <= 1.0 for s in slept)


def test_other_errors_raise_with_the_error_body():
    client, _, slept = make_client(lambda m, p, q, b: err(422, "illegal_action", attempts_left=2))
    with pytest.raises(LadderError) as info:
        client.act("g_1", 5, {"type": "play", "cards": ["SA"]})
    assert info.value.status == 422 and info.value.code == "illegal_action"
    assert info.value.body["attempts_left"] == 2
    assert slept == []


def test_retries_stop_at_the_limit():
    client, server, _ = make_client(lambda m, p, q, b: err(503, "ladder_paused"))
    with pytest.raises(LadderError):
        client.view("g_1")
    assert len(server.calls) == 4


def test_long_poll_parameters():
    client, server, _ = make_client(lambda m, p, q, b: (200, {"rev": 9}, {}))
    client.view("g_1", after_rev=8, wait_s=20)
    assert server.calls[0][1] == "/games/g_1/view"
    assert server.calls[0][2] == {"after_rev": "8", "wait": "20"}


def _view(rev: int, decision: dict[str, Any] | None, *, status: str = "active", phase: str = "play") -> View:
    return {"game_id": "g_1", "rev": rev, "status": status, "phase": phase, "decision": decision,
            "round": {"deal": {"final": True}, "hand": ["S2", "S5", "S3", "S4", "S6", "S7", "S8", "S9", "SJ"]}}


PLAY = {"type": "play", "deadline_ms": 30000, "legal": {"actions": [["S2"], ["SA"]], "kind": "lead"}}


class Script:
    """A game of a few views, as the server would send them."""

    def __init__(self, views: list[View], refusals: dict[int, tuple[int, Any, dict[str, str]]] | None = None):
        self.views = views
        self.refusals = refusals or {}
        self.actions: list[tuple[int, Action]] = []
        self.at = 0

    def __call__(self, method: str, path: str, params: dict[str, Any], body: Any) -> tuple[int, Any, dict[str, str]]:
        if path.endswith("/view"):
            if "after_rev" in params:
                self.at = min(self.at + 1, len(self.views) - 1)
            return 200, self.views[self.at], {}
        self.actions.append((body["rev"], body["action"]))
        refusal = self.refusals.pop(len(self.actions), None)
        if refusal is not None:
            return refusal
        return 200, {"ok": True, "rev": body["rev"] + 1, "played": body["action"].get("cards", []),
                     "downgraded": False, "duplicate": False}, {}


class FixedBot:
    def __init__(self, action: Action, delay_s: float = 0.0, fail: bool = False):
        self.action, self.delay_s, self.fail, self.seen = action, delay_s, fail, 0

    def decide(self, view: View) -> Action:
        self.seen += 1
        if self.fail:
            raise RuntimeError("boom")
        time.sleep(self.delay_s)
        return self.action


def test_play_game_submits_the_bots_action_once_per_rev():
    script = Script([_view(1, PLAY), _view(1, PLAY), _view(2, None), _view(3, None, status="finished")])
    client, _, _ = make_client(script)
    bot = FixedBot({"type": "play", "cards": ["SA"]})
    final = play_game(client, "g_1", bot)
    assert final["status"] == "finished"
    assert script.actions == [(1, {"type": "play", "cards": ["SA"]})]
    assert bot.seen == 1


def test_slow_bot_gets_the_fallback_before_the_deadline():
    decision = {**PLAY, "deadline_ms": 600}
    script = Script([_view(1, decision), _view(2, None, status="finished")])
    client, _, _ = make_client(script)
    play_game(client, "g_1", FixedBot({"type": "play", "cards": ["SA"]}, delay_s=2.0), margin_s=0.3)
    assert script.actions == [(1, {"type": "play", "cards": ["S2"]})]


def test_a_view_inside_the_margin_gets_the_fallback_without_asking_the_bot():
    decision = {**PLAY, "deadline_ms": 100}
    script = Script([_view(1, decision), _view(2, None, status="finished")])
    client, _, _ = make_client(script)
    bot = FixedBot({"type": "play", "cards": ["SA"]}, delay_s=2.0)
    started = time.monotonic()
    play_game(client, "g_1", bot)
    assert time.monotonic() - started < 0.5
    assert bot.seen == 0
    assert script.actions == [(1, {"type": "play", "cards": ["S2"]})]


def test_failing_bot_gets_the_fallback():
    script = Script([_view(1, PLAY), _view(2, None, status="finished")])
    client, _, _ = make_client(script)
    play_game(client, "g_1", FixedBot({"type": "play", "cards": ["SA"]}, fail=True))
    assert script.actions == [(1, {"type": "play", "cards": ["S2"]})]


def test_illegal_action_is_replaced_by_the_fallback():
    script = Script([_view(1, PLAY), _view(2, None, status="finished")],
                    refusals={1: err(422, "illegal_action", attempts_left=4)})
    client, _, _ = make_client(script)
    play_game(client, "g_1", FixedBot({"type": "play", "cards": ["SK"]}))
    assert script.actions == [(1, {"type": "play", "cards": ["SK"]}), (1, {"type": "play", "cards": ["S2"]})]


def test_stale_rev_moves_on_to_the_next_view():
    script = Script([_view(1, PLAY), _view(4, PLAY), _view(5, None, status="finished")],
                    refusals={1: err(409, "stale_rev")})
    client, _, _ = make_client(script)
    play_game(client, "g_1", FixedBot({"type": "play", "cards": ["SA"]}))
    assert [rev for rev, _ in script.actions] == [1, 4]


def test_a_pass_during_the_deal_is_not_sent():
    declare = {"type": "declare", "deadline_ms": None, "options": [["H2"]]}
    deal = _view(1, declare, phase="declare")
    deal["round"]["deal"]["final"] = False
    script = Script([deal, _view(2, None, status="finished")])
    client, _, _ = make_client(script)
    bot = FixedBot({"type": "pass"})
    play_game(client, "g_1", bot)
    assert bot.seen == 1
    assert script.actions == []


def test_fallback_moves():
    assert fallback(_view(1, {"type": "declare", "options": []})) == {"type": "pass"}
    bury = fallback(_view(1, {"type": "bury", "bury_count": 8}))
    assert bury == {"type": "bury", "cards": ["S2", "S3", "S4", "S6", "S7", "S8", "S9", "SJ"]}
    assert fallback(_view(1, PLAY)) == {"type": "play", "cards": ["S2"]}


def test_views_are_spread_and_actions_are_not_held_back_by_them(monkeypatch):
    now = 0.0
    starts = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def handle(method, path, params, body):
        starts.append((path.rsplit("/", 1)[1], now))
        return 200, {"rev": len(starts)}, {}

    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: now))
    client = Client("key", opener=FakeServer(handle), sleep=sleep)
    gap, window_a = transport.VIEW_GAP_S, transport.ACTION_WINDOW_S
    for i in range(12):
        client.view("g_1", after_rev=i)
    views = [t for kind, t in starts]
    assert views == pytest.approx([i * gap for i in range(12)])
    # 12 views fit no 2 s window more than 10 at a time, with room to spare
    assert all(views[i + 10] - views[i] >= transport.VIEW_WINDOW_S for i in range(2))
    t0 = now
    for i in range(6):
        client.act("g_2", i, {"type": "pass"})
    acts = [t for kind, t in starts if kind == "action"]
    assert acts == pytest.approx([t0] * 5 + [t0 + window_a])
    client.view("g_2")  # the gap since the last view has long passed
    assert starts[-1][1] == pytest.approx(t0 + window_a)


@pytest.mark.parametrize("retry_after, expected", [(0, transport.ACTION_WINDOW_S), (3, 3.75)])
def test_retries_consume_slots_and_waits_overlap(monkeypatch, retry_after, expected):
    now = 0.0
    starts = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def handle(method, path, params, body):
        starts.append(now)
        if len(starts) == 5:
            return err(429, "rate_limited", retry_after=retry_after)
        return 200, {"ok": True}, {}

    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(transport.random, "uniform", lambda low, high: high)  # the most jitter
    client = Client("key", opener=FakeServer(handle), sleep=sleep)
    for rev in range(5):
        client.act("g_1", rev, {"type": "pass"})
    assert starts == pytest.approx([0] * 5 + [expected])


def test_long_waits_are_logged(monkeypatch, caplog):
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    answers = [err(429, "rate_limited", retry_after=600), (200, {"games": []}, {})]
    monkeypatch.setattr(transport, "time", SimpleNamespace(monotonic=lambda: now))
    client = Client("key", opener=FakeServer(lambda *_: answers.pop(0)), sleep=sleep)
    with caplog.at_level("WARNING", logger="open_shengji"):
        client.active_games()
    assert "waiting 6" in caplog.text
