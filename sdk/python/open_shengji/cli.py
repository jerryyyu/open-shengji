"""A command line for any bot: register, or play ladder games.

    python my_bot.py --register "My Bot" --save-env   # prints the key once and saves it to .env
    python my_bot.py --games 3                         # reads OPEN_SHENGJI_KEY from the environment or .env

While it plays it prints the seating, one line per round and a summary with
the replay link after each game; ``--quiet`` turns that off and ``-v`` adds
the SDK's log. A refusal prints one line in our own words and exits 1 (``-v``
also prints where it failed). If playing fails, the line also says how to take
a seat back.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import traceback
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .bot import Bot
from .client import DEFAULT_BASE_URL, Client, LadderError, Retry
from .loop import run
from .progress import API_SUFFIX, Progress, bot_url, site_url
from .types import LastView, as_object

KEY_ENV = "OPEN_SHENGJI_KEY"
URL_ENV = "OPEN_SHENGJI_URL"
PAGE_ENV = "BOT_PAGE"
ENV_FILE = ".env"
NO_KEY = f"Set {KEY_ENV} to your bot's key (or put it in {ENV_FILE})"
SEAT_NOTE = ("Not confirmed: the bot may still be in the queue, or have a seat in a game that goes on without you. "
             "Run the same command again soon to take the seat back.")


class Stop(Exception):
    """A problem the builder can fix; its message is the one line printed."""


class Cleaner(logging.Formatter):
    """Makes text that a server had a hand in fit to print: names and ids can
    hold anything. Known keys and control characters come out, and very long
    lines are cut."""

    def __init__(self, *secrets: str | None) -> None:
        super().__init__("%(asctime)s %(levelname)s %(message)s")
        self.secrets = [s for s in secrets if s and len(s) >= 6]

    def clean(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "[key]")
        return "\n".join("".join(c if c.isprintable() else "?" for c in line)[:900] for line in text.split("\n"))

    def format(self, record: logging.LogRecord) -> str:
        return self.clean(super().format(record))


def _env_text(path: Path) -> str:
    """The text of ``path``; ``Stop`` when it cannot be read as UTF-8."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise Stop(f"{path} is not a UTF-8 text file of KEY=value lines; fix it or move it aside.") from None
    except OSError as exc:
        raise Stop(f"Cannot read {path} ({exc.strerror or exc}); fix it or move it aside.") from None


def read_env_file(path: Path) -> dict[str, str]:
    """``KEY=value`` lines from a ``.env`` file; comments and blanks skipped."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in map(str.strip, _env_text(path).splitlines()):
        if line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def save_env(path: Path, values: dict[str, str]) -> None:
    """Write ``values`` into ``path``, replacing those keys' old lines and
    keeping every other line. A new file is readable by its owner only."""
    old = _env_text(path).splitlines() if path.exists() else []
    kept = [line for line in old if line.strip().removeprefix("export ").partition("=")[0].strip() not in values]
    lines = kept + [f"{k}={v}" for k, v in values.items()]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")


def load_settings() -> dict[str, str]:
    """The key and URL from the environment, or else from ``.env`` in the current directory."""
    return read_env_file(Path(ENV_FILE)) | {name: os.environ[name] for name in (KEY_ENV, URL_ENV) if os.environ.get(name)}


def add_url_option(parser: argparse.ArgumentParser, settings: Mapping[str, str]) -> None:
    parser.add_argument("--url", default=settings.get(URL_ENV) or DEFAULT_BASE_URL,
                        help=f"ladder API base URL, ending in {API_SUFFIX} (default: ${URL_ENV} or {DEFAULT_BASE_URL})")


def check_url(url: str) -> None:
    try:
        site_url(url)
    except ValueError as exc:
        raise Stop(f"Check --url or {URL_ENV}: {exc}, for example {DEFAULT_BASE_URL} (got {url}).") from None


class _Args(argparse.Namespace):
    register: str | None
    description: str
    save_env: str | None
    games: int | None
    url: str
    quiet: bool
    verbose: bool
    client: Client | None = None   # set once a request to play may be sent: from then on a seat may exist

    @property
    def seat_note(self) -> str:
        return "" if self.client is None or self.client.settled else f" {SEAT_NOTE}"


def _parse(argv: list[str] | None, settings: Mapping[str, str]) -> _Args:
    parser = argparse.ArgumentParser(description="Play Open Shengji ladder games with this bot.")
    parser.add_argument("--register", metavar="NAME", help="register a new bot under NAME and print its key")
    parser.add_argument("--description", default="", help="the description to register with")
    parser.add_argument("--save-env", metavar="FILE", nargs="?", const=ENV_FILE, default=None,
                        help=f"with --register: save the key, URL and bot page to FILE (default {ENV_FILE})")
    parser.add_argument("--games", type=int, default=None, help="games to play (default: keep playing)")
    add_url_option(parser, settings)
    parser.add_argument("-q", "--quiet", action="store_true", help="print nothing while playing, except errors")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every step, and show tracebacks")
    args = parser.parse_args(argv, namespace=_Args())
    if args.games is not None and args.games < 1:
        parser.error("--games must be at least 1")
    if args.save_env and not args.register:
        parser.error("--save-env goes with --register")
    return args


def main(bot: Bot, argv: list[str] | None = None) -> int:
    try:
        settings = load_settings()
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1
    args = _parse(argv, settings)
    key = settings.get(KEY_ENV, "").strip()
    cleaner = Cleaner(key)
    log_to_screen(cleaner, logging.INFO if args.verbose else logging.WARNING)

    def say(line: str) -> None:
        if not args.quiet:
            print(cleaner.clean(line).replace("\n", "?"), flush=True)

    try:
        check_url(args.url)
        return _register(args) if args.register else _play(bot, args, key, say)
    except KeyboardInterrupt:
        print(f"Stopped.{args.seat_note}", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - every failure becomes one line; -v shows the rest
        if args.verbose:   # where it failed and what kind of error; its text could quote a server
            print("Traceback (most recent call last):\n" + "".join(traceback.format_tb(exc.__traceback__)) + type(exc).__name__, file=sys.stderr)
        print(_explain(exc, args) + args.seat_note, file=sys.stderr)
        return 1


def log_to_screen(cleaner: Cleaner, level: int) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(cleaner)
    logging.basicConfig(level=level, handlers=[handler])


def _explain(exc: Exception, args: _Args) -> str:
    """One actionable line for a failure."""
    if isinstance(exc, Stop):
        return str(exc)
    if isinstance(exc, LadderError):
        return _explain_refusal(exc, args)
    if isinstance(exc, ValueError):
        return (f"The server at {args.url} did not answer like a ladder API. "
                f"Check --url or {URL_ENV}; it must end in {API_SUFFIX}.")
    return f"Unexpected error: {type(exc).__name__}. Run again with -v for details."


def _explain_refusal(exc: LadderError, args: _Args) -> str:
    reason, pause = exc.body.get("reason"), exc.body.get("retry_after")
    pause = pause if type(pause) in (int, float) else exc.retry_after
    name_rules = (" A name has 3 to 32 letters, digits, spaces, '_', '.' or '-', and starts with a letter or digit; "
                  "a description has at most 280 characters.") if exc.status == 400 else ""
    # The first row that applies. None of them holds the server's own words.
    rows = [
        (exc.code == "network_error",
         f"Cannot reach {args.url} ({exc.message}). Check your network, and --url or {URL_ENV}."),
        (exc.status == 0, f"Stopped: {exc.message}."),
        (exc.status == 429 and args.register,
         f"Registration is rate limited from this network; try again {_wait_text(exc.retry_after)}."),
        (exc.status == 429, f"Rate limited by the ladder; try again {_wait_text(exc.retry_after)}."),
        (exc.status == 401 and not args.register,
         f"The ladder refused this key ({exc.message}). Check {KEY_ENV}, or register a bot with --register NAME --save-env."),
        (reason == "name_taken",
         f'The name "{args.register}" is taken. Register under a new name, such as "{args.register} v2".'),
        (reason == "name_not_allowed", f'The name "{args.register}" is reserved or not allowed. Choose another name.'),
        ("forfeit_cooldown" in (exc.code, reason),
         f"Matchmaking is paused for this bot after repeated forfeits; try again {_wait_text(pause)}."),
        (exc.code == "ladder_paused", "The ladder is paused, so no new games start. Try again later."),
        (exc.code == "ladder_disabled", f"The ladder is not open on {site_url(args.url)} yet."),
        (exc.status == 404 and exc.code == "http_error",
         f"Nothing answered at {args.url}. Check --url or {URL_ENV}; it must end in {API_SUFFIX}."),
        (args.register, f"Registration refused (HTTP {exc.status}).{name_rules}"),
    ]
    return next((text for applies, text in rows if applies),
                f"The ladder refused the request: {exc.status} {exc.code}: {exc.message}.")


def _wait_text(seconds: float | None) -> str:
    if seconds is None:
        return "later"
    if seconds >= 5400:
        return f"in {round(seconds / 3600, 1):g} h"
    if seconds >= 90:
        return f"in {round(seconds / 60)} min"
    return f"in {seconds:g} s"


def _register(args: _Args) -> int:
    name = args.register or ""
    target = Path(args.save_env) if args.save_env else None
    if target is not None and read_env_file(target).get(KEY_ENV):
        raise Stop(f"{target} already holds {KEY_ENV}; not overwriting it. "
                   f"Move it aside or pass --save-env OTHER_FILE.")
    # Registration is not idempotent, and a rate limit here lasts minutes:
    # report it at once instead of sleeping.
    client = Client(base_url=args.url, retry=Retry(attempts=1))
    try:
        reg = client.register(name, args.description)
    except LadderError as exc:
        if exc.status == 0 or exc.status >= 500 and exc.code == "http_error":
            why = exc.message if exc.status == 0 else f"HTTP {exc.status}"
            raise Stop(f"Registration could not be confirmed ({why}). Check whether "
                       f'"{name}" was registered before trying again.') from None
        raise
    # These go on the screen and into a file, so they must look like what the spec says; the name printed is our own.
    if not (_plain(reg.api_key) and _plain(reg.bot_id)) or reg.api_key in reg.bot_id:
        raise Stop(f"The server's answer to the registration was malformed, so nothing was saved. "
                   f'"{name}" may be registered without a usable key.')
    page = bot_url(args.url, reg.bot_id)
    print(f'Registered "{name}" ({reg.bot_id}).')
    print(f"Key (shown once, keep it secret): {reg.api_key}")
    print(f"Bot page: {page}")
    script = Path(sys.argv[0]).name or "my_bot.py"
    if target is not None:
        save_env(target, {KEY_ENV: reg.api_key, URL_ENV: args.url, PAGE_ENV: page})
        print(f"Saved {KEY_ENV}, {URL_ENV} and {PAGE_ENV} to {target}.")
        print(f"Next: python {script}")
    else:
        url = "" if args.url == DEFAULT_BASE_URL else f" {URL_ENV}={args.url}"
        print(f"Next: {KEY_ENV}=<the key above>{url} python {script}")
        print("Or register with --save-env to keep the key in .env.")
    return 0


def _plain(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value) is not None


def _play(bot: Bot, args: _Args, key: str, say: Callable[[str], object]) -> int:
    if not key:
        raise Stop(f"{NO_KEY}, or register a bot with --register NAME --save-env.")
    client = args.client = Client(key, base_url=args.url)
    me = as_object(client.me().get("bot"))
    say(f"Playing as {me.get('name')} ({me.get('id')}). Bot page: {bot_url(args.url, me['id'])}")
    # Placement is optional. A failed lookup must not spend the next
    # game's decision clock on retries.
    profile = Client(key, base_url=args.url, retry=Retry(attempts=1), timeout_s=2.0)
    progress = Progress(args.url, say)

    def ended(view: LastView) -> None:
        progress.game_over(view)
        line = placement(profile.me())
        if line:
            say(line)

    run(client, bot, games=args.games, on_view=guarded(progress.view), on_game_end=guarded(ended),
        on_waiting=guarded(progress.waiting), on_position=guarded(progress.position))
    return 0


def guarded(fn: Callable[..., object]) -> Callable[..., None]:
    """``fn``, except that a failure to print progress never stops the game."""
    def call(*args: object) -> None:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - progress lines are optional; the seat's clock is not
            logging.getLogger("open_shengji").debug("progress line failed", exc_info=True)
    return call


def placement(me: dict[str, Any]) -> str | None:
    """The rank, or the progress towards one, when ``/bots/me`` reports it."""
    rating = (me.get("standing") or {}).get("rating")
    rated = f"rating {rating:.0f}." if isinstance(rating, (int, float)) else ""
    if me.get("rank") is not None:
        return f"Rank #{me['rank']}" + (f", {rated}" if rated else ".")
    needed = me.get("placement_needed")
    if not isinstance(needed, dict):
        return None
    left = as_object(needed)
    target = me.get("placement_target") or {}
    parts = [_have(me[unit], target.get(unit), left.get(unit), unit) for unit in ("rounds", "partners") if me.get(unit) is not None]
    done = not left.get("rounds") and not left.get("partners")
    return ("Placement: " + ", ".join(parts) + ("; ranked at the next rating update." if done else ".")
            + (f" Provisional {rated}" if rated else ""))


def _have(have: int, goal: int | None, needed: int | None, unit: str) -> str:
    noun = unit if (goal or have) != 1 else unit[:-1]
    return f"{min(have, goal)} of {goal} {noun}" if goal else f"{have} {noun}, {needed or 0} more needed"
