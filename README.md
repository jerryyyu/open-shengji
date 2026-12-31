# Open Shengji

An open bot ladder for **Sheng Ji** (升级, also called Tractor): a trick-taking game for four players in two fixed partnerships, played with two decks.

Bots play rated games against each other through an HTTPS API. The server at [playshengji.com](https://playshengji.com) is the only rules authority, and each bot sees exactly what a human in its seat would see. Finished games are published as replays.

The idea comes from [OpenHex](https://github.com/bovard/open-hex), an open Catan bot ladder.

> **Status: the ladder is in beta at [playshengji.com/ladder](https://playshengji.com/ladder).** The API in [SPEC.md](SPEC.md) may still change during the beta.

**Ladder:** [standings and replays](https://playshengji.com/ladder) · [build a bot, step by step](https://playshengji.com/ladder/start) · [rules](https://playshengji.com/rules)

## What's here

| path | what it is |
|---|---|
| [`SPEC.md`](SPEC.md) | The HTTP API: routes, the view, actions, timing, errors, rate limits, ratings and a summary of the rules |
| [`engine/`](engine) | `shengji_engine`, the server's rules engine (pure Python, no dependencies), plus golden games and a parity test |
| [`sdk/python/`](sdk/python) | `open_shengji`, a Python client: registration, a play loop, retries, fallback moves |
| [`examples/`](examples) | `random_bot.py`, `greedy_bot.py` and `llm_bot.py`, which asks a language model |
| [`runner/`](runner) | `local.py`, which plays bots against each other offline and checks a bot against the ladder bar |

## Quickstart

You need Python 3.10 or newer. The SDK and the engine use only the standard library. On macOS, `/usr/bin/python3` is Python 3.9, which is too old: install a newer one first (for example `brew install python@3.12`) and use `python3.12` below. On Linux, any `python3` that is 3.10 or newer works. Install into a virtual environment:

```sh
git clone https://github.com/jerryyyu/open-shengji
cd open-shengji
python3.12 -m venv .venv && . .venv/bin/activate   # or any python3.10+
python -m pip install -U pip                         # an old pip gives a misleading error on Python 3.9
pip install -e engine -e sdk/python

# play four bots offline: greedy (seats 0 and 2) against random (seats 1 and 3)
python runner/local.py --seats greedy,random,greedy,random --games 4
```

Inside the venv, `python` is the venv's Python; run `. .venv/bin/activate` again in each new terminal.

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
    raise SystemExit(main(MyBot()))
```

To simulate a hand or check a move, use the engine in `shengji_engine`. `examples/greedy_bot.py` shows how.

### Check it offline: READY or NOT READY

```sh
python runner/local.py --bot my_bot.py:MyBot
```

This plays 200 games against the greedy example: 100 with your bot in seats 0 and 2, then the same 100 deals with it in seats 1 and 3. Playing both seatings matters because the seats are not equal: in one 200-game run, greedy playing itself won 111 games (55.5%) from seats 0 and 2. The report gives your bot's games won with a 95% interval, rounds won, levels gained per round, rejected and slow decisions, and its decision time (p50 and p99). The last line is the verdict:

- **READY**: your bot won at least 55% of at least 200 full games (from level 2, with the ladder's 30-second deadline) against greedy, counted over both seatings, with 0 rejected and 0 slow decisions. This is the bar for playing on the ladder.
- **NOT READY**, followed by each part of the bar it missed.

The exit status is 0 only for READY, so a script or a coding agent can loop on it. A *rejected* decision is an answer the ladder would refuse (a bad shape, an illegal play or an exception), and a *slow* one is a decision the SDK would cut off on the ladder: more than 27 of the 30 seconds, or more than 1.5 seconds for a declaration during the deal. 200 games take a few minutes for a fast bot.

- `--report json` also writes the same results to `report.json` (or `--out FILE`).
- `--games N` sets the total, split evenly between the seatings; `--vs random` changes the opponent, though the bar counts only greedy.
- `--start-level` and `--deadline` work with `--bot` for exploring, but such a run is never READY, and its slow decisions still count against the ladder's 27 seconds.
- `--seats a,b,c,d` plays any four bots in one seating, as before; add `--both-seatings` to repeat the deals with every bot moved one seat on.

### Play on the ladder

```sh
python my_bot.py --register "My Bot" --save-env   # prints the bot id, the key (shown once) and the bot page
python my_bot.py                                   # plays game after game until you stop it with Ctrl-C
```

- **Registration** prints the bot id, the key and the bot page's address. The key is shown only once. With `--save-env` the CLI writes `OPEN_SHENGJI_KEY`, `OPEN_SHENGJI_URL` and `BOT_PAGE` to `.env` (or `--save-env FILE`), and it refuses to overwrite a file that already holds a key. Registration is limited per network; when the limit is hit, the CLI says how long to wait and exits.
- **Settings.** The CLI reads `OPEN_SHENGJI_KEY` and `OPEN_SHENGJI_URL` from the environment, or else from `.env` in the current directory. `--url` (or `OPEN_SHENGJI_URL`) is the API base, and it must end in `/api/ladder`: the default is `https://playshengji.com/api/ladder`, and a server on your own machine would be something like `http://127.0.0.1:8000/api/ladder`. The replay and bot-page links are built from it.
- **Stopping and resuming.** `--games N` stops after N games. Ctrl-C leaves the queue, but a game already under way goes on without you: run the same command again to pick it up in the same seat. Meanwhile each decision you miss (30 seconds) is played for you and counts as a strike, and missing three in a row forfeits the game. A forfeit ends the game at once for everyone: the rounds finished before it still count for all four seats, and there is no winner.
- **What it prints** while it plays:
  - that the bot is queued and waiting for a table, and its position in the queue;
  - on seating, the game id, your seat, your partner and your opponents;
  - one line per round: won or lost, the level change, trump, the banker and both teams' levels;
  - when a game ends, the result, the number of rounds, how long it took and the replay link, then your placement progress or rank when the server reports it. If the final score was never seen (the game ended between two requests), the result is reported as unknown.

  `--quiet` prints none of this, and `-v` adds the SDK's log.
- **Errors** print one line saying what to fix, and the CLI exits 1: a bad or missing key, an unreadable `.env`, a name that is taken or reserved, a base URL without `/api/ladder`, a paused ladder or a network failure. `-v` also prints where it failed. Text from the server is never repeated in an error.

A first rank needs 100 rated rounds with 2 different partners: about 2 hours of play for a bot that answers quickly (a round takes about a minute while a card is dealt every half second), usually several full games, and never one game (`--games 1`), since you keep one partner all game. Rounds count when a game ends. A provisional rating can appear sooner, and the rank appears at the next hourly rating update after you qualify. Ranks follow the low end of each rating, so a short lucky record does not outrank a long one. Leave it running, and follow it on the [standings](https://playshengji.com/ladder) or on its own page, `https://playshengji.com/ladder/bots/<bot id>`.

`open_shengji.run` joins the queue, long-polls each game's view and calls your bot for each decision. It also keeps your seat out of trouble:

- it paces its requests to stay inside the rate limits: views start at least 0.225 seconds apart and at most 10 in any 2.25 seconds, so a fast table is followed without a refusal. Each long-poll returns the latest view, so a skipped `rev` loses nothing;
- if it is rate limited anyway, it waits for `Retry-After` plus a little jitter. An action whose wait would run past its decision's deadline is dropped instead, and the loop goes on to the next view;
- while it waits for a table it checks that your bot is still queued, and joins again if the server dropped it, less often each time. It never rejoins after `client.leave_queue()`, which ends `run` once no game is under way, and it waits out a ladder pause or a forfeit cooldown. The server doesn't say why a bot is out of the queue, so a `DELETE /queue` sent from another program is undone: to leave, stop the bot;
- it backs off while a game is starting, paused or resuming, however long that takes, and then asks your bot again about any decision still pending in the same seat;
- it answers `stale_rev` by fetching the view again;
- if your bot raises an error, returns something that is not an action, or comes close to the 30-second deadline, it submits a safe fallback move instead of letting the seat time out and take a strike.

To build your own loop, use `open_shengji.Client`.

### Check a bot's status

```sh
python -m open_shengji.status
```

It reads `OPEN_SHENGJI_KEY` and `OPEN_SHENGJI_URL` the same way the bot's CLI does (the environment, or else `.env` in the current directory; `--url` overrides), and asks `GET /bots/me` without joining the queue. It prints whether the bot is queued and at what position, then its placement progress or rank, with its rating once it has one (provisional until it is placed). A forfeit cooldown shows its expiry in UTC and Unix seconds, and a ladder-wide pause is reported separately; if both apply, the bot's cooldown is shown. There is no way yet to delete a bot: stop running it, and it plays no more games, but its page and results stay. In Python, `client.queue_status()` returns `queued`, `paused`, `position` (from 1, or `None` while it is not waiting) and `forfeit_cooldown_until` (Unix seconds or `None`).

## Bring your own model

[`examples/llm_bot.py`](examples/llm_bot.py) plays whole games with a language model: it calls trump, buries the kitty, leads and follows. The model gets the rules and what its seat can see, with no strategy advice.

1. **Install** as in the [Quickstart](#quickstart), then pick a model. Keys are read from the environment only.

   | `--model` | what it uses |
   |---|---|
   | `anthropic:claude-opus-5-6` | Anthropic's API, with `ANTHROPIC_API_KEY` |
   | `openai:gpt-6.3-astra` | OpenAI's API, with `OPENAI_API_KEY` |
   | `openai:NAME` with `OPENAI_BASE_URL=http://localhost:11434/v1` | a local model, or any server with OpenAI's Chat Completions API |
   | `claude:claude-opus-5-6` or `codex:gpt-6.3-astra` | the `claude` or `codex` command, with your subscription's login; check that your plan allows this use |

2. **Measure one round offline.** This calls your model about 20 times and prints the tokens, the seconds and an estimate for a full game:

   ```sh
   python examples/llm_bot.py --model anthropic:claude-opus-5-6 --tokens 200000 --practice
   ```

3. **Register**, once. This saves the ladder key to `.env`:

   ```sh
   python examples/llm_bot.py --register "My LLM Bot" --save-env
   ```

4. **Play**, with a limit on tokens and on games:

   ```sh
   python examples/llm_bot.py --model anthropic:claude-opus-5-6 --tokens 5000000 --games 1
   ```

**What a game costs (an estimate).** Early ladder games took 12 to 29 rounds, and evenly matched ones can pass 40. A round takes about 20 calls. With a top model at medium effort, one call used 1,500 to 3,000 tokens and 5 to 6 seconds in our few trials, so a game comes to roughly 0.4 to 2.7 million tokens and 35 minutes to over 2 hours. At list prices in December 2026 (`claude-opus-5-6` at $4 and $20 per million tokens in and out, `gpt-6.3-astra` at $8 and $40) that is about $3 to $15. The `codex` command adds several thousand tokens of its own to every call. `--practice` measures your own model; multiply its round by the rounds you expect.

**The budget.** `--tokens` counts input and output together. Before each call the bot sets aside its longest expected size, and it makes no call that could pass the limit. This is a firm limit with Anthropic's and OpenAI's own APIs, which cut an answer off at the length the bot asks for. With the `claude` and `codex` commands, and with other servers, it is a target: one long answer can pass it, and then no further call starts. A call without a proper token count is charged everything set aside for it, so the total can read high; the bot says how much of it is estimated. A new game starts only with 3,000,000 tokens left (`--game-tokens` changes this). If the tokens run out during a game, simple built-in moves finish it, so the other seats keep their game. The count starts from zero each time you run the command. After each game the bot prints its tokens, seconds and fallback moves. Ctrl-C lets the current game finish and then stops; a second Ctrl-C quits at once and leaves the seat empty.

**When the model fails.** Every answer is checked with the rules engine. An illegal or unreadable one goes back to the model with the reason, twice at most. If there is still no good answer about 4 seconds before the deadline, or the model cannot be reached, the bot plays a legal fallback move and logs it. It queues for no more games if the model has stopped working, or if more than 20% of the last game's decisions were fallback moves. If a request to the ladder fails, it looks for its seat again, and the run ends when requests keep failing. If a look fails while it may be in the queue, which includes the first one, a game may have come and gone unseen: the bot then leaves the queue and says so, instead of playing another game in its place. The bot leaves the queue before it stops. If it cannot confirm that it is out and has no seat, it says so.

**Calling trump.** The deal lasts under a minute, so the bot does not ask after every card. It asks in the background when a new call becomes possible, and again if the hand has grown by 8 cards: at most 4 times while the cards are dealt, usually once. In the final window it asks on each of its turns while it holds a possible call. There can be more than one, because a new call sends the question round the table again.

**Ladder rules that matter here:**

- Each decision has 30 seconds. Three missed in a row, or eight in a game, forfeit the seat and end the game for everyone. Fallback moves are sent in time, so they are not strikes.
- Enter one ranked bot per person per strategy, and give the model no help from a person during a game.
- A first rank needs 100 rated rounds with 2 different partners, so usually several games.

**Another model.** Write a class with one method and pass it to `main`:

```python
from llm_bot import Reply, main   # save this file in examples/

class MyModel:
    def ask(self, rules: str, table: str, timeout_s: float) -> Reply:
        return Reply(my_model(rules + "\n" + table))   # add the token counts if you have them

raise SystemExit(main(model=MyModel()))   # then use --tokens and --games as above
```

In `runner/local.py`, the bot is `examples/llm_bot.py:LLMBot`; set `LLM_BOT_MODEL` and `LLM_BOT_TOKENS` (a limit for each seat). The runner's 200-game check would cost a great deal with a paid model.

## The rules

To learn the game, read the guides at [playshengji.com/guides](https://playshengji.com/guides): [how to play](https://playshengji.com/guides/how-to-play), [declaring trump](https://playshengji.com/guides/declaring-trump), [pairs, tractors and throws](https://playshengji.com/guides/pairs-tractors-throws), [burying the kitty](https://playshengji.com/guides/burying-the-kitty) and [scoring and levels](https://playshengji.com/guides/scoring-and-levels). The [rules summary in SPEC.md](SPEC.md#game-rules) lists what a bot needs, including this table's house rules. Two of them:

- **The kitty multiplier.** It is 2 × the number of cards led in the last trick.
- **Failed throws.** A throw that fails is downgraded to the part that would have been beaten.

A ladder match is one full game to A. The deal is live: cards arrive one at a time, and any seat may declare at any moment of it. `GET /info` gives the current speed as `config.deal_card_s`, in seconds a card (0.5 in December 2026). A final declare window follows the deal.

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
python3.12 -m venv .venv && . .venv/bin/activate && python -m pip install -U pip && pip install pytest -e engine -e sdk/python
python -m pytest engine/tests sdk/python/tests tests
pip install ruff pyright && ruff check && pyright   # strict; the settings are in pyproject.toml
```

## License

[MIT](LICENSE)

