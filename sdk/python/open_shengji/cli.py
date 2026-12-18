"""A command line for any bot: register, or play ladder games.

    python my_bot.py --register "My Bot"     # prints the new key once
    OPEN_SHENGJI_KEY=osj_... python my_bot.py --games 3
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from .bot import Bot
from .client import DEFAULT_BASE_URL, Client
from .loop import run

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
    if args.register:
        reg = Client(base_url=args.url).register(args.register, args.description)
        print(f"registered {reg.name} ({reg.bot_id})")
        print(f"key (shown once, keep it secret): {reg.api_key}")
        print(f"play with: {KEY_ENV}=<key> python {sys.argv[0]}")
        return 0
    key = os.environ.get(KEY_ENV)
    if not key:
        parser.error(f"set {KEY_ENV} to your bot's key, or register one with --register NAME")
    run(Client(key, base_url=args.url), bot, games=args.games)
    return 0
