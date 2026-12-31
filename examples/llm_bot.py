"""A bot that asks a language model for its moves. Bring your own model.

The model gets the rules and what its seat can see, and answers with cards. It
gets no strategy advice. This file checks every answer with the rules engine
before it is sent. If the model is late, wrong or unavailable, the bot makes a
legal fallback move and logs it as one.

Pick a model with ``--model KIND:NAME``:

    anthropic:claude-opus-5-6    Anthropic's API; the key is read from ANTHROPIC_API_KEY
    openai:gpt-6.3-astra         OpenAI's API; the key is read from OPENAI_API_KEY
    openai:my-local-model        any compatible server, with OPENAI_BASE_URL set
    claude:claude-opus-5-6       the ``claude`` command, with its own login
    codex:gpt-6.3-astra          the ``codex`` command, with its own login

Measure one round on your own machine, then play:

    python examples/llm_bot.py --model KIND:NAME --tokens 200000 --practice
    python examples/llm_bot.py --register "My LLM Bot" --save-env
    python examples/llm_bot.py --model KIND:NAME --tokens 5000000 --games 1

For any other model, write a class with ``ask(rules, table, timeout_s)`` that
returns a ``Reply``, and pass it to ``LLMBot``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "examples") not in sys.path:
    sys.path.append(str(ROOT / "examples"))

from greedy_bot import GreedyBot, ordering_of  # noqa: E402

from open_shengji import Action, Client, LadderError, View, fallback, run  # noqa: E402
from open_shengji import cli as sdk_cli  # noqa: E402
from open_shengji.client import KEY_TEXT, open_url  # noqa: E402
from open_shengji.progress import Progress  # noqa: E402
from open_shengji.types import LastView, Trick, as_object  # noqa: E402
from shengji_engine.legal import IllegalPlay, check_in_hand, validate_follow, validate_lead  # noqa: E402

log = logging.getLogger("llm_bot")

SDK_MARGIN_S = 3.0       # the SDK cuts a bot off this long before the ladder's deadline
MARGIN_S = 1.5           # this bot answers this long before the SDK would cut it off
MIN_CALL_S = 5.0         # with less time than this left, a call is not worth starting
TRIES = 3                # calls for one decision: the first, then corrections or retries
MAX_OUTPUT_TOKENS = 4000
API_OVERHEAD = 300       # room for the few tokens an API adds around the text
NOTES_CHARS = 1000
DEAL_CALL_S = 20.0       # a call during the deal runs in the background for at most this long
DEAL_WAIT_S = 0.25       # how long one look at the deal waits for it (the SDK allows 1.5 s)
DEAL_ASKS = 4            # calls while the cards are being dealt, at most (the final window comes on top)
DEAL_NEWS = 8            # ask again about the same call once the hand has grown by this many cards
REST_AFTER, REST_S = 3, 60.0   # after this many failed decisions in a row, leave the model alone this long
ROUNDS_PER_GAME = (12, 45)   # early ladder games took 12 to 29 rounds; greedy against greedy offline takes 43 on average
OTHER_ROUND_S = 60.0     # a ladder round's time apart from this bot's thinking: the deal, and quick opponents
MAX_FALLBACK_SHARE = 0.2  # play no further game once more of a game's decisions than this were fallback moves
LATE = "no answer in time"
GAME_TOKENS = 3_000_000  # room to keep for one game until a finished game shows the real figure

RULES = """\
You are playing Sheng Ji (also called Tractor), a card game for two partnerships, through a program. You play one seat, for your partnership. Use only the information you are given. Reply with the requested JSON object only.

Cards. Two 54-card decks. A card code is a suit (S, H, D, C) and a rank (2 to 10, J, Q, K, A); BJ is the big joker and LJ the little joker. A code can appear twice. Seats 0 and 2 are partners against seats 1 and 3; play passes 0, 1, 2, 3, 0. A 5 is worth 5 points, a 10 or a K 10 points, 200 in all.

The deal and calling trump. Each seat is dealt 25 cards, one at a time, and 8 more form the kitty. The trump rank of the round is the level of the banker's partnership. A seat may call trump at any time in the deal, by showing cards it holds: one card of the trump rank (strength 1) or two identical ones (strength 2) make that suit trump; two LJ (strength 3) or two BJ (strength 4) make the round no-trump. A call must be stronger than the one standing, and the last call stands. After the deal the seats are asked in turn, from seat 0, to call or pass, until all four have passed in a row; so a seat that passed is asked again if another seat calls. The cards shown stay in the caller's hand. If nobody calls, the first card of the kitty that is not a joker sets the trump suit. In the first round of a game there is no banker yet: the seat whose call stands becomes banker, or seat 0 if nobody calls. In later rounds the banker is known before the deal, and calling does not change it.

The kitty. The banker takes the 8 kitty cards, then buries any 8 cards face down, and leads the first trick. The winner of a trick leads the next. The banker's partnership defends and the other partnership attacks.

Trump order, high to low: BJ, LJ, the trump-rank card of the trump suit, the trump-rank cards of the other suits (equal to each other), then the other cards of the trump suit from A down to 2. In no-trump only the jokers and the trump-rank cards are trumps: BJ, LJ, then the four trump-rank cards, equal to each other. All trumps form one suit, whatever suit is printed on them. In the other suits cards rank from A down to 2, without the trump rank.

Leading. A lead is a single, a pair (two identical cards), a tractor (two or more pairs of one suit at adjacent places in the order above, where the trump rank is skipped in the other suits; pairs of equal rank are not adjacent) or a throw (several of these together from one suit). A throw stands only if no other single hand can beat any of its parts in that suit with a part of the same kind. If one can, the leader must play a beaten part instead, and everyone sees the cards that were tried.

Following. A follower plays as many cards as the lead. If you hold fewer cards of the led suit than the lead has, you must play every one of them and fill with any other cards. Otherwise all your cards must be from the led suit, and must include as many pairs as you hold there, up to the number of pairs in the lead (a tractor of two pairs counts as two). If the lead is one tractor and nothing else, and you hold a tractor of that length in the suit, you must play one. A throw that contains a tractor asks only for pairs.

Winning a trick. A trick is won by the highest play that matches the shape of the lead in the led suit, or by the highest all-trump play that matches the shape. Plays of several parts are compared by the top card of their longest part. On a tie the earlier play wins. Only the first play is the lead: two seats that each play one CK have played two singles, not a pair.

Scoring. attacker_points counts the points in tricks the attackers won. If the attackers win the last trick, they also score the points in the buried cards times 2 times the number of cards in that trick's lead. With 80 or more points the attackers win the round and the seat after the banker is the next banker; they go up 0 levels from 80 points, 1 from 120, 2 from 160, 3 from 200, and one more for each further 40. Below 80 the banker's partnership wins and the banker's partner is the next banker; they go up 1 level, 2 if the attackers have under 40, 3 if they have 0. Levels run from 2 to A and stop at A. A partnership wins the game by winning a round as the banker's side while its level is A.

What you are shown. A JSON object about your seat. tricks lists the finished tricks and trick is the current one; in both, plays maps each seat to its cards, in the order played. failed_throws lists every throw refused so far this round: the trick it was in (counted from 0), the seat, the cards it tried and the cards it had to play. your_notes is what you wrote for yourself earlier in this round; nobody else sees it, and the table overrides it when they disagree. If refused is not empty, those answers of yours were not accepted, for the reasons given, and you must choose again.

Reply with one JSON object and nothing else: {"cards": [card codes], "notes": "short notes for your own later turns this round"}. You have about 20 seconds.
"""

Task = Literal["deal", "final", "bury", "lead", "follow"]
TASKS: dict[Task, str] = {
    "deal": "The deal is still going on. Call trump now with one of your_calls, or answer with an empty cards list to stay silent for now. You will be asked again if you get a new call, and after the deal if you still have one.",
    "final": "The deal is over, and it is your turn in the final round of calling. Call trump with one of your_calls, or answer with an empty cards list to pass.",
    "bury": "You are the banker, and your hand includes the kitty. Choose exactly 8 cards to bury.",
    "lead": "You lead this trick. Choose the cards to play.",
    "follow": "You follow in this trick. Choose the cards to play, as many as were led: {n}.",
}


# ------------------------------------------------------------------ models
@dataclass
class Reply:
    """What a model said. Leave the token counts at None if you don't have
    them, and the bot will guess them from the length of the text."""

    text: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    model: str | None = None


class Model(Protocol):
    """Send text, get text back. ``rules`` is the same every time, so a
    provider can cache it; ``table`` is the situation and the question.

    Two optional attributes help the token budget. ``overhead`` is the most
    tokens the provider adds to the text. ``capped`` is True only if the
    provider itself stops an answer at ``MAX_OUTPUT_TOKENS``; without it the
    budget is a target that one long answer can pass."""

    def ask(self, rules: str, table: str, timeout_s: float) -> Reply: ...


class ModelError(Exception):
    """A call that gave no answer. The message is safe to print: it never
    holds a key or a server's own words.

    ``permanent``: asking again cannot help (a bad key, no credit).
    ``free``: the provider refused the request, so no tokens were used.
    ``retry_after``: seconds the provider asked us to wait."""

    def __init__(self, message: str, *, permanent: bool = False, free: bool = False, retry_after: float = 1.0) -> None:
        super().__init__(message)
        self.permanent, self.free, self.retry_after = permanent, free, retry_after

    @property
    def why(self) -> str:
        return "late" if str(self) == LATE else "unavailable"


def _clean_key(name: str, key: str) -> str:
    if not KEY_TEXT.fullmatch(key):
        raise SystemExit(f"{name} holds spaces or odd characters. Copy it again.")
    return key


def _key(name: str, *, required: bool) -> str | None:
    key = os.environ.get(name, "").strip()
    if key:
        return _clean_key(name, key)
    if required:
        raise SystemExit(f"Set {name} in the environment first.")
    return None


def _safe_url(name: str, url: str, *, secret: bool) -> str:
    """``url``, if a secret may be sent there: https, or this machine."""
    parts = None
    with contextlib.suppress(ValueError):
        parts = urllib.parse.urlsplit(url)
    if parts is None or parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        raise SystemExit(f"{name} must be an http:// or https:// address without a user name.")
    if secret and parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise SystemExit(f"{name} is not https, so a key would travel in the open. Use https.")
    return url.rstrip("/")


def _base_url(name: str, default: str, key: str | None) -> str:
    return _safe_url(name, os.environ.get(name) or default, secret=bool(key))


# The error labels the providers document. Any other label is not repeated,
# since a server could put anything there.
ERROR_LABELS = frozenset("""invalid_request_error authentication_error billing_error permission_error not_found_error
    request_too_large rate_limit_error timeout_error api_error overloaded_error invalid_api_key insufficient_quota
    rate_limit_exceeded model_not_found context_length_exceeded unsupported_parameter unsupported_value server_error""".split())


def post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout_s: float, *,
              free_529: bool = False) -> dict[str, Any]:
    """POST and return the JSON answer. A failure becomes a ``ModelError``
    with the status and the provider's error type, never its message, which
    can quote part of a key."""
    request = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
    try:
        with open_url(request, timeout=timeout_s) as response:
            answer = json.loads(response.read(4_000_000))
    except urllib.error.HTTPError as err:
        raise _refusal(err, free_529=free_529) from None
    except (OSError, ValueError) as err:
        cause = err.reason if isinstance(err, urllib.error.URLError) else err
        if isinstance(cause, TimeoutError):
            raise ModelError(LATE) from None
        if cause is err:
            raise ModelError(f"broken answer ({type(err).__name__})") from None
        never_sent = isinstance(cause, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError))
        raise ModelError(f"cannot connect ({type(cause).__name__})", free=never_sent) from None
    if not isinstance(answer, dict):
        raise ModelError("broken answer (not an object)")
    return as_object(cast("object", answer))


def _refusal(err: urllib.error.HTTPError, *, free_529: bool) -> ModelError:
    error: dict[str, Any] = {}
    with contextlib.suppress(ValueError, OSError, RecursionError):
        error = as_object(as_object(json.loads(err.read(100_000))).get("error"))
    kind = next((label for label in map(str, (error.get("code"), error.get("type"))) if label in ERROR_LABELS), "")
    wait = 1.0
    with contextlib.suppress(ValueError):
        wait = max(0.0, float(err.headers.get("Retry-After") or 1))
    permanent = err.code in (301, 302, 303, 307, 308, 400, 401, 402, 403, 404) or kind == "insufficient_quota"
    # a gateway's 5xx can follow work that was billed
    free = (err.code < 500 and err.code != 408) or (err.code == 529 and free_529)
    return ModelError(f"HTTP {err.code} {kind}".strip(), permanent=permanent, free=free, retry_after=wait)


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _sum(counts: list[int | None]) -> int | None:
    known = [n for n in counts if n is not None]
    return sum(known) if known and len(known) == len(counts) else None


def _total(usage: object, name: str, *extra: str) -> int | None:
    """``usage[name]`` plus any ``extra`` counts it has, or None if one of
    them is not a proper count. An absent or null extra is zero."""
    row = as_object(usage)
    return _sum([_count(row.get(name)), *(_count(row[n]) for n in extra if row.get(n) is not None)])


class AnthropicModel:
    """Anthropic's Messages API."""

    HOME = "https://api.anthropic.com"
    overhead = API_OVERHEAD

    def __init__(self, name: str, effort: str | None) -> None:
        self.name, self.effort = name, effort
        self._secret = _key("ANTHROPIC_API_KEY", required=True)
        base = _base_url("ANTHROPIC_BASE_URL", self.HOME, self._secret)
        self.url, self.capped = base + "/v1/messages", base == self.HOME

    def ask(self, rules: str, table: str, timeout_s: float) -> Reply:
        body: dict[str, Any] = {
            "model": self.name, "max_tokens": MAX_OUTPUT_TOKENS,
            "system": [{"type": "text", "text": rules, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": table}]}
        if self.effort:
            body["output_config"] = {"effort": self.effort}
        answer = post_json(self.url, {"x-api-key": self._secret or "", "anthropic-version": "2026-10-21"}, body, timeout_s,
                           free_529=self.capped)   # Anthropic's own "overloaded" comes before any work
        content = answer.get("content")
        blocks = [as_object(block) for block in cast("list[object]", content)] if isinstance(content, list) else []
        text = "".join(str(block.get("text")) for block in blocks if block.get("type") == "text")
        usage = answer.get("usage")
        return Reply(text, _total(usage, "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"),
                     _total(usage, "output_tokens"), answer.get("model"))


class OpenAIModel:
    """OpenAI's Chat Completions API, or a server that speaks the same
    language (Ollama, vLLM, LM Studio and others) at ``OPENAI_BASE_URL``."""

    HOME = "https://api.openai.com/v1"
    overhead = API_OVERHEAD

    @classmethod
    def is_openai(cls) -> bool:
        return (os.environ.get("OPENAI_BASE_URL") or cls.HOME).rstrip("/") == cls.HOME

    def __init__(self, name: str, effort: str | None) -> None:
        self.name, self.effort = name, effort
        self.own = self.capped = self.is_openai()
        self._secret = _key("OPENAI_API_KEY", required=self.own)
        self.url = _base_url("OPENAI_BASE_URL", self.HOME, self._secret) + "/chat/completions"

    def ask(self, rules: str, table: str, timeout_s: float) -> Reply:
        # Compatible servers often know only the older names.
        body: dict[str, Any] = {
            "model": self.name, ("max_completion_tokens" if self.own else "max_tokens"): MAX_OUTPUT_TOKENS,
            "messages": [{"role": "developer" if self.own else "system", "content": rules},
                         {"role": "user", "content": table}]}
        if self.effort:
            body["reasoning_effort"] = self.effort
        headers = {"Authorization": f"Bearer {self._secret}"} if self._secret else {}
        answer = post_json(self.url, headers, body, timeout_s)
        try:
            text = answer["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            text = ""
        usage = answer.get("usage")
        return Reply(str(text), _total(usage, "prompt_tokens"), _total(usage, "completion_tokens"), answer.get("model"))


# What a command-line tool may see of the environment. API keys and the ladder
# key are left out, so the tool uses its own login and cannot read them here.
CHILD_ENV = """PATH HOME USER LOGNAME SHELL LANG LC_ALL TMPDIR TEMP TMP XDG_CONFIG_HOME XDG_DATA_HOME CLAUDE_CONFIG_DIR
    CODEX_HOME HTTPS_PROXY HTTP_PROXY NO_PROXY SSL_CERT_FILE USERPROFILE APPDATA LOCALAPPDATA SYSTEMROOT COMSPEC PATHEXT""".split()
LIMIT_WORDS = re.compile(r"usage limit|limit reached|hit your .{0,30}limit|quota", re.I)


class _CommandModel(ABC):
    """A command-line tool, run once per question in an empty folder."""

    program = ""
    overhead = 0            # the most tokens the tool is expected to add of its own
    capped = False          # neither tool takes a limit on the length of an answer
    prompt = "{table}"      # what goes to the command's standard input

    def __init__(self, name: str, effort: str | None) -> None:
        self.name, self.effort = name, effort
        found = shutil.which(self.program)
        if found is None:
            raise SystemExit(f"The {self.program} command is not installed, or not on your PATH.")
        self.path = found

    @abstractmethod
    def command(self, folder: str, rules: str) -> list[str]: ...

    @abstractmethod
    def read(self, out: str) -> Reply: ...

    def ask(self, rules: str, table: str, timeout_s: float) -> Reply:
        env = {k: os.environ[k] for k in CHILD_ENV if k in os.environ}
        env |= {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
        with tempfile.TemporaryDirectory(prefix="card-table-", ignore_cleanup_errors=True) as folder:
            try:
                child = subprocess.Popen(self.command(folder, rules), cwd=folder, env=env, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            except OSError as err:
                raise ModelError(f"cannot start {self.program} ({type(err).__name__})", permanent=True, free=True) from None
            try:
                out, err_out = child.communicate(self.prompt.replace("{rules}", rules).replace("{table}", table).encode(), timeout=timeout_s)
            except subprocess.TimeoutExpired:
                # the tool can have children of its own, all in the session made above
                if hasattr(os, "killpg"):
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
                child.communicate()
                raise ModelError(LATE) from None
        text = out.decode("utf-8", "replace")
        if child.returncode != 0:
            if LIMIT_WORDS.search(text + err_out.decode("utf-8", "replace")):
                raise ModelError(f"{self.program}: the plan's limit is reached", permanent=True)
            raise ModelError(f"{self.program} stopped with code {child.returncode}; run it by hand to see why")
        return self.read(text)


class ClaudeCommand(_CommandModel):
    """``claude -p`` with no tools, project files, settings or memory."""

    program = "claude"
    overhead = 2000

    def command(self, folder: str, rules: str) -> list[str]:  # noqa: ARG002 - the other tool needs the folder
        return [self.path, "-p", "--model", self.name, *(["--effort", self.effort] if self.effort else []),
                "--system-prompt", rules, "--tools", "", "--safe-mode", "--setting-sources", "", "--strict-mcp-config",
                "--disable-slash-commands", "--no-session-persistence", "--output-format", "json"]

    def read(self, out: str) -> Reply:
        try:
            result = json.loads(out)
            text = result["result"]
        except (ValueError, KeyError, TypeError):
            raise ModelError("claude gave no result") from None
        if result.get("is_error") or not isinstance(text, str):
            raise ModelError("claude reported an error", permanent=bool(LIMIT_WORDS.search(str(text))))
        by_model = as_object(result.get("modelUsage"))
        reads = [_total(row, "inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens") for row in by_model.values()]
        writes = [_total(row, "outputTokens") for row in by_model.values()]
        return Reply(text, _sum(reads), _sum(writes), "+".join(sorted(by_model)) or None)


class CodexCommand(_CommandModel):
    """``codex exec`` with the tools that can be switched off switched off. An
    answer that reports using a tool is refused: the seat may use only what it
    is shown. Codex adds text of its own to each question (about 4,000 tokens
    when this was written) and your ``~/.codex/AGENTS.md`` if you have one."""

    program = "codex"
    overhead = 15_000
    prompt = "{rules}\n{table}"   # codex sends its instructions file twice, so the rules are not in it
    OFF = ("shell_tool", "unified_exec", "apps", "plugins", "hooks", "multi_agent", "browser_use", "computer_use",
           "image_generation", "memories")

    def __init__(self, name: str, effort: str | None) -> None:
        super().__init__(name, effort)
        notes = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "AGENTS.md"
        if notes.is_file():
            self.overhead += notes.stat().st_size

    def command(self, folder: str, rules: str) -> list[str]:  # noqa: ARG002 - they go in the prompt
        file = Path(folder) / "instructions.txt"
        file.write_text("You are playing a card game through a program. Reply with the requested JSON object only.", encoding="utf-8")
        settings = {"model_instructions_file": str(file), "project_doc_max_bytes": 0, "include_environment_context": False,
                    "include_permissions_instructions": False, "include_apps_instructions": False,
                    "include_collaboration_mode_instructions": False, "skills.include_instructions": False}
        return [self.path, "exec", "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
                "--sandbox", "read-only", "--no-subagents", "--web-search", "disabled", "-C", folder, "-m", self.name,
                *(["--effort", self.effort] if self.effort else []),
                *(x for k, v in settings.items() for x in ("-c", f"{k}={json.dumps(v)}")),
                *(x for name in self.OFF for x in ("--disable", name)), "-"]

    def read(self, out: str) -> Reply:
        text, usage = None, None
        for line in out.splitlines():
            event: dict[str, Any] = {}
            with contextlib.suppress(ValueError):
                event = as_object(json.loads(line))
            kind, item = str(event.get("type")), as_object(event.get("item"))
            if kind == "turn.completed":
                usage = event.get("usage")
            elif kind.startswith("item.") and item.get("type") == "agent_message":
                text = item.get("text")
            elif kind.startswith("item.") and item.get("type") not in ("reasoning", "error"):
                raise ModelError("codex used a tool, so its answer was not used")
        if not isinstance(text, str):
            raise ModelError("codex gave no answer")
        return Reply(text, _total(usage, "input_tokens"), _total(usage, "output_tokens"))


KINDS: dict[str, Callable[[str, str | None], Model]] = {
    "anthropic": AnthropicModel, "openai": OpenAIModel, "claude": ClaudeCommand, "codex": CodexCommand}


def make_model(spec: str, effort: str | None = None) -> Model:
    """A model from ``KIND:NAME``. ``effort`` is how hard the model thinks,
    in the provider's own words; ``default`` leaves it to the provider."""
    kind, _, name = spec.partition(":")
    if kind not in KINDS or not name:
        raise SystemExit(f"--model is KIND:NAME, where KIND is one of {', '.join(KINDS)}.")
    local = kind == "openai" and not OpenAIModel.is_openai()
    effort = effort or ("default" if local else "medium")
    return KINDS[kind](name, None if effort == "default" else effort)


# ------------------------------------------------------------------ the budget
class OutOfTokens(Exception):
    """The next call could pass the token budget."""


class Meter:
    """Counts tokens, seconds and fallbacks, and holds the token budget.

    A call first sets aside its longest expected size, and does not start if
    that would pass the limit. A call that ends without a proper count is
    charged all of it, unless the provider refused the request outright. A
    call that turns out larger raises what later calls set aside."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.tokens = self.held = self.guessed = self.calls = self.failed = self.refused = self.decisions = 0
        self.largest = 0             # the largest call so far
        self.other_model = 0         # answers that named another model than the one asked for
        self.seconds = 0.0
        self.fallbacks: Counter[str] = Counter()
        self._lock = threading.Lock()

    @property
    def left(self) -> int:
        with self._lock:
            return self.limit - self.tokens - self.held

    def start(self, size: int) -> int:
        """The tokens set aside for a call, or ``OutOfTokens`` if there is no room."""
        with self._lock:
            size = max(size, self.largest)
            if self.tokens + self.held + size > self.limit:
                raise OutOfTokens
            self.held += size
            self.calls += 1
            return size

    def finish(self, held: int, used: int, *, guess: bool = False, other_model: bool = False) -> None:
        with self._lock:
            self.held -= held
            self.tokens += used
            self.guessed += used * guess
            self.largest = max(self.largest, used)
            self.other_model += other_model

    def line(self) -> str:
        used = self.tokens + self.held
        guessed = f" ({self.guessed + self.held:,} of them estimated)" if self.guessed + self.held else ""
        why = ", ".join(f"{n} {reason}" for reason, n in self.fallbacks.most_common())
        return (f"{self.calls} calls, {used:,} of {self.limit:,} tokens{guessed}, {self.seconds:.0f} s waiting for the model, "
                f"{self.refused} refused answers, {self.failed} failed calls, {sum(self.fallbacks.values())} fallback moves "
                f"in {self.decisions} decisions" + (f" ({why})" if why else "")
                + (f", {self.other_model} answers from another model than the one asked for" if self.other_model else ""))


class Call:
    """One call to the model on its own thread, so a hung one can be left behind."""

    def __init__(self, model: Model, meter: Meter, table: str, timeout_s: float) -> None:
        # a token is at least one byte of text, so the byte count is the most the text can come to
        text_size = len((RULES + table).encode()) + getattr(model, "overhead", API_OVERHEAD)
        held = meter.start(text_size + MAX_OUTPUT_TOKENS)
        self._box: queue.SimpleQueue[Reply | ModelError] = queue.SimpleQueue()

        def work() -> None:
            answer: Reply | ModelError
            used, guess, other = held, True, False
            try:
                answer = model.ask(RULES, table, timeout_s)
                read, wrote = _count(answer.tokens_in), _count(answer.tokens_out)
                if read and wrote is not None and (wrote or not answer.text):
                    used, guess = read + wrote, False
                else:
                    used = max(held, text_size + len(answer.text.encode("utf-8", "replace")))
                asked = getattr(model, "name", None)
                other = isinstance(asked, str) and answer.model is not None and asked.lower() not in answer.model.lower()
            except ModelError as err:
                answer = err
                used = 0 if err.free else held
            except Exception as err:  # noqa: BLE001 - its text could hold anything, so only the type is kept
                answer = ModelError(f"the adapter raised {type(err).__name__}")
            meter.finish(held, used, guess=guess, other_model=other)
            self._box.put(answer)

        threading.Thread(target=work, daemon=True, name="model-call").start()

    def result(self, wait_s: float) -> Reply | None:
        """The answer, or None if there is none yet. Raises the ``ModelError`` of a call that failed."""
        try:
            answer = self._box.get(timeout=max(0.0, wait_s))
        except queue.Empty:
            return None
        if isinstance(answer, ModelError):
            raise answer
        return answer


# ------------------------------------------------------------------ what the model sees and says
@dataclass
class RoundState:
    """What this seat remembers in one round."""

    number: int
    notes: str = ""
    throws: dict[int, dict[str, Any]] = field(default_factory=dict[int, dict[str, Any]])
    considered: set[tuple[str, ...]] = field(default_factory=set[tuple[str, ...]])
    asked_at: int = 0
    deal_asks: int = 0
    pending: Call | None = None


def table_text(view: View, state: RoundState, task: Task, refused: list[dict[str, Any]]) -> str:
    """The question: a list of named fields from this seat's own view. Bot
    names stay out, since anyone can write anything in a name."""
    rnd, you, decision = view["round"], view["you"], view["decision"]
    levels, trick, trump = view["match"]["levels"], rnd["trick"], rnd["trump"]
    shown: dict[str, Any] = {
        "your_seat": you, "partner_seat": (you + 2) % 4, "your_level": levels[you % 2], "their_level": levels[1 - you % 2],
        "round": view["match"]["round_no"], "banker_seat": rnd["banker"], "trump_rank": rnd["trump_rank"],
        "calls": [{"seat": d["seat"], "cards": d["cards"]} for d in rnd["declarations"]], "your_hand": rnd["hand"]}
    if decision["type"] == "declare":
        shown |= {"your_cards_still_to_come": 25 - len(rnd["hand"]), "your_calls": decision["options"]}
    elif trump is not None:
        shown["trump_suit"] = "no-trump" if trump["suit"] == "NT" else trump["suit"]
    if decision["type"] == "bury":
        shown["kitty"] = rnd["kitty"]
    if decision["type"] == "play" and trick is not None:
        shown |= {"cards_left_by_seat": rnd["hand_counts"], "attacker_points": rnd["attacker_points"],
                  "tricks": [{**_plays(t), "winner": t["winner"], "points": t["points"]} for t in rnd["tricks"]],
                  "trick": _plays(trick), "failed_throws": list(state.throws.values())}
        if rnd["buried"]:
            shown["you_buried"] = rnd["buried"]
    shown |= {"your_notes": state.notes, "refused": refused}
    lead = len(trick["plays"][0]["cards"]) if trick and trick["plays"] else 0
    return json.dumps(shown, separators=(",", ":")) + "\n\n" + TASKS[task].format(n=lead)


def _plays(trick: Trick) -> dict[str, Any]:
    return {"plays": {str(play["seat"]): play["cards"] for play in trick["plays"]}}


class Unreadable(IllegalPlay):
    """The reply is not the JSON object that was asked for."""


def parse(text: str) -> tuple[list[str], str | None]:
    """(cards, notes) from a reply, or ``Unreadable``. Text around the object, such as a code fence, is ignored."""
    try:
        value, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
    except (ValueError, RecursionError):
        value = None
    cards, notes = as_object(value).get("cards"), as_object(value).get("notes")
    listed = cast("list[object]", cards if isinstance(cards, list) else [None])
    codes = [card for card in listed if isinstance(card, str)]
    if len(listed) > 33 or len(codes) < len(listed):
        raise Unreadable("Your reply was not the requested JSON object.")
    return [code.strip().upper() for code in codes], notes[:NOTES_CHARS] if isinstance(notes, str) else None


def judge(view: View, cards: list[str]) -> Action:
    """The action these cards make, or ``IllegalPlay`` with the reason."""
    decision, rnd = view["decision"], view["round"]
    if decision["type"] == "declare":
        if not cards:
            return {"type": "pass"}
        if sorted(cards) not in [sorted(option) for option in decision["options"]]:
            raise IllegalPlay("That is not one of your_calls.")
        return {"type": "declare", "cards": cards}
    check_in_hand(rnd["hand"], cards)
    if decision["type"] == "bury":
        if len(cards) != decision["bury_count"]:
            raise IllegalPlay(f"Bury exactly {decision['bury_count']} cards.")
        return {"type": "bury", "cards": cards}
    if rnd["trick"] and rnd["trick"]["plays"]:
        validate_follow(cards, rnd["hand"], rnd["trick"]["plays"][0]["cards"], ordering_of(view))
    else:
        validate_lead(cards, rnd["hand"], [], ordering_of(view))
    return {"type": "play", "cards": cards}


# ------------------------------------------------------------------ the bot
class LLMBot:
    """Asks ``model`` for each real choice, inside ``meter``'s budget.

    With no arguments it reads LLM_BOT_MODEL, LLM_BOT_EFFORT and
    LLM_BOT_TOKENS (a budget for each seat), for ``runner/local.py``."""

    def __init__(self, model: Model | None = None, meter: Meter | None = None) -> None:
        if model is None:
            spec, tokens = os.environ.get("LLM_BOT_MODEL"), os.environ.get("LLM_BOT_TOKENS", "")
            if not spec or not tokens.isdigit():
                raise SystemExit("Set LLM_BOT_MODEL (KIND:NAME) and LLM_BOT_TOKENS (a number) first.")
            model, meter = make_model(spec, os.environ.get("LLM_BOT_EFFORT")), Meter(int(tokens))
        self.model = model
        self.meter = meter or Meter(GAME_TOKENS)
        self.stand_in = GreedyBot()
        self.game_id: str | None = None
        self.seats: dict[int, RoundState] = {}
        self.failures = 0            # decisions in a row that the model did not answer
        self.rest_until = 0.0
        self.dead: str | None = None  # why the model cannot be used again

    # ---------------------------------------------------------------- decisions
    def decide(self, view: View) -> Action:
        began = time.monotonic()
        state = self._state(view)
        decision = view["decision"]
        task: Task
        if decision["type"] == "declare":
            if not view["round"]["deal"]["final"]:
                return self._during_deal(view, decision["options"], state)
            if not decision["options"]:
                return {"type": "pass"}
            task = "final"
        elif decision["type"] == "bury":
            task = "bury"
        else:
            legal = decision["legal"]
            if legal["complete"] and len(legal["actions"]) == 1:
                return {"type": "play", "cards": legal["actions"][0]}
            task = legal["kind"]
        self.meter.decisions += 1
        if self._resting():
            return self._fall_back(view, task, "unavailable")
        deadline_ms = decision.get("deadline_ms")
        seconds = 30.0 if deadline_ms is None else deadline_ms / 1000
        return self._ask(view, state, task, began + seconds - SDK_MARGIN_S - MARGIN_S)

    def _state(self, view: View) -> RoundState:
        """This seat's memory of this round. Seats never share one."""
        if view["game_id"] != self.game_id:
            self.game_id, self.seats = view["game_id"], {}
        number = view["match"]["round_no"]
        state = self.seats.get(view["you"])
        if state is None or state.number != number:
            state = self.seats[view["you"]] = RoundState(number)
        notice = view["round"].get("notice")
        if notice:
            # the view shows a notice for only 8 plays, so keep it for the round
            state.throws[notice["id"]] = {"trick": notice["trick"], "seat": notice["seat"], "tried": notice["attempted"], "played": notice["forced"]}
        return state

    def _ask(self, view: View, state: RoundState, task: Task, until: float) -> Action:
        """The model's answer by ``until``, else a fallback move."""
        refused: list[dict[str, Any]] = []
        why = "late"
        for _ in range(TRIES):
            left = until - time.monotonic()
            if left < MIN_CALL_S:
                break
            cards: list[str] = []
            try:
                cards, notes = parse(self._reply(table_text(view, state, task, refused), left))
                action = judge(view, cards)
            except OutOfTokens:
                why = "out of tokens"
                break
            except IllegalPlay as err:
                self.meter.refused += 1
                why = "malformed" if isinstance(err, Unreadable) else "illegal"
                refused.append({"cards": cards, "reason": str(err)})
            except ModelError as err:
                self._note_failure(err)
                why = err.why
                if err.permanent:
                    break
                time.sleep(max(0.0, min(err.retry_after, until - time.monotonic() - MIN_CALL_S)))
            else:
                state.notes = state.notes if notes is None else notes
                return action
        if why in ("late", "unavailable"):
            self.failures += 1
            if self.failures >= REST_AFTER:
                self.rest_until = time.monotonic() + REST_S
        return self._fall_back(view, task, why)

    def _reply(self, table: str, left: float) -> str:
        call = Call(self.model, self.meter, table, left)
        asked = time.monotonic()
        try:
            answer = call.result(left)
        finally:
            self.meter.seconds += time.monotonic() - asked
        if answer is None:
            raise ModelError(LATE)
        self.failures = 0
        return answer.text

    def _note_failure(self, err: ModelError) -> None:
        self.meter.failed += 1
        log.warning("model call failed: %s", err)
        if err.permanent:
            self.dead = str(err)

    def _resting(self) -> bool:
        return self.dead is not None or time.monotonic() < self.rest_until

    def _fall_back(self, view: View, task: Task, why: str) -> Action:
        """A legal move without the model: pass a call; otherwise the greedy
        example's move, so that a partner is not left with a random one."""
        action: Action = {"type": "pass"}
        if task != "final":
            try:
                action = self.stand_in.decide(view)
                judge(view, action.get("cards", []))
            except Exception:  # noqa: BLE001 - the SDK's own fallback needs no thought at all
                action = fallback(view)
        self.meter.fallbacks[why] += 1
        log.warning("fallback move (%s) at %s: %s", why, task, " ".join(action.get("cards", ["pass"])))
        return action

    # ---------------------------------------------------------------- calling trump
    def _during_deal(self, view: View, options: list[list[str]], state: RoundState) -> Action:
        """The SDK looks in after every card while this seat holds a call, and
        allows 1.5 seconds. So the model is asked in the background, and only
        when a new call has turned up or the hand has grown a lot. Its answer
        is used at the next look, if the call is still open. Silence is always
        legal, and the question comes back in the final window."""
        if state.pending is None:
            state.pending = self._deal_call(view, {tuple(sorted(option)) for option in options}, state)
        try:
            answer = state.pending.result(DEAL_WAIT_S) if state.pending else None
            if answer is None:
                return {"type": "pass"}
            state.pending = None
            cards, notes = parse(answer.text)
            state.notes = state.notes if notes is None else notes
            return judge(view, cards)
        except ModelError as err:
            state.pending = None
            self._note_failure(err)
        except IllegalPlay as err:
            self.meter.refused += 1
            log.warning("no call made during the deal: %s", err)
        return {"type": "pass"}

    def _deal_call(self, view: View, options: set[tuple[str, ...]], state: RoundState) -> Call | None:
        """A new question about calling trump, if there is a reason to ask one."""
        size = len(view["round"]["hand"])
        news = options - state.considered or size - state.asked_at >= DEAL_NEWS
        if not news or state.deal_asks >= DEAL_ASKS or self._resting():
            return None
        state.considered |= options
        state.asked_at = size
        try:
            call = Call(self.model, self.meter, table_text(view, state, "deal", []), DEAL_CALL_S)
        except OutOfTokens:
            state.deal_asks = DEAL_ASKS
            return None
        state.deal_asks += 1
        return call


# ------------------------------------------------------------------ practice and the ladder
def practice(bot: LLMBot, say: Callable[[str], object], seed: int = 1) -> None:
    """One offline round with the model in seat 0 and the greedy example in the others."""
    sys.path.insert(0, str(ROOT))
    from runner.local import LocalTable  # noqa: PLC0415 - only needed here

    names = ["your model", "greedy", "greedy", "greedy"]
    table = LocalTable([bot, GreedyBot(), GreedyBot(), GreedyBot()], names, seed=seed, game_no=0, start_level="2", deadline_s=30.0)
    result = table.play_round()
    side = "won" if result.winner_team == 0 else "lost"
    say(f"One offline round: {side}, attackers scored {result.attacker_points}.")
    say(f"Model: {bot.meter.line()}.")
    meter = bot.meter
    if meter.calls and not meter.fallbacks:
        few, many = ROUNDS_PER_GAME
        minutes = (meter.seconds + OTHER_ROUND_S) / 60
        say(f"Estimate for a full ladder game of {few} to {many} rounds: {meter.tokens * few:,} to {meter.tokens * many:,} tokens "
            f"and {minutes * few:.0f} to {minutes * many:.0f} minutes. One round is a small sample.")
    else:
        say("No estimate: some moves in this round were not the model's.")


class LadderRun:
    """What this bot adds to the SDK's ``run``, which finds seats, plays them
    and leaves the queue: whether to play another game, and what each used."""

    def __init__(self, bot: LLMBot, *, games: int, game_tokens: int, say: Callable[[str], object]) -> None:
        self.bot, self.games, self.game_tokens, self.say = bot, games, game_tokens, say
        self.played = 0
        self.stopping = False
        self.before = (0, 0, 0)   # tokens, decisions and fallback moves when the last game ended
        self.shaky = False        # too much of the last game was not the model's

    def stop(self, client: Client) -> None:
        """Ctrl-C once: play the current game out, or leave the queue if there is none. Twice: quit now."""
        if self.stopping:
            raise KeyboardInterrupt
        self.stopping = client.left_queue = True   # the SDK reads this right before it joins
        self.say("Stopping: a game under way is played to its end first. Ctrl-C again quits at once, which loses the seat.")

    def why_stop(self) -> str | None:
        bot = self.bot
        reasons = {
            "you asked to stop": self.stopping,
            f"{self.played} of {self.games} games played": self.played >= self.games,
            f"the model is unavailable: {bot.dead}": bot.dead is not None,
            "the model stopped answering": bot.failures >= REST_AFTER,
            f"more than {MAX_FALLBACK_SHARE:.0%} of the last game's decisions were fallback moves": self.shaky,
            f"{bot.meter.left:,} tokens left, and a game needs about {self.game_tokens:,}": bot.meter.left < self.game_tokens,
        }
        return next((reason for reason, applies in reasons.items() if applies), None)

    def ended(self) -> None:
        self.played += 1
        meter = self.bot.meter
        now = (meter.tokens, meter.decisions, sum(meter.fallbacks.values()))
        used, decisions, fallbacks = (a - b for a, b in zip(now, self.before, strict=True))
        self.before = now
        self.shaky = fallbacks > MAX_FALLBACK_SHARE * decisions
        if not meter.fallbacks["out of tokens"]:
            self.game_tokens = max(self.game_tokens, used)
        self.say(f"Model: {meter.line()}. This game: {used:,} tokens.")

    def play(self, client: Client) -> None:
        progress = Progress(client.base_url, self.say)

        def game_end(view: LastView) -> None:
            sdk_cli.guarded(progress.game_over)(view)
            self.ended()

        run(client, self.bot, again=lambda: self.why_stop() is None, on_view=sdk_cli.guarded(progress.view), on_game_end=game_end,
            on_waiting=sdk_cli.guarded(progress.waiting), on_position=sdk_cli.guarded(progress.position))
        self.say(f"Done: {self.why_stop()}.")


def _parse_args(argv: list[str] | None, *, has_model: bool) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Play Sheng Ji with a language model.", allow_abbrev=False)
    parser.add_argument("--model", metavar="KIND:NAME", help=f"KIND is one of {', '.join(KINDS)}")
    parser.add_argument("--effort", help="how hard the model thinks, in the provider's words (default medium; "
                                         "'default' sends nothing, as for a compatible server)")
    parser.add_argument("--tokens", type=int, help="the token budget for this run, input and output together")
    parser.add_argument("--games", type=int, help="ladder games to play")
    parser.add_argument("--game-tokens", type=int, default=GAME_TOKENS,
                        help=f"start a game only with this many tokens left (default {GAME_TOKENS:,})")
    parser.add_argument("--practice", action="store_true", help="play one offline round and print what it used")
    parser.add_argument("--url", help="ladder API base URL")
    parser.add_argument("--register", metavar="NAME", help="register a new bot under NAME, and play nothing")
    parser.add_argument("--description", default="", help="with --register: the bot's description")
    parser.add_argument("--save-env", metavar="FILE", nargs="?", const=sdk_cli.ENV_FILE,
                        help=f"with --register: save the ladder key to FILE (default {sdk_cli.ENV_FILE})")
    args = parser.parse_args(argv)
    playing = args.model or args.tokens is not None or args.games is not None or args.practice
    counts = [n for n in (args.tokens, args.games, args.game_tokens) if n is not None]
    if args.register is not None:
        problems = {
            "--register needs a name": not args.register.strip(),
            "--register plays nothing, so it goes without --model, --tokens, --games and --practice": playing}
    else:
        problems = {
            "--save-env and --description go with --register": args.save_env or args.description,
            "choose a model with --model KIND:NAME": not has_model and not args.model,
            "set a budget with --tokens": args.tokens is None,
            "say how many ladder games to play with --games, or use --practice": not args.practice and args.games is None,
            "--tokens, --games and --game-tokens must be at least 1": min(counts) < 1}
    for problem, applies in problems.items():
        if applies:
            parser.error(problem)
    return args


def main(argv: list[str] | None = None, model: Model | None = None) -> int:
    args = _parse_args(argv, has_model=model is not None)
    try:
        settings = dict(os.environ) if args.practice else sdk_cli.load_settings()
        url = args.url or settings.get(sdk_cli.URL_ENV) or sdk_cli.DEFAULT_BASE_URL
        if not args.practice:
            url = _safe_url(f"--url or {sdk_cli.URL_ENV}", url, secret=True)   # registering brings a key back
        if args.register is not None:
            return sdk_cli.main(GreedyBot(), [f"--register={args.register.strip()}", f"--description={args.description}", f"--url={url}",
                                              *([f"--save-env={args.save_env}"] if args.save_env else [])])
        return _start(args, model, settings.get(sdk_cli.KEY_ENV), url)
    except sdk_cli.Stop as err:
        print(err, file=sys.stderr)
        return 1


def _start(args: argparse.Namespace, model: Model | None, key: str | None, url: str) -> int:
    cleaner = sdk_cli.Cleaner(key, *(os.environ.get(n, "").strip() for n in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")))
    sdk_cli.log_to_screen(cleaner, logging.WARNING)

    def say(line: str) -> None:
        # a closed screen, or a signal in the middle of a print, must not end the game
        with contextlib.suppress(OSError, RuntimeError):
            print(cleaner.clean(line).replace("\n", "?"), flush=True)

    model = model or make_model(args.model, args.effort)
    if not getattr(model, "capped", False):
        say("This model's answers have no enforced length limit, so --tokens is a target: one long answer can pass it.")
    bot = LLMBot(model, Meter(args.tokens))
    if args.practice:
        practice(bot, say)
        return 0
    if not key:
        raise sdk_cli.Stop(f"Set {sdk_cli.KEY_ENV}, or register first with --register NAME --save-env.")
    sdk_cli.check_url(url)
    client = Client(_clean_key(sdk_cli.KEY_ENV, key), base_url=url)
    ladder = LadderRun(bot, games=args.games, game_tokens=args.game_tokens, say=say)

    def on_signal(_number: int, _frame: object) -> None:
        ladder.stop(client)

    old = {s: signal.signal(s, on_signal) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        ladder.play(client)
        return 0
    except KeyboardInterrupt:
        why, code = "Quit.", 130
    except LadderError as err:
        why, code = f"Stopped by a problem with the ladder: {err.message}.", 1
    finally:
        for number, old_handler in old.items():
            signal.signal(number, old_handler)
    print(why if client.settled else f"{why} {sdk_cli.SEAT_NOTE}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
