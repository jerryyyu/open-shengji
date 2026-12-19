"""A command line for any bot: register, or play ladder games.

    python my_bot.py --register "My Bot"     # prints the new key once
    OPEN_SHENGJI_KEY=osj_... python my_bot.py --games 3
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from urllib.parse import quote, urlsplit

from .bot import Bot
from .client import DEFAULT_BASE_URL, Client, LadderError, Retry
from .loop import run
from .types import View

KEY_ENV = "OPEN_SHENGJI_KEY"
URL_ENV = "OPEN_SHENGJI_URL"


def main(bot: Bot, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Play Open Shengji ladder games with this bot.")
    parser.add_argument("--register", metavar="NAME", help="register a new bot under NAME and print its key")
    parser.add_argument("--description", default="", help="the description to register with")
    parser.add_argument("--games", type=int, default=None, help="games to play (default: keep playing)")
    parser.add_argument("--url", default=os.environ.get(URL_ENV, DEFAULT_BASE_URL), help="API base URL")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(message)s")
    if args.games is not None and args.games < 1:
        parser.error("--games must be positive")
    try:
        return _start(bot, args)
    except LadderError as exc:
        print(_hint(exc), file=sys.stderr)
    except (ValueError, KeyError, TypeError):
        print(f"Check --url or {URL_ENV}. Expected a ladder API such as {DEFAULT_BASE_URL}.", file=sys.stderr)
    return 1


def _hint(exc: LadderError) -> str:
    if exc.status == 429:
        if exc.retry_after is not None:
            return f"Rate limit reached. Try again in {exc.retry_after:g} seconds."
        return "Rate limit reached. Try again later."
    if exc.status == 401:
        return f"Check {KEY_ENV} for this ladder."
    if exc.body.get("reason") == "name_taken":
        return "That name is taken. Choose another name or add a version number."
    if exc.body.get("reason") == "name_not_allowed":
        return "That name is reserved or unavailable. Choose another name."
    if exc.code in ("ladder_disabled", "ladder_paused"):
        return "The ladder is unavailable. Try again later."
    if exc.status == 400:
        return "Check the bot name and description against the registration rules."
    return f"Could not reach the ladder. Check --url or {URL_ENV} and include /api/ladder."


def _start(bot: Bot, args: argparse.Namespace) -> int:
    url = urlsplit(args.url)
    if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
        raise ValueError("invalid ladder URL")
    if args.register:
        client = Client(base_url=args.url, retry=Retry(attempts=1))
        try:
            reg = client.register(args.register, args.description)
        except LadderError as exc:
            if exc.code != "network_error":
                raise
            print("Registration could not be confirmed. Check whether the name was registered before retrying.",
                  file=sys.stderr)
            return 1
        print(f"registered {reg.name} ({reg.bot_id})")
        print(f"key (shown once, keep it secret): {reg.api_key}")
        print(f"play with: {KEY_ENV}=<key> python {sys.argv[0]}")
        return 0
    key = os.environ.get(KEY_ENV)
    if not key:
        print(f"Set {KEY_ENV} to your bot's key, or register one with --register NAME.", file=sys.stderr)
        return 1
    # Placement is optional. A failed lookup must not spend the next
    # game's decision clock on retries.
    profile = Client(key, base_url=args.url, retry=Retry(attempts=1), timeout_s=2.0)
    last = None

    def progress(view: View) -> None:
        nonlocal last
        number = view.get("match", {}).get("round_no")
        current = (view["game_id"], number)
        if number and current != last:
            print(f"Round {number}", flush=True)
            last = current

    def ended(view: View) -> None:
        if view["status"] != "finished":
            print("Game interrupted.", flush=True)
            return
        game = quote(view["game_id"], safe="")
        print(f"Replay {url.scheme}://{url.netloc}/ladder/games/{game}", flush=True)
        try:
            line = _placement(profile.me())
        except (LadderError, ValueError, TypeError, KeyError, AttributeError):
            print("Placement unavailable.", file=sys.stderr)
        else:
            print(line, flush=True)

    run(Client(key, base_url=args.url), bot, games=args.games, on_view=progress, on_game_end=ended)
    return 0


def _placement(me: dict) -> str:
    if me.get("rank") is not None:
        return f"Rank #{me['rank']}"
    needed = me["placement_needed"]
    remaining = [f"{n} more {unit}" + ("s" if n != 1 else "")
                 for unit in ("round", "partner") if (n := needed[unit + "s"])]
    detail = " and ".join(remaining) or "waiting for the next ranking update"
    rounds = me["rounds"]
    return f"{rounds} rated round{'s' if rounds != 1 else ''}, {detail}"
