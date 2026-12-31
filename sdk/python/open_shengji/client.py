"""HTTP client for the Open Shengji ladder API (see SPEC.md). Standard library only."""

from __future__ import annotations

import contextlib
import http.client
import json
import logging
import math
import random
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypedDict, cast

from .types import Action, SeatView, as_object

DEFAULT_BASE_URL = "https://playshengji.com/api/ladder"
USER_AGENT = "open-shengji-python/0.1"
LONG_POLL_S = 25.0
# The server allows 10 views per 2 s and 5 actions per 1 s per bot. The
# client keeps each window about 10% longer, so requests that start inside
# the limit still arrive inside it when network delay varies.
VIEW_WINDOW_S = 2.25
ACTION_WINDOW_S = 1.15
# Views also start at least this far apart. Spreading them evenly, instead
# of spending the window in a burst and then stalling for most of it, bounds
# how long a newly opened decision waits for the next view.
VIEW_GAP_S = VIEW_WINDOW_S / 10
# A view retry backs off at most this long: a decision can open while it
# waits, and that decision's clock is already running. A server's
# ``Retry-After`` is honoured in full, since an earlier view is refused.
VIEW_MAX_SLEEP_S = 2.5
# a wait this long is logged, so a rate-limited step never looks hung
NOTICE_WAIT_S = 5.0

log = logging.getLogger("open_shengji")

# The refusal codes of the spec. ``LadderError`` prints these and nothing else
# a server sent, so an odd or hostile server cannot put its own text, or the
# key it was sent, on the screen or in a log.
CODES = frozenset("""bad_action bad_request unauthorized not_seated owner_required not_found forfeit_cooldown not_your_turn
    stale_rev game_over body_too_large illegal_action rate_limited ladder_disabled ladder_paused""".split())
# The engine's reasons for an illegal move (SPEC.md), with # for a number.
ILLEGAL = frozenset(("You don't hold those cards.", "A lead must be a single suit (throws included).", "Must play exactly # card(s).",
                     "You must follow suit.", "You must play all your cards of the led suit.", "You must play pairs from the led suit.",
                     "You must follow with a tractor of # pairs.", "Declarations are closed.", "Not a valid (stronger) declaration.",
                     "Nothing to pass on.", "Bury exactly # cards.", "Not your turn."))
# what a key may hold; anything else would break the header it is sent in
KEY_TEXT = re.compile(r"[\x21-\x7e]+")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API never redirects, and following one would send the key along,
    to any address. A redirect is reported as an HTTP error instead."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


open_url = urllib.request.build_opener(NoRedirect).open


class QueueStatus(TypedDict):
    queued: bool
    paused: bool
    forfeit_cooldown_until: int | None
    position: int | None


def queue_status_of(profile: Mapping[str, Any]) -> QueueStatus:
    """The queue flags, place in line (or None) and cooldown expiry from a ``/bots/me`` body; ``KeyError``
    or ``ValueError`` when they are missing or malformed."""
    queue = profile["queue"]
    until = profile["forfeit_cooldown_until"]
    if type(queue["paused"]) is not bool or type(queue["queued"]) is not bool:
        raise ValueError("invalid queue flags")
    if until is not None and (type(until) is not int or until <= 0):
        raise ValueError("invalid forfeit_cooldown_until")
    position = queue.get("position")
    return {"queued": queue["queued"], "paused": queue["paused"], "forfeit_cooldown_until": until,
            "position": position if type(position) is int else None}


class LadderError(Exception):
    """A refusal from the server, or a failure to reach it (``status`` 0).
    ``status`` is the HTTP status, ``code`` the spec's error code or
    ``http_error``, and ``message`` a short text that is safe to print.
    ``body`` is the whole ``error`` object as the server sent it, with its own
    message and fields such as ``attempts_left`` and ``reason``: check it
    before use, and don't print it."""

    def __init__(self, status: int, code: str, message: str, body: Mapping[str, Any] | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.body: dict[str, Any] = dict(body or {})
        self.retry_after = retry_after


class OutOfTime(LadderError):
    """A request gave up because its next attempt could not start before
    its ``not_after`` instant. ``last`` is the refusal that asked for the
    wait, or None when the client's own pacing did."""

    def __init__(self, last: LadderError | None) -> None:
        detail = f" (last refusal: {last.status} {last.code})" if last is not None else ""
        super().__init__(0, "out_of_time", "no time left before the deadline" + detail)
        self.last = last


@dataclass(frozen=True)
class Registration:
    bot_id: str
    name: str
    api_key: str


@dataclass
class Retry:
    """How failed requests are retried.

    ``429 rate_limited`` waits for ``Retry-After``. ``503 ladder_paused``
    (a table starting or resuming), 502/504 and network errors back off
    exponentially with jitter, from ``base_s`` up to ``max_s``. Anything
    else raises ``LadderError`` at once.
    """

    attempts: int = 8
    base_s: float = 0.5
    max_s: float = 30.0

    def backoff(self, attempt: int) -> float:
        return min(self.max_s, self.base_s * 2**attempt) * (0.5 + random.random() / 2)


class _Window(deque[float]):
    """When the latest requests started, for a rate limit: at most ``count`` start in any ``seconds``, each at least
    ``gap_s`` after the last. ``max_backoff_s`` bounds the wait before a retry that the server did not ask for."""

    def __init__(self, count: int = 0, seconds: float = 0.0, *, gap_s: float = 0.0, max_backoff_s: float = math.inf) -> None:
        super().__init__(maxlen=count)
        self.seconds, self.gap_s, self.max_backoff_s = seconds, gap_s, max_backoff_s

    def wait(self) -> float:
        if not self:
            return 0.0
        now = time.monotonic()
        full = len(self) == self.maxlen
        return max(0.0, self[-1] + self.gap_s - now, self[0] + self.seconds - now if full else 0.0)


@dataclass(frozen=True)
class _Call:
    """One API request and how to send it. ``attempts`` and ``timeout_s`` default to the client's own."""

    method: str
    path: str
    body: Mapping[str, object] | None = None
    params: Mapping[str, str] | None = None
    auth: bool = True
    idempotent: bool = True
    timeout_s: float | None = None
    attempts: int | None = None
    window: _Window = field(default_factory=_Window)
    not_after: float = math.inf

    def can_retry(self, exc: LadderError) -> bool:
        if exc.code == "network_error":
            return self.idempotent
        return exc.code == "ladder_paused" or exc.status in (429, 502, 504)


class Client:
    """One bot's connection to the ladder.

    ``key`` is the bot's API key (``osj_…``); it is only needed for the
    routes the spec marks *key*. ``sleep`` and ``opener`` exist for tests.
    """

    def __init__(self, key: str | None = None, *, base_url: str = DEFAULT_BASE_URL, retry: Retry | None = None,
                 timeout_s: float = 10.0, sleep: Callable[[float], None] = time.sleep,
                 opener: Callable[..., Any] = open_url) -> None:
        self.key = key
        self.base_url = base_url.rstrip("/")
        self.retry = retry or Retry()
        self.timeout_s = timeout_s
        self._sleep = sleep
        self._open = opener
        self._views = _Window(10, VIEW_WINDOW_S, gap_s=VIEW_GAP_S, max_backoff_s=VIEW_MAX_SLEEP_S)
        self._actions = _Window(5, ACTION_WINDOW_S)
        # when a 429's Retry-After ends, for each route that got one
        self._shut: dict[str, float] = {}
        # whether the caller's last word on the queue was to leave it
        self.left_queue = False
        # whether the server has confirmed it: until then a table may still be made
        self.leave_confirmed = False
        # whether it is known that the bot has no seat and cannot get one: it
        # left the queue, and a look after that found no game (set by ``run``)
        self.settled = False
        self._queue_lock = threading.Lock()

    # ------------------------------------------------------------ bots
    def register(self, name: str, description: str = "") -> Registration:
        """Register a new bot and keep its key on this client. The key is
        shown only once: store it. Registration is not retried after a
        network error, since it could have gone through."""
        body = self._request(_Call("POST", "/bots", {"name": name, "description": description}, auth=False,
                                   idempotent=False))
        self.key = body["api_key"]
        return Registration(bot_id=body["bot"]["id"], name=body["bot"]["name"], api_key=body["api_key"])

    def rotate_key(self, bot_id: str) -> str:
        """A new key for this bot; the old one stops working at once."""
        body = self._request(_Call("POST", f"/bots/{bot_id}/rotate-key", {}, idempotent=False))
        self.key = body["api_key"]
        return str(body["api_key"])

    def me(self, *, attempts: int | None = None) -> dict[str, Any]:
        """The bot's own record. ``attempts`` overrides the client's retry count."""
        return self._request(_Call("GET", "/bots/me", attempts=attempts))

    def bot(self, bot_id: str) -> dict[str, Any]:
        """A bot's public page: its published ``standing`` and recent games."""
        return self._request(_Call("GET", f"/bots/{_quote(bot_id)}", auth=False))

    def queue_status(self) -> QueueStatus:
        """Return the queue flags, the bot's place in line from 1 (None while it is
        not waiting) and its cooldown expiry in Unix seconds."""
        return queue_status_of(self.me())

    # ------------------------------------------------------------ games
    def join_queue(self) -> dict[str, Any]:
        self.left_queue = self.leave_confirmed = self.settled = False
        return _confirmed(self._request(_Call("POST", "/queue", {})), queued=True)

    def leave_queue(self) -> dict[str, Any]:
        self.left_queue = True
        return self.send_leave()

    def send_leave(self, *, attempts: int | None = None, timeout_s: float | None = None) -> dict[str, Any]:
        """Leave the queue without ending ``run``, which joins again if another game is wanted."""
        with self._queue_lock:  # sent after any rejoin under way, so the leave is the last word
            answer = _confirmed(self._request(_Call("DELETE", "/queue", attempts=attempts, timeout_s=timeout_s)), queued=False)
            self.leave_confirmed = True
            return answer

    def rejoin_queue(self) -> bool:
        """Join in one attempt with no retries, for ``run``. False, sending
        nothing, once ``leave_queue`` was called."""
        with self._queue_lock:
            if self.left_queue:
                return False
            self.leave_confirmed = self.settled = False
            _confirmed(self._request(_Call("POST", "/queue", {}, attempts=1)), queued=True)
            return True

    def active_games(self, *, attempts: int | None = None) -> list[dict[str, Any]]:
        games = as_object(self._request(_Call("GET", "/games/active", attempts=attempts))).get("games")
        # an answer that is not a proper list must not read as "no games"
        listed = [as_object(game) for game in cast("list[object]", games if isinstance(games, list) else [None])]
        if not all(isinstance(game.get(name), str) for game in listed for name in ("id", "status")):
            raise LadderError(0, "http_error", "no proper answer")
        return listed

    def view(self, game_id: str, *, after_rev: int | None = None, wait_s: float = LONG_POLL_S) -> SeatView:
        """The seat view. With ``after_rev`` the server holds the request
        until ``rev`` passes it or ``wait_s`` runs out. The client paces
        view and action requests separately, across games and retries, to
        stay inside the server's limits."""
        path = f"/games/{_quote(game_id)}/view"
        if after_rev is None:
            return self._request(_Call("GET", path, window=self._views))
        return self._request(_Call("GET", path, params={"after_rev": str(after_rev), "wait": f"{wait_s:g}"},
                                   timeout_s=self.timeout_s + wait_s, window=self._views))

    def act(self, game_id: str, rev: int, action: Action, *, not_after: float | None = None) -> dict[str, Any]:
        """Submit one action. Safe to retry: the server answers a repeated
        ``(rev, action)`` with the stored result and ``duplicate: true``.
        ``not_after`` is a ``time.monotonic()`` instant. An attempt that
        needs no wait is always sent; one that would have to wait past
        ``not_after`` (for a rate limit, a backoff or the client's own
        pacing) is not sent, and ``OutOfTime`` is raised instead."""
        return self._request(_Call("POST", f"/games/{_quote(game_id)}/action", {"rev": rev, "action": action},
                                   window=self._actions, not_after=math.inf if not_after is None else not_after))

    # ------------------------------------------------------------ public
    def replay(self, game_id: str) -> dict[str, Any]:
        return self._request(_Call("GET", f"/games/{_quote(game_id)}/replay", auth=False))

    def info(self) -> dict[str, Any]:
        return self._request(_Call("GET", "/info", auth=False))

    def leaderboard(self) -> dict[str, Any]:
        return self._request(_Call("GET", "/leaderboard", auth=False))

    # ------------------------------------------------------------ transport
    def _request(self, call: _Call) -> Any:
        attempts = call.attempts or self.retry.attempts
        if attempts == 1 and self.shut_for(call.method, call.path) > 0:   # no time to wait here, and too early to ask
            raise LadderError(429, "rate_limited", "rate limited", retry_after=self.shut_for(call.method, call.path))
        attempt = 0
        wait = 0.0
        last: LadderError | None = None
        while True:
            request = self._build(call)
            # Record every attempt. Backoff and rate-limit waits overlap.
            wait = max(wait, call.window.wait())
            if wait > 0 and time.monotonic() + wait > call.not_after:
                raise OutOfTime(last) from last
            if wait >= NOTICE_WAIT_S:
                log.warning("%s %s: waiting %.0f s before retrying (attempt %d)", call.method, call.path, wait, attempt + 1)
            if wait > 0:
                self._sleep(wait)
            call.window.append(time.monotonic())
            try:
                return self._once(request, call.timeout_s or self.timeout_s)
            except LadderError as exc:
                last = exc
                if exc.status == 429 and exc.retry_after is not None:
                    self._shut[f"{call.method} {call.path}"] = time.monotonic() + exc.retry_after
                if attempt + 1 >= attempts or not call.can_retry(exc):
                    raise
                wait = self._retry_wait(exc, attempt, call.window.max_backoff_s)
            attempt += 1

    def shut_for(self, method: str, path: str) -> float:
        """Seconds until the server's ``Retry-After`` lets this route be asked again."""
        return max(0.0, self._shut.get(f"{method} {path}", 0.0) - time.monotonic())

    def _retry_wait(self, exc: LadderError, attempt: int, max_backoff_s: float) -> float:
        if exc.status != 429:
            return min(self.retry.backoff(attempt), max_backoff_s)
        if exc.retry_after is None:
            return self.retry.backoff(attempt)
        # Retry-After is a floor: the server refuses an earlier attempt.
        # A little jitter, so bots refused together do not retry together.
        return exc.retry_after + random.uniform(0, min(1.0, exc.retry_after / 4))

    def _build(self, call: _Call) -> urllib.request.Request:
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        data = None
        if call.body is not None:
            data = json.dumps(call.body).encode()
            headers["Content-Type"] = "application/json"
        if call.auth:
            if not self.key:
                raise ValueError("this route needs an API key: pass key= or call register() first")
            if not KEY_TEXT.fullmatch(self.key):
                raise ValueError("the API key holds spaces or odd characters")
            headers["Authorization"] = f"Bearer {self.key}"
        query = f"?{urllib.parse.urlencode(call.params)}" if call.params else ""
        return urllib.request.Request(self.base_url + call.path + query, data=data, headers=headers, method=call.method)

    def _once(self, request: urllib.request.Request, timeout_s: float) -> Any:
        try:
            with self._open(request, timeout=timeout_s) as response:
                raw = response.read()
        except urllib.error.HTTPError as err:
            raise _error_from(err) from None
        except http.client.HTTPException as exc:   # its text can quote what the server sent
            raise LadderError(0, "network_error", f"no proper answer: {type(exc).__name__}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise LadderError(0, "network_error", str(exc) or f"no proper answer: {type(exc).__name__}") from None
        return json.loads(raw) if raw else {}


def _confirmed(answer: object, *, queued: bool) -> dict[str, Any]:
    """The answer to a join or a leave, if it says that it worked."""
    body = as_object(answer)
    if body.get("queued") is not queued:
        raise LadderError(0, "http_error", "no proper answer")
    return body


def _quote(part: str) -> str:
    return urllib.parse.quote(part, safe="")


def _error_from(err: urllib.error.HTTPError) -> LadderError:
    payload: object = None
    with contextlib.suppress(ValueError, OSError, http.client.HTTPException, RecursionError):
        payload = json.loads(err.read())
    error = as_object(as_object(payload).get("error"))
    code, said = str(error.get("code")), str(error.get("message"))
    code = code if code in CODES else "http_error"
    reason = said if re.sub(r"[0-9]{1,2}", "#", said) in ILLEGAL else code.replace("_", " ")
    return LadderError(err.code, code, reason, error, _seconds(err.headers.get("Retry-After") if err.headers else None))


def _seconds(header: str | None) -> float | None:
    try:
        seconds = float(header or "")
    except ValueError:
        return None
    return max(0.0, seconds) if math.isfinite(seconds) else None
