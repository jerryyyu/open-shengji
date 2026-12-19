"""Show queue status without joining a game. Run with python -m open_shengji.status."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone

from .cli import KEY_ENV, URL_ENV
from .client import DEFAULT_BASE_URL, Client, LadderError, Retry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.environ.get(URL_ENV, DEFAULT_BASE_URL))
    args = parser.parse_args(argv)
    key = os.environ.get(KEY_ENV)
    if not key:
        parser.error(f"set {KEY_ENV} to your bot's key")
    try:
        status = Client(key, base_url=args.url, retry=Retry(attempts=1)).queue_status()
        until = status["forfeit_cooldown_until"]
        if until is not None:
            end = datetime.fromtimestamp(until, timezone.utc)
            print(f"Bot forfeit cooldown until {end:%Y-%m-%d %H:%M:%S} UTC (forfeit_cooldown_until={until}).")
        elif status["paused"]:
            print("Ladder paused.")
        else:
            print("Queued." if status["queued"] else "Not queued.")
    except LadderError as exc:
        if exc.code == "ladder_paused":
            print("Ladder paused.")
        else:
            print(f"Queue status unavailable ({exc.code}).", file=sys.stderr)
            return 1
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        print("Queue status unavailable.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
