"""Show a bot's queue status and placement without joining a game.

    python -m open_shengji.status    # reads OPEN_SHENGJI_KEY and OPEN_SHENGJI_URL like the bot's CLI
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from .cli import KEY_ENV, NO_KEY, Cleaner, Stop, add_url_option, check_url, load_settings, placement
from .client import Client, LadderError, Retry, queue_status_of


def _queue_line(profile: Mapping[str, Any]) -> str:
    status = queue_status_of(profile)
    until, place = status["forfeit_cooldown_until"], status["position"]
    if until is not None:
        end = datetime.fromtimestamp(until, timezone.utc)
        return f"Bot forfeit cooldown until {end:%Y-%m-%d %H:%M:%S} UTC (forfeit_cooldown_until={until})."
    if status["paused"]:
        return "Ladder paused."
    if not status["queued"]:
        return "Not queued."
    return "Queued." if place is None else f"Queued, position {place}."


def _with_standing(client: Client, profile: dict[str, Any]) -> dict[str, Any]:
    if "standing" in profile:
        return profile
    try:   # the rating is on the bot's public page only
        return {**profile, "standing": client.bot(profile["bot"]["id"])["standing"]}
    except (LadderError, KeyError, TypeError, ValueError, OSError):
        return profile


def _show(url: str, key: str) -> None:
    client = Client(key, base_url=url, retry=Retry(attempts=1))
    try:
        profile = client.me()
        print(_queue_line(profile))
    except LadderError as exc:
        if exc.code != "ladder_paused":
            raise Stop(f"Queue status unavailable from {url} ({exc.code}).") from None
        print("Ladder paused.")
        return
    except (KeyError, TypeError, ValueError, OverflowError, OSError, AttributeError):
        raise Stop("Queue status unavailable.") from None
    try:
        line = placement(_with_standing(client, profile))
    except (KeyError, TypeError, ValueError, AttributeError):
        return
    if line:
        print(Cleaner(key).clean(line).replace("\n", "?"))


def main(argv: list[str] | None = None) -> int:
    try:
        settings = load_settings()
        parser = argparse.ArgumentParser(description="Show a bot's queue status and placement without joining a game.")
        add_url_option(parser, settings)
        url = parser.parse_args(argv).url
        key = settings.get(KEY_ENV)
        if not key:
            raise Stop(f"{NO_KEY}.")
        check_url(url)
        _show(url, key)
    except Stop as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
