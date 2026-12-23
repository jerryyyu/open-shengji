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
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .bot import Bot
from .client import DEFAULT_BASE_URL, Client, LadderError, Registration, Retry
from .loop import run
from .progress import API_SUFFIX, Progress, bot_url, site_url

KEY_ENV = "OPEN_SHENGJI_KEY"
URL_ENV = "OPEN_SHENGJI_URL"
PAGE_ENV = "BOT_PAGE"
ENV_FILE = ".env"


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
    for line in _env_text(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def save_env(path: Path, values: dict[str, str]) -> None:
    """Write ``values`` into ``path``, replacing those keys' old lines and
    keeping every other line. A new file is readable by its owner only."""
    kept = []
    if path.exists():
        for line in _env_text(path).splitlines():
            key = line.strip().removeprefix("export ").partition("=")[0].strip()
            if key not in values:
                kept.append(line)
    lines = kept + [f"{k}={v}" for k, v in values.items()]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines) + "\n")


def main(bot: Bot, argv: list[str] | None = None) -> int:
    try:
        file_env = read_env_file(Path(ENV_FILE))
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1

    def setting(name: str) -> str | None:
        return os.environ.get(name) or file_env.get(name) or None

    parser = argparse.ArgumentParser(description="Play Open Shengji ladder games with this bot.")
    parser.add_argument("--register", metavar="NAME", help="register a new bot under NAME and print its key")
    parser.add_argument("--description", default="", help="the description to register with")
    parser.add_argument("--save-env", metavar="FILE", nargs="?", const=ENV_FILE, default=None,
                        help=f"with --register: save the key, URL and bot page to FILE (default {ENV_FILE})")
    parser.add_argument("--games", type=int, default=None, help="games to play (default: keep playing)")
    parser.add_argument("--url", default=setting(URL_ENV) or DEFAULT_BASE_URL,
                        help=f"ladder API base URL, ending in {API_SUFFIX} (default: ${URL_ENV} or {DEFAULT_BASE_URL})")
    parser.add_argument("-q", "--quiet", action="store_true", help="print nothing while playing, except errors")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every step, and show tracebacks")
    args = parser.parse_args(argv)
    key = (setting(KEY_ENV) or "").strip()
    cleaner = Cleaner(key)
    handler = logging.StreamHandler()
    handler.setFormatter(cleaner)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, handlers=[handler])
    if args.games is not None and args.games < 1:
        parser.error("--games must be at least 1")
    if args.save_env and not args.register:
        parser.error("--save-env goes with --register")
    say: Callable[[str], Any] = (lambda _line: None) if args.quiet else (lambda line: print(cleaner.clean(line).replace("\n", "?"), flush=True))
    args.settled = lambda: True   # nothing is unsettled before the first request to play
    try:
        try:
            site_url(args.url)
        except ValueError as exc:
            raise Stop(f"Check --url or {URL_ENV}: {exc}, for example {DEFAULT_BASE_URL} "
                       f"(got {args.url}).") from None
        if args.register:
            return _register(args)
        return _play(bot, args, key, say)
    except KeyboardInterrupt:
        print("Stopped." if args.settled() else f"Stopped. {SEAT_NOTE}", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - every failure becomes one line; -v shows the rest
        if args.verbose:   # where it failed and what kind of error; its text could quote a server
            print("Traceback (most recent call last):\n" + "".join(traceback.format_tb(exc.__traceback__)) + type(exc).__name__, file=sys.stderr)
        print(_explain(exc, args) + ("" if args.settled() else f" {SEAT_NOTE}"), file=sys.stderr)
        return 1


def _explain(exc: Exception, args: argparse.Namespace) -> str:
    """One actionable line for a failure."""
    if isinstance(exc, Stop):
        return str(exc)
    if not isinstance(exc, LadderError):
        if isinstance(exc, ValueError):
            return (f"The server at {args.url} did not answer like a ladder API. "
                    f"Check --url or {URL_ENV}; it must end in {API_SUFFIX}.")
        return f"Unexpected error: {type(exc).__name__}. Run again with -v for details."
    reason = exc.body.get("reason")
    if exc.code == "network_error":
        return f"Cannot reach {args.url} ({exc.message}). Check your network, and --url or {URL_ENV}."
    if exc.status == 0:
        return f"Stopped: {exc.message}."
    if exc.status == 429:
        wait = _wait_text(exc.retry_after)
        if args.register:
            return f"Registration is rate limited from this network; try again {wait}."
        return f"Rate limited by the ladder; try again {wait}."
    if exc.status == 401 and not args.register:
        return (f"The ladder refused this key ({exc.message}). Check {KEY_ENV}, "
                f"or register a bot with --register NAME --save-env.")
    if reason == "name_taken":
        return f'The name "{args.register}" is taken. Register under a new name, such as "{args.register} v2".'
    if reason == "name_not_allowed":
        return f'The name "{args.register}" is reserved or not allowed. Choose another name.'
    if exc.code == "forfeit_cooldown" or reason == "forfeit_cooldown":
        wait = exc.body.get("retry_after")
        wait = wait if type(wait) in (int, float) else exc.retry_after
        return f"Matchmaking is paused for this bot after repeated forfeits; try again {_wait_text(wait)}."
    if exc.code == "ladder_paused":
        return "The ladder is paused, so no new games start. Try again later."
    if exc.code == "ladder_disabled":
        return f"The ladder is not open on {site_url(args.url)} yet."
    if exc.status == 404 and exc.code == "http_error":
        return f"Nothing answered at {args.url}. Check --url or {URL_ENV}; it must end in {API_SUFFIX}."
    if args.register:   # none of the server's own words
        hint = (" A name has 3 to 32 letters, digits, spaces, '_', '.' or '-', and starts with a letter or digit; "
                "a description has at most 280 characters.") if exc.status == 400 else ""
        return f"Registration refused (HTTP {exc.status}).{hint}"
    return f"The ladder refused the request: {exc.status} {exc.code}: {exc.message}."


def _wait_text(seconds: float | None) -> str:
    if seconds is None:
        return "later"
    if seconds >= 5400:
        return f"in {round(seconds / 3600, 1):g} h"
    if seconds >= 90:
        return f"in {round(seconds / 60)} min"
    return f"in {seconds:g} s"


def _register(args: argparse.Namespace) -> int:
    target = Path(args.save_env) if args.save_env else None
    if target is not None and read_env_file(target).get(KEY_ENV):
        raise Stop(f"{target} already holds {KEY_ENV}; not overwriting it. "
                   f"Move it aside or pass --save-env OTHER_FILE.")
    # Registration is not idempotent, and a rate limit here lasts minutes:
    # report it at once instead of sleeping.
    client = Client(base_url=args.url, retry=Retry(attempts=1))
    try:
        reg: Registration = client.register(args.register, args.description)
    except LadderError as exc:
        if exc.status == 0 or exc.status >= 500 and exc.code == "http_error":
            why = exc.message if exc.status == 0 else f"HTTP {exc.status}"
            raise Stop(f"Registration could not be confirmed ({why}). Check whether "
                       f'"{args.register}" was registered before trying again.') from None
        raise
    # These go on the screen and into a file, so they must look like what the spec says; the name printed is our own.
    if not (_plain(reg.api_key) and _plain(reg.bot_id)) or reg.api_key in reg.bot_id:
        raise Stop(f"The server's answer to the registration was malformed, so nothing was saved. "
                   f'"{args.register}" may be registered without a usable key.')
    page = bot_url(args.url, reg.bot_id)
    print(f'Registered "{args.register}" ({reg.bot_id}).')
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


def _plain(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value) is not None


def _play(bot: Bot, args: argparse.Namespace, key: str | None, say: Callable[[str], Any]) -> int:
    if not key:
        raise Stop(f"Set {KEY_ENV} to your bot's key (or put it in {ENV_FILE}), "
                   f"or register a bot with --register NAME --save-env.")
    client = Client(key, base_url=args.url)
    args.settled = lambda: client.settled   # until the end of ``run``, a seat may exist, perhaps from an earlier run
    me = client.me()
    bot_info = me.get("bot") or {}
    say(f"Playing as {bot_info.get('name')} ({bot_info.get('id')}). Bot page: {bot_url(args.url, bot_info['id'])}")
    # Placement is optional. A failed lookup must not spend the next
    # game's decision clock on retries.
    profile = Client(key, base_url=args.url, retry=Retry(attempts=1), timeout_s=2.0)
    progress = Progress(args.url, say)

    def ended(view: dict[str, Any]) -> None:
        progress.game_over(view)
        try:
            line = placement(profile.me())
        except (LadderError, ValueError, TypeError, KeyError, AttributeError):
            line = None
        if line:
            say(line)

    run(client, bot, games=args.games, on_view=_guarded(progress.view), on_game_end=_guarded(ended),
        on_waiting=_guarded(progress.waiting), on_position=_guarded(progress.position))
    return 0


def _guarded(fn: Callable[..., Any]) -> Callable[..., None]:
    """``fn``, except that a failure to print progress never stops the game."""
    def call(*args: Any) -> None:
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - progress lines are optional; the seat's clock is not
            logging.getLogger("open_shengji").debug("progress line failed", exc_info=True)
    return call


def placement(me: dict[str, Any]) -> str | None:
    """The rank, or the progress towards one, when ``/bots/me`` reports it."""
    if me.get("rank") is not None:
        standing = me.get("standing") or {}
        rating = standing.get("rating")
        return f"Rank #{me['rank']}" + (f", rating {rating:.0f}." if isinstance(rating, (int, float)) else ".")
    needed = me.get("placement_needed")
    if not isinstance(needed, dict):
        return None
    rounds, partners = me.get("rounds"), me.get("partners")
    target = me.get("placement_target") or {}
    parts = []
    for have, unit in ((rounds, "rounds"), (partners, "partners")):
        if have is None:
            continue
        goal = target.get(unit)
        noun = unit if (goal or have) != 1 else unit[:-1]
        parts.append(f"{min(have, goal)} of {goal} {noun}" if goal else f"{have} {noun}, {needed.get(unit, 0)} more needed")
    done = not needed.get("rounds") and not needed.get("partners")
    rating = (me.get("standing") or {}).get("rating")
    return ("Placement: " + ", ".join(parts) + ("; ranked at the next rating update." if done else ".")
            + (f" Provisional rating {rating:.0f}." if isinstance(rating, (int, float)) else ""))
