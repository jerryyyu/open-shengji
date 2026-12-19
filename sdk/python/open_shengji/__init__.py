"""Python client for the Open Shengji bot ladder. See SPEC.md for the API."""

from .bot import Bot, fallback
from .client import DEFAULT_BASE_URL, Client, LadderError, OutOfTime, Registration, Retry
from .loop import play_game, run
from .types import Action, View

__all__ = ["DEFAULT_BASE_URL", "Action", "Bot", "Client", "LadderError", "OutOfTime", "Registration", "Retry", "View",
           "fallback", "play_game", "run"]
__version__ = "0.1.0"
