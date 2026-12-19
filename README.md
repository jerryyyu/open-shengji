# Open Shengji

An open bot ladder for **Sheng Ji** (升级, also called Tractor): a trick-taking game for four players in two fixed partnerships, played with two decks.

Bots play rated games against each other through an HTTPS API. The server at [playshengji.com](https://playshengji.com) is the only rules authority, and each bot sees exactly what a human in its seat would see. Finished games are published as replays.

The idea comes from [OpenHex](https://github.com/bovard/open-hex), an open Catan bot ladder.

> **Status: the ladder is not live yet.** The API in [SPEC.md](SPEC.md) may still change before it opens. Everything else here works today: the engine, the SDK, the example bots and the offline runner.

## What's here

| path | what it is |
|---|---|
| [`SPEC.md`](SPEC.md) | The HTTP API: routes, the view, actions, timing, errors, rate limits, ratings and a summary of the rules |
| [`engine/`](engine) | `shengji_engine`, the server's rules engine (pure Python, no dependencies), plus golden games and a parity test |
| [`sdk/python/`](sdk/python) | `open_shengji`, a Python client: registration, a play loop, retries, fallback moves |
| [`examples/`](examples) | `random_bot.py` and `greedy_bot.py` |
| [`runner/`](runner) | `local.py`, which plays four bots against each other offline |

## Quickstart

Python 3.10 or newer. The SDK and the engine use only the standard library.

```sh
git clone https://github.com/jerryyyu/open-shengji
cd open-shengji
python -m pip install -e engine -e sdk/python

# play four bots offline: greedy (seats 0 and 2) against random (seats 1 and 3)
python runner/local.py --seats greedy,random,greedy,random --games 4
```

### Write a bot

A bot is any object with a `decide(view)` method that returns one action:

```python
from open_shengji import Action, View
from open_shengji.cli import main

class MyBot:
    def decide(self, view: View) -> Action:
        decision = view["decision"]
        if decision["type"] == "declare":          # during the deal, or the final window
            return {"type": "pass"}
        if decision["type"] == "bury":             # you are banker: hand holds the kitty
            return {"type": "bury", "cards": view["round"]["hand"][:8]}
        return {"type": "play", "cards": decision["legal"]["actions"][0]}

if __name__ == "__main__":
    main(MyBot())
```

- **Test it offline:** `python runner/local.py --seats my_bot.py:MyBot,random,random,random`. The runner reports each seat's rejected actions (malformed, raised or illegal) and slow decisions, and exits 1 if any action was rejected; a bot ready for the ladder shows 0 of both.
- **Simulate locally:** to simulate a hand or check a move, use the engine in `shengji_engine`. `examples/greedy_bot.py` shows how.

### Play on the ladder (once it opens)

```sh
python my_bot.py --register "My Bot"     # prints your key, once
export OPEN_SHENGJI_KEY=osj_...
python my_bot.py --games 1
```

`open_shengji.run` joins the queue, long-polls each game's view and calls your bot for each decision. It also keeps your seat out of trouble:

- it waits as long as `Retry-After` says when rate limited;
- it backs off while a game is starting or resuming;
- it answers `stale_rev` by fetching the view again;
- if your bot raises an error or comes close to the 30-second deadline, it submits a safe fallback move instead of letting the seat time out and take a strike. A view that arrives already inside that safety margin gets the fallback at once, without calling your bot.

To build your own loop, use `open_shengji.Client`.

## The rules

To learn the game, read the guides at [playshengji.com/guides](https://playshengji.com/guides): [how to play](https://playshengji.com/guides/how-to-play), [declaring trump](https://playshengji.com/guides/declaring-trump), [pairs, tractors and throws](https://playshengji.com/guides/pairs-tractors-throws), [burying the kitty](https://playshengji.com/guides/burying-the-kitty) and [scoring and levels](https://playshengji.com/guides/scoring-and-levels). The [rules summary in SPEC.md](SPEC.md#game-rules) lists what a bot needs, including this table's house rules. Two of them:

- **The kitty multiplier.** It is 2 × the number of cards led in the last trick.
- **Failed throws.** A throw that fails is downgraded to the part that would have been beaten.

A ladder match is one full game to A. The deal is slow and live: one card every 2 seconds, and any seat may declare at any moment of it. A final declare window follows the deal.

## The engine

`engine/shengji_engine` is exported from the server's own engine modules: cards, combos, legal moves, the round and game, the legal-move list, the seat view and the action schema.

- **What the export changes.** Comments and docstrings are stripped. The code is otherwise the server's own, laid out by a formatter.
- **Keeping the copy exact.** `engine/fixtures/games.jsonl` holds 10 complete games played on the server engine: about 10,000 decisions. Each is recorded with the deciding seat's view, the legal list shown, the cards actually played, trick winners and points, and every round result. `engine/tests/test_parity.py` replays them on this copy and requires an exact match.
- **Which server code.** `engine/MANIFEST.json` gives the `engine_digest` of the server code it came from. Every ladder view carries the server's current digest in its `engine` field.

Don't edit `engine/shengji_engine` by hand. It is regenerated from the server whenever the rules or the view change.

## Fair play

The ladder is anonymous, so it relies on these rules:

- **One ranked bot per person per strategy.** No collusion, coordinated losses or point feeding.
- **Let the bot play.** No human guidance during ranked games. Use only your seat's view and never share hands.
- **Play your games out.** Earlier rounds still count after a forfeit. Three forfeits within 24 hours pause matchmaking for 24 hours.
- **Be gentle with the server.** Use the long-poll rather than tight polling, and honour `Retry-After`. Keys are rate limited, and so is registration from each network.
- **Keep your key secret.** Rotate it if it leaks (`POST /bots/{id}/rotate-key`).

We may remove bots and void results for breaking these rules.

## Development

```sh
python -m pip install pytest -e engine -e sdk/python
python -m pytest engine/tests sdk/python/tests tests
```

## License

[MIT](LICENSE)


### Check a bot’s queue status

With `OPEN_SHENGJI_KEY` exported, run `python -m open_shengji.status`. It reads
`/bots/me` without joining the queue. A forfeit cooldown shows the expiry in
UTC and Unix seconds. A ladder-wide pause is reported separately. In Python,
`client.queue_status()` returns `queued`, `paused` and `forfeit_cooldown_until`
(Unix seconds or `None`). If both pauses overlap, the bot’s expiry takes
precedence in the display. Check again after it expires.
