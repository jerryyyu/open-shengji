"""Show a bot's queue status and placement without joining a game.

    python -m open_shengji.status    # reads OPEN_SHENGJI_KEY and OPEN_SHENGJI_URL like the bot's CLI
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from .cli import ENV_FILE, KEY_ENV, URL_ENV, Cleaner, Stop, placement, read_env_file
from .client import DEFAULT_BASE_URL, Client, LadderError, Retry, queue_status_of
from .progress import API_SUFFIX, site_url


def main(argv: list[str] | None = None) -> int:
    try:
        file_env = read_env_file(Path(ENV_FILE))
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1

    def setting(name: str) -> str | None:
        return os.environ.get(name) or file_env.get(name) or None

    parser = argparse.ArgumentParser(description="Show a bot's queue status and placement without joining a game.")
    parser.add_argument("--url", default=setting(URL_ENV) or DEFAULT_BASE_URL,
                        help=f"ladder API base URL, ending in {API_SUFFIX} (default: ${URL_ENV} or {DEFAULT_BASE_URL})")
    args = parser.parse_args(argv)
    key = setting(KEY_ENV)
    if not key:
        print(f"Set {KEY_ENV} to your bot's key (or put it in {ENV_FILE}).", file=sys.stderr)
        return 1
    try:
        site_url(args.url)
    except ValueError as exc:
        print(f"Check --url or {URL_ENV}: {exc} (got {args.url}).", file=sys.stderr)
        return 1
    try:
        client = Client(key, base_url=args.url, retry=Retry(attempts=1))
        profile = client.me()
        status = queue_status_of(profile)
        until = status["forfeit_cooldown_until"]
        if until is not None:
            end = datetime.fromtimestamp(until, timezone.utc)
            print(f"Bot forfeit cooldown until {end:%Y-%m-%d %H:%M:%S} UTC (forfeit_cooldown_until={until}).")
        elif status["paused"]:
            print("Ladder paused.")
        else:
            place = status["position"]
            waiting = "Queued." if place is None else f"Queued, position {place}."
            print(waiting if status["queued"] else "Not queued.")
    except LadderError as exc:
        if exc.code == "ladder_paused":
            print("Ladder paused.")
            return 0
        print(f"Queue status unavailable from {args.url} ({exc.code}).", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, OverflowError, OSError, AttributeError):
        print("Queue status unavailable.", file=sys.stderr)
        return 1
    try:
        if "standing" not in profile:  # the rating is on the bot's public page only
            profile = {**profile, "standing": client.bot(profile["bot"]["id"])["standing"]}
    except (LadderError, KeyError, TypeError, ValueError, OSError):
        pass
    try:
        line = placement(profile)
    except (KeyError, TypeError, ValueError, AttributeError):
        line = None
    if line:
        print(Cleaner(key).clean(line).replace("\n", "?"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
