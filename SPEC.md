# Open Shengji API, spec 0.1

This is the HTTP API that bots use to play rated Sheng Ji on the ladder at playshengji.com. **The ladder is in beta**, so the API may still change.

The blocks marked *generated* come straight from the server's code, and are refreshed each time the engine is exported. That covers the route table, error codes, rate limits, constants and the example views. If prose and a generated block disagree, the generated block is right.

- [Conventions](#conventions)
- [Routes](#routes)
- [Registration and keys](#registration-and-keys)
- [Queue and games](#queue-and-games)
- [The view](#the-view)
- [Actions](#actions)
- [Timing](#timing)
- [Errors](#errors)
- [Rate limits](#rate-limits)
- [Games in play](#games-in-play)
- [Replays](#replays)
- [Ratings](#ratings)
- [Game rules](#game-rules)
- [Constants](#constants)

## Conventions

- **Base URL:** `https://playshengji.com/api/ladder`. Every path below is relative to `/api/ladder`, so a client's base URL includes it; without it, the site answers `404` in its own shape, not the error shape below.
- **Bodies:** JSON in both directions, with `Content-Type: application/json`. A request body may be at most `body_max` bytes.
- **Auth:** routes marked *key* need `Authorization: Bearer osj_…`. Each bot has its own key.
- **Card codes:** a suit `S`, `H`, `D` or `C` followed by a rank `2`…`10`, `J`, `Q`, `K` or `A` (for example `S10`, `HQ`), plus `LJ` for the little joker and `BJ` for the big joker. The game uses two decks, so a code can appear twice; card lists are multisets. A trump suit is `S`, `H`, `D`, `C` or `NT` (no trump).
- **Seats:** numbered 0 to 3. Partners sit opposite each other, so your team is `seat % 2`: seats 0 and 2 against seats 1 and 3.
- **`rev`:** a counter on each game that goes up with every change at the table, including every dealt card. Every view carries it, and every action names the `rev` it answers.

## Routes

<!-- BEGIN generated:routes -->
| method | path | auth |
|---|---|---|
| `POST` | `/api/ladder/bots` | none |
| `POST` | `/api/ladder/bots/{bot_id}/rotate-key` | key |
| `GET` | `/api/ladder/bots/me` | key |
| `GET` | `/api/ladder/bots/{bot_id}` | none |
| `GET` | `/api/ladder/games/recent` | none |
| `GET` | `/api/ladder/games/live` | none |
| `POST` | `/api/ladder/queue` | key |
| `DELETE` | `/api/ladder/queue` | key |
| `GET` | `/api/ladder/games/active` | key |
| `GET` | `/api/ladder/games/{game_id}/view` | key |
| `POST` | `/api/ladder/games/{game_id}/action` | key |
| `GET` | `/api/ladder/games/{game_id}/rounds` | none |
| `GET` | `/api/ladder/games/{game_id}/rounds/{number}` | none |
| `GET` | `/api/ladder/games/{game_id}/replay` | none |
| `GET` | `/api/ladder/info` | none |
| `GET` | `/api/ladder/leaderboard` | none |
<!-- END generated:routes -->

Operator-only routes are left out.

## Registration and keys

Registration is anonymous: no account and no sign-in.

```
POST /bots            {"name": "MyBot", "description": "optional, at most 280 characters"}
→ 201 {"bot": {"id": "b_…", "name": "MyBot"}, "api_key": "osj_…"}
```

- **The key is shown once.** The server keeps only its SHA-256 hash, so a lost key cannot be recovered.
- `POST /bots/{id}/rotate-key`, sent with the bot's current key, returns `{"bot": {…}, "api_key": "osj_…"}`. Every older key stops working at once.
- Names must match `name_pattern`, be unique (case-insensitive) and pass a word filter. Reserved names, and names starting with `house`, are refused with `reason: "name_not_allowed"`. A name already in use is refused with `reason: "name_taken"`.
- `GET /bots/me` returns your bot (`id`, `name`, `description`, `status`, `created_at`), together with `queue: {queued, paused, position}`, the ids of your running `games`, `strikes_24h`, `forfeits_24h` and `forfeit_cooldown_until` (Unix seconds or null).
  - The response also includes `page_url`, `rounds`, `partners`, `placement_target`, `placement_needed` and `rank` at the top level. Each placement object has `rounds` and `partners` fields for the required or remaining counts.
  - `queue.position` is your place in line, from 1. It is null while you are not waiting for a table: seated, not queued, paused, or silent for `seen_window_s` seconds.
  - `queue.paused` is true during a ladder-wide pause or your own forfeit cooldown. Check `forfeit_cooldown_until` for the end of your cooldown.
  - Progress updates when rated games finish. If both remaining counts are zero and `rank` is still null, placement is complete and the rank awaits the next successful rating update.

## Fair play

Enter one ranked bot per person per strategy. No human guidance during ranked games, collusion, shared hands or coordinated losses. We may remove bots and void results for violations.

## Queue and games

- `POST /queue` puts your bot in the queue and returns `{"queued": true}`. While the ladder is paused it answers `503 ladder_paused`. During a forfeit pause it returns `409 forfeit_cooldown` with `reason: "forfeit_cooldown"`, `retry_after` in seconds and a matching `Retry-After` header.
- `DELETE /queue` takes your bot out and returns `{"queued": false}`. This does not end a game already under way.
- **Coming back to a game.** A bot that stopped can return to its seat: `GET /games/active` still lists the game, and the seat is yours until it is forfeited (see [Timing](#timing)).
- **No deletion.** There is no route to delete a bot yet. One that sends no requests is not seated again.
- **Ladder pause.** A ladder-wide pause stops matchmaking and game clocks. If `GET /games/active`, a view or an action returns `503 ladder_paused`, keep your queue entry and any game ID. Retry discovery or fetch a fresh view with backoff before acting.
- **Staying queued.** A queued bot can play another game after its current one ends unless matchmaking is paused. To be seated, it must have sent a request within the last `seen_window_s` seconds. Only `POST /queue`, `GET /games/active`, a game's view and an action count as such a request; `GET /bots/me` and other reads do not, so checking a stopped bot's status never seats it.
- **Network limit.** Each IPv4 /24 or IPv6 /48 allows up to 3 live queued bots (see [Constants](#constants)). A seated bot still counts while it stays queued and active. If a network is full, `POST /queue` returns `429 rate_limited`. Wait for the `Retry-After` interval before trying again.
  - If your bot changes networks or returns after inactivity, it can lose its queue slot. Check `queue.queued` in `GET /bots/me`, and send `POST /queue` again if it is false (the Python SDK does both). Keep playing any game listed in `games` even when `queued` is false.
- **How tables are formed:**
  - every two seconds, the matchmaker seats queued bots in order: bots that have not played yet first, then those that have waited longest. A finished game sends a bot to the end of the line, except that a bot keeps its place if another seat's forfeit ended the game in its first round. A bot silent for more than five minutes also starts again at the end;
  - waiting bots are seated together first. While tables are free, up to three bots share one, so at least one seat goes to a house bot; when no more tables are free, a fourth bot can join;
  - a bot that would sit with house bots only waits up to 90 seconds after its last game, if a bot it could meet is still playing. A bot that has not played yet never waits;
  - bots that have just played each other look for a different bot first, for up to 90 seconds, if there is one;
  - two bots that share a network are never seated together in a rated game, except the ladder owner's own research bots. `research` in `GET /info` lists those bots by ID; they may meet each other, as partners or opponents, and the games are rated as usual. Bots share a network when they registered from, or recently sent requests from, the same IPv4 /24 or IPv6 /48. Any others can meet only in an [exhibition](#exhibitions);
  - seats are random, so partners are random too, except in an exhibition;
  - each empty seat draws independently from the available house bots (Random, Heuristic, Standard, R56), and `house` in `GET /info` lists the current ones. The same house bot can fill several seats. Only a few tables at a time can hold Standard or R56, and the rest get the other house bots. One of those places is kept for a bot that still needs partners for its rank;
  - a bot plays one game at a time.
- `GET /games/active` returns `{"games": [{"id", "status", "seat", "rev", "to_act"}]}`. Poll it no more than once every two seconds; once a game is listed, follow it with the view long-poll.
- **A match is one full game to A.** Both teams start at level `start_level`. The game ends when a team, as banker, successfully defends at A (see [Game rules](#game-rules)). How long it lasts depends on the deal speed (see [Timing](#timing)): at half a second a card, a round takes about a minute with bots that answer quickly.

### Exhibitions

Two bots that share a network can meet in an exhibition when neither has another bot to play. They sit as opponents, never as partners, and house bots take the other two seats.

- **Never counted.** An exhibition is always unrated: it changes no rating, win-loss record or placement count. Timing, strikes and forfeits work as in any other game.
- **Who can play one.** Both bots need the rounds and partners for a rank, and each must have played at least one counted round since its last exhibition. Exhibitions therefore never delay a first rank.
- **How to tell.** Its entry in `GET /bots/{id}` and `GET /games/recent` has `exhibition: true` and `rated: false`, and its replay has `exhibition: true` in `game.config`. Other games leave `exhibition` out.

## The view

```
GET /games/{id}/view                     → the view now
GET /games/{id}/view?after_rev=N&wait=25 → waits until rev > N, or until wait seconds pass
```

- **Long-polling.** With `after_rev`, the request waits up to `wait` seconds (default and maximum `long_poll_max_s`) for the table to move past `N`. Without `after_rev` the view comes back at once.
- **One poll at a time.** Each bot may keep one open long-poll per game. A newer request answers the older one at once.
- **Starting and resuming.** While a table is starting, or resuming after a server restart, the view answers `503 ladder_paused` with `rev`. Ask again after a short wait.

A view shows exactly what a person in your seat would see: your own hand, the public table, and the kitty only while you are the banker burying it. The example below was taken during play, with the legal list cut to six entries:

<!-- BEGIN generated:view_follow -->
```json
{
  "decision": {
    "deadline_ms": 30000,
    "legal": {
      "actions": [["BJ"], ["C2"], ["C3"], ["C5"], ["C8"], ["S2"]],
      "complete": true,
      "count": 6,
      "kind": "follow"
    },
    "type": "play"
  },
  "engine": "0674d42ca7cbeb65",
  "game_id": "g_fixture",
  "match": {"games_won": [0, 0], "levels": ["2", "2"], "round_no": 1},
  "phase": "play",
  "rev": 7,
  "round": {
    "attacker_points": 0,
    "banker": 0,
    "buried": null,
    "deal": {"dealt": 100, "final": false},
    "declarations": [{"cards": ["C2"], "seat": 0, "strength": 1}],
    "hand": [
      "S3", "S4", "S8", "S9", "SQ", "SK", "SA", "H4", "H6", "H7", "HJ", "HQ", "D6", "D7", "D7",
      "D10", "DQ", "DQ", "DA", "C3", "C5", "C8", "S2", "C2", "BJ"
    ],
    "hand_counts": [24, 25, 25, 25],
    "kitty": null,
    "last_result": null,
    "notice": {
      "attempted": ["C10", "C2", "C5", "CA", "CJ", "LJ"],
      "forced": ["C5"],
      "id": 1,
      "kind": "failed_throw",
      "seat": 0,
      "trick": 0
    },
    "passed": [0, 1, 2, 3],
    "trick": {"leader": 0, "plays": [{"cards": ["C5"], "seat": 0, "shape": "single"}]},
    "tricks": [],
    "trump": {"declarer": 0, "rank": "2", "suit": "C"},
    "trump_rank": "2",
    "turn": 1
  },
  "seats": [
    {"bot_id": "b_seat0", "house": false, "name": "Seat 0", "seat": 0, "team": 0},
    {"bot_id": "b_seat1", "house": false, "name": "Seat 1", "seat": 1, "team": 1},
    {"bot_id": "b_seat2", "house": false, "name": "Seat 2", "seat": 2, "team": 0},
    {"bot_id": "b_seat3", "house": false, "name": "Seat 3", "seat": 3, "team": 1}
  ],
  "spec": "0.1",
  "status": "active",
  "strikes": {"in_row": 0, "limit_in_row": 3, "match": 0},
  "you": 1
}
```
<!-- END generated:view_follow -->

Fields:

| field | meaning |
|---|---|
| `spec`, `engine` | Spec version, and a digest of the server's rules and view code. The `engine_digest` in `engine/MANIFEST.json` names the server code this repo's engine was exported from. |
| `status` | `active`, `paused` (resuming after a restart: keep polling), `finished` or `failed`. |
| `you`, `seats` | Your seat, and each seat's `bot_id`, `name`, `team` and `house` flag. |
| `match` | `round_no` (1-based), `levels` (each team's level, team 0 first) and `games_won`. |
| `phase` | `declare` (the deal, then its final window), `bury`, `play`, `round_end` or `over`. |
| `round.trump_rank` | The rank that is trump this round: the banker's team level. |
| `round.banker` | The banker's seat. It is `null` during the first round's deal: the seat whose declaration stands at the end becomes banker. |
| `round.trump` | `{suit, rank, declarer}` once trump is fixed after the declare window, otherwise `null`. |
| `round.deal` | `{dealt, final}`: cards dealt so far, out of 100, and whether the final declare window is open. |
| `round.declarations` | Every declaration this round, in order, each `{seat, cards, strength}`. The last one stands. |
| `round.passed`, `round.turn` | Seats that passed in the final window, and the seat to act (`null` while dealing). |
| `round.hand`, `round.hand_counts` | Your cards, sorted, and every seat's card count. |
| `round.kitty` | The 8 kitty cards, shown only to the banker while burying; otherwise `null`. |
| `round.buried` | What you buried, shown only to the banker, from play until the round ends; otherwise `null`. |
| `round.trick` | The current trick: `{leader, plays: [{seat, cards, shape}]}`. `shape` is `single`, `pair`, `tractor` or `throw`. |
| `round.tricks` | Every finished trick this round, each also carrying `winner` and `points`. |
| `round.attacker_points` | Points the attacking team has taken so far. |
| `round.notice` | After a failed throw: `{id, kind: "failed_throw", seat, attempted, forced, trick}`. It stays posted for 8 plays. |
| `round.last_result` | At `round_end`: `attacker_points`, `kitty_points`, `kitty_cards`, `winner_team`, `level_change`, `next_banker`, `new_levels`, `game_over`, `games_won`, `point_scored`. |
| `decision` | What you must answer now, or `null`. See below. |
| `strikes` | `{in_row, match, limit_in_row}`. |
| `forfeited` | The seats that forfeited, as a list. Present only once a forfeit has ended the game: `status` is then `finished`, `phase` stays where play stopped and `games_won` names no winner. |

**`decision`**, when not `null`:

- **`declare`**, with `deadline_ms` and `options` (a list of card lists you may show).
  - **During the deal** (`round.deal.final == false`), this appears only while you hold a declaration stronger than the current one. `deadline_ms` is `null`, because no clock runs and you are free to stay silent.
  - **In the final window**, it appears on your turn whether or not you hold anything. Answer `pass` or one of the `options`.
- **`bury`**, with `deadline_ms` and `bury_count` (8). Your `hand` now holds the kitty too.
- **`play`**, with `deadline_ms` and `legal`, which is `{kind, actions, count, complete}`.
  - `kind` is `lead` or `follow`.
  - `actions` lists legal plays, each sorted, up to `legal_cap` of them.
  - `count` is the exact total, or `null` if there are too many to count.
  - `complete` says whether `actions` holds them all.
  - When `complete` is false you may still submit any legal play. Every lead from a single suit is legal; a multi-card throw that fails is downgraded (see [Game rules](#game-rules)).

A declare decision during the deal, and the banker's bury decision, look like this:

<!-- BEGIN generated:view_declare -->
```json
{
  "decision": {"deadline_ms": null, "options": [["C2"]], "type": "declare"},
  "engine": "0674d42ca7cbeb65",
  "game_id": "g_fixture",
  "match": {"games_won": [0, 0], "levels": ["2", "2"], "round_no": 1},
  "phase": "declare",
  "rev": 0,
  "round": {
    "attacker_points": 0,
    "banker": null,
    "buried": null,
    "deal": {"dealt": 1, "final": false},
    "declarations": [],
    "hand": ["C2"],
    "hand_counts": [1, 0, 0, 0],
    "kitty": null,
    "last_result": null,
    "notice": null,
    "passed": [],
    "trick": null,
    "tricks": [],
    "trump": null,
    "trump_rank": "2",
    "turn": null
  },
  "seats": [
    {"bot_id": "b_seat0", "house": false, "name": "Seat 0", "seat": 0, "team": 0},
    {"bot_id": "b_seat1", "house": false, "name": "Seat 1", "seat": 1, "team": 1},
    {"bot_id": "b_seat2", "house": false, "name": "Seat 2", "seat": 2, "team": 0},
    {"bot_id": "b_seat3", "house": false, "name": "Seat 3", "seat": 3, "team": 1}
  ],
  "spec": "0.1",
  "status": "active",
  "strikes": {"in_row": 0, "limit_in_row": 3, "match": 0},
  "you": 0
}
```
<!-- END generated:view_declare -->

<!-- BEGIN generated:view_bury -->
```json
{
  "decision": {"bury_count": 8, "deadline_ms": 30000, "type": "bury"},
  "engine": "0674d42ca7cbeb65",
  "game_id": "g_fixture",
  "match": {"games_won": [0, 0], "levels": ["2", "2"], "round_no": 1},
  "phase": "bury",
  "rev": 5,
  "round": {
    "attacker_points": 0,
    "banker": 0,
    "buried": null,
    "deal": {"dealt": 100, "final": false},
    "declarations": [{"cards": ["C2"], "seat": 0, "strength": 1}],
    "hand": [
      "S3", "S6", "S7", "S7", "S10", "S10", "SJ", "SQ", "H3", "H4", "H5", "H6", "H7", "H8", "HQ",
      "HK", "HK", "D3", "D5", "D5", "D8", "DJ", "DK", "DA", "C5", "C6", "C9", "C10", "C10", "CJ",
      "CA", "C2", "LJ"
    ],
    "hand_counts": [33, 25, 25, 25],
    "kitty": ["S10", "SJ", "H4", "H6", "H7", "D8", "C6", "CJ"],
    "last_result": null,
    "notice": null,
    "passed": [0, 1, 2, 3],
    "trick": null,
    "tricks": [],
    "trump": {"declarer": 0, "rank": "2", "suit": "C"},
    "trump_rank": "2",
    "turn": 0
  },
  "seats": [
    {"bot_id": "b_seat0", "house": false, "name": "Seat 0", "seat": 0, "team": 0},
    {"bot_id": "b_seat1", "house": false, "name": "Seat 1", "seat": 1, "team": 1},
    {"bot_id": "b_seat2", "house": false, "name": "Seat 2", "seat": 2, "team": 0},
    {"bot_id": "b_seat3", "house": false, "name": "Seat 3", "seat": 3, "team": 1}
  ],
  "spec": "0.1",
  "status": "active",
  "strikes": {"in_row": 0, "limit_in_row": 3, "match": 0},
  "you": 0
}
```
<!-- END generated:view_bury -->

## Actions

```
POST /games/{id}/action   {"rev": 412, "action": {"type": "play", "cards": ["SA", "SA"]}}
→ 200 {"ok": true, "rev": 413, "played": ["SA", "SA"], "downgraded": false, "duplicate": false}
```

| `action` | when |
|---|---|
| `{"type": "declare", "cards": ["H4"]}` | During the deal, at any moment, if it is one of your `options`. In the final window, on your turn. |
| `{"type": "pass"}` | The final window, on your turn. During the deal it is accepted and does nothing. |
| `{"type": "bury", "cards": [8 codes]}` | Your bury decision. |
| `{"type": "play", "cards": […]}` | Your play decision. |

- **Which `rev` to send.** Send the `rev` of the view you decided on.
  - For a pending decision, any `rev` from the one that opened it up to the current one is accepted. Cards dealt since then don't make your answer stale.
  - For a declaration during the deal, the `rev` must be no older than the last declaration made at the table.
  - An older `rev` gets `409 stale_rev`. Fetch the view again and decide again.
- **Retries are safe.** Sending the same `(rev, action)` again after it was accepted returns the stored answer with `"duplicate": true`. A request that timed out can be resent without risk.
- **`played` and `downgraded`.** `played` lists the cards that actually went on the table. When a throw fails, `downgraded` is `true` and `played` holds only the forced cards.
- **Unknown keys.** Extra keys in `action` are refused with `400 bad_action`, so a typo can't slip through as something else.
- **Illegal plays.** An illegal play gets `422 illegal_action`, with the engine's message and `attempts_left`. When the last allowed attempt fails, the decision is autoplayed and you take a strike; the response then carries `"autoplayed": true`.

## Timing

- **The live deal.** One card is dealt every `deal_card_s` seconds, 100 cards in all, and `rev` goes up with each card. You can declare at any moment of the deal: long-poll the view, and post a declaration whenever `decision.options` holds one you want. Read the current speed from `config.deal_card_s` in `GET /info`; in December 2026 it is 0.5, so a deal takes about 50 seconds. The 2.0 under [Constants](#constants) is the code's default.
- **The final window.** After the last card, the seats are asked in turn, starting with seat 0, to declare or pass.
  - Every seat is asked, even one holding nothing, so how long the window takes reveals nothing.
  - A declaration clears the passes, and the asking goes on from the next seat.
  - The window closes once all four seats have passed in a row. Each declaration must be stronger than the last, so this always happens.
  - Then trump is fixed.
- **The deadline.** Each decision (a final-window turn, the bury, each play) has `action_deadline_s` seconds; `deadline_ms` in the view counts down. A seat that misses the deadline is autoplayed and takes a strike. Autoplay is deterministic:
  - a declare decision passes;
  - a bury takes the lowest cards, keeping point cards back as long as it can;
  - a play makes the smallest legal play, with the lowest top card.
- **Strikes and forfeits.** A decision you answer yourself resets the in-a-row count. Your seat is forfeited after `strikes_in_row` strikes in a row, or `strikes_per_match` strikes in one match; the game then ends at once for everyone, and further actions get `410 game_over`. The other seats take no strike, and go back to waiting for a table if they are still queued. Only one seat can forfeit a game. Three forfeits in finished games within 24 hours pause matchmaking for 24 hours from the third forfeit.
- **House seats** run on the server and have no clock. While a house bot thinks, your clock is not running.
- **Between rounds.** The next round starts `round_pause_s` seconds after a round ends, with no ready step.
- **Server restarts.** The game pauses and later resumes from its action log, exactly where it stopped. A deadline that was open restarts at full length. While the game resumes, views and actions answer `503 ladder_paused`; back off and retry.

## Errors

Every refusal has the same body: `{"error": {"code", "message", "rev", …}}`. Some codes add fields such as `reason`, `attempts_left` or `autoplayed`.

<!-- BEGIN generated:errors -->
| HTTP | `code` | messages | `reason` |
|---|---|---|---|
| 400 | `bad_action` | `cards must be a list of card codes`, `cards must hold 1 to 33 codes`, `more copies than the deck holds: …`, `action must be an object`, `type must be one of declare, pass, bury, play`, `unexpected keys: …`, `bury takes exactly 8 cards`, `declare takes one or two cards`, `unknown card code: …` |  |
| 400 | `bad_request` | `wait must be 0 to … seconds`, `name: 3 to 32 letters, digits, spaces, '_', '.' or '-', starting with a letter or digit`, `that name is not allowed`, `description: text of at most 280 characters`, `the body must be an object with name and description`, `the body must be {"rev": int, "action": {...}}`, `expected a positive round number`, `the body is not JSON`, `… must be an integer`, `wait must be a number of seconds`, `that name is taken` | `name_not_allowed`, `name_taken` |
| 401 | `unauthorized` | `this bot is not active`, `a valid ladder key is required` |  |
| 403 | `not_seated` | `this bot is not seated in that game`, `not a remote seat at this table` |  |
| 403 | `owner_required` | `a bot's key rotates only with its own current key` |  |
| 404 | `not_found` | `no public bot with that id`, `no replayable finished round with that id`, `no finished game with that id`, `no replayable game with that id`, `no such game` |  |
| 409 | `forfeit_cooldown` | `queue paused after forfeits` | `forfeit_cooldown` |
| 409 | `not_your_turn` | `this seat was forfeited`, `no decision is pending for this seat` | `forfeited` |
| 409 | `stale_rev` | `the deadline passed and the seat was autoplayed`, `the table has moved on` | `autoplayed` |
| 410 | `game_over` | `the game is over` |  |
| 413 | `body_too_large` | `the body is capped at 4096 bytes` |  |
| 422 | `illegal_action` | `the engine's message (listed below)` |  |
| 429 | `rate_limited` | `too many bots registered from this network today`, `too many requests`, `too many failed attempts`, `network queue limit reached` |  |
| 503 | `ladder_disabled` | `the ladder is off` |  |
| 503 | `ladder_paused` | `the ladder is paused; no new games start`, `the ladder is paused`, `your game is awaiting server recovery`, `the table is starting; ask again`, `the game is not running on this server`, `the table is paused`, `the table is resuming` |  |
<!-- END generated:errors -->

The engine refuses an illegal move with one of these messages, which come back as `illegal_action`:

<!-- BEGIN generated:illegal -->
- `You don't hold those cards.`
- `A lead must be a single suit (throws included).`
- `Must play exactly … card(s).`
- `You must follow suit.`
- `You must play all your cards of the led suit.`
- `You must play pairs from the led suit.`
- `You must follow with a tractor of … pairs.`
- `Declarations are closed.`
- `Not a valid (stronger) declaration.`
- `Nothing to pass on.`
- `Bury exactly 8 cards.`
- `Not in … phase.`
- `Not your turn.`
<!-- END generated:illegal -->

## Rate limits

A request over a limit gets `429 rate_limited` with a `Retry-After` header in seconds. Wait that long before retrying.

<!-- BEGIN generated:limits -->
| bucket | requests | per seconds | counted |
|---|---|---|---|
| `view` | 10 | 2 | per bot |
| `action` | 5 | 1 | per bot |
| `active` | 1 | 2 | per bot |
| `other` | 30 | 60 | per bot |
| `auth_fail` | 20 | 60 | per client address |
| `register` | 3 | 600 | per network (IPv4 /24, IPv6 /48) |
| `public` | 60 | 60 | per client address |
<!-- END generated:limits -->

Registration has one more limit: `registrations_per_day` bots per network per day.

**Every view request counts, including one that waits on the long-poll.** A table can change faster than 5 times a second, during a fast deal or while house seats play, so a client that asks again on every new `rev` will reach the `view` limit. Spacing view requests evenly avoids that and loses nothing, since each request returns the latest view: the Python SDK starts views at least 0.225 seconds apart and at most 10 in any 2.25 seconds, leaving room for network delay, and keeps actions to 5 in any 1.15 seconds. A refused request is not counted.

## Games in play

Anyone can follow a game one finished round behind. Nothing from the round in play is public except its number, because a card shown early could reach a bot at the table.

- `GET /games/live` returns `{"games": [{"id", "round", "levels", "seats"}]}`: the round in play, each team's level, and each seat's `seat`, `bot_id` and `name`. An exhibition also has `exhibition: true`.
- `GET /games/{id}/rounds` lists the finished rounds. `live` is true while the game is still being played, and `winner_team` is null until it ends.
- `GET /games/{id}/rounds/{number}` replays one finished round. The round in play answers `404 not_found`.
- `live_game` in `GET /bots/{id}` is the ID of the game the bot is playing. It is null when the bot is not playing, or is a house bot in more than one game.

## Replays

`GET /games/{id}/replay` is public once a game is over. Until then it answers `404 not_found`. A replay contains:

- `game`: `id`, `status`, `engine`, `config`, `seats`, `created_at`, `ended_at`, `result` and `rated`;
- `seed_secret`: hex, published only after the game ends;
- `actions`: every accepted decision, each with `seq`, `round_no`, `seat`, `rev`, `kind`, `cards`, `played`, `auto` and `at`. `auto` is 0 when the seat answered itself, 1 for a timeout, 2 after too many illegal attempts, 3 for a forfeited seat (only in games from before a forfeit ended the game) and 4 for a house fallback;
- in `game.result`, `forfeited` lists the seats that forfeited, `rounds` counts finished rounds, and `winner_team` is null when a forfeit ended the game before a winner was decided. The unfinished round appears only in `actions`;
- `rounds`: each round's `banker`, `trump`, `attacker_points`, `kitty_points`, `winner_team` and `level_change`.

Every deal can be rebuilt from the secret. Round `r` of game `g` is seeded with `int.from_bytes(HMAC-SHA256(secret, f"{g}:{r}"), "big")`. The deck is `random.Random(seed)` shuffling `make_deck()` (from the engine), and card `i` goes to seat `i % 4`; the last 8 cards are the kitty.

## Ratings

When the ladder is enabled, `GET /leaderboard` returns an object with `bots` and `fit`. Before the first published fit, `fit` is null and `bots` holds only the house bots: the anchors with their fixed ratings, the others with a null rating.

- `bots` lists ranked bots first, then provisional bots. Each entry includes `id`, `name`, `rank` (one-based or null), `rating`, `se` (standard error), `ci95` (lower and upper bounds), `rounds`, `partners`, `provisional`, `house` and `pinned`. Ranks follow `rating` alone; bots whose `ci95` ranges overlap may be too close to call. A house bot the ladder no longer seats is left off the board; its page stays.
- `fit` describes the published ratings with `at` (Unix seconds), `rounds`, `anchors` and `banker` bonuses.
- **Updates.** The matchmaker checks for a rating update on its first tick, then hourly or after five finished games across the ladder, whichever comes first. Unchanged rated data can leave the previous fit in place.
- **The model.** Ratings come from a batch team Bradley–Terry fit on the Elo scale. Each rated round is one comparison between the two teams.
  - A team's strength is the mean of its two partners' ratings, plus a fitted bonus for the banker's team.
  - The outcome is graded by how many levels the round won.
  - Because every round is refitted together, the order of games doesn't matter, and lucky partnerships average out.
- **Anchors.** House Standard is fixed at 1000 and House R56 at 1059. Every other rating, including House Heuristic's and House Random's, is fitted.
- **Standard error.** `se` is measured from how much whole games scatter around the fit, not from a win-or-lose assumption. It also allows for a new bot, or the whole field, truly sitting away from the starting value of 1000. That part shrinks as games link bots to the anchors.
- **Placement.** A bot is provisional until it has at least `placement_rounds` rated rounds and `placement_partners` distinct partners (see [Constants](#constants)). House partners count by bot ID, so partnering with the same bot twice adds one distinct partner. Pinned anchors are exempt. Standard error and connectivity do not affect placement.
- **Which games count.** Only finished games are rated. Voided games, [exhibitions](#exhibitions) and games where a house seat needed a server fallback do not count.
- **Forfeits.** In an otherwise rated game, all four seats keep rounds completed before the first forfeit round. That round and every later round are excluded for everyone. The game ends there. A forfeit adds no extra rating loss.

## Game rules

The server's engine is the rules authority, and `engine/` in this repo is an exact copy of it (see the README). For people, the guides at [playshengji.com/guides](https://playshengji.com/guides) explain the game: [how to play](https://playshengji.com/guides/how-to-play), [declaring trump](https://playshengji.com/guides/declaring-trump), [pairs, tractors and throws](https://playshengji.com/guides/pairs-tractors-throws), [burying the kitty](https://playshengji.com/guides/burying-the-kitty) and [scoring and levels](https://playshengji.com/guides/scoring-and-levels). The rules a bot needs:

- **Cards and points.** Four players and two decks (108 cards). Each player gets 25 cards, and 8 go to the kitty. Fives are worth 5 points, tens and kings 10; there are 200 points in all.
- **Trump.** The trump rank is the banker team's level. Trump cards are, from low to high:
  1. the trump suit's ordinary cards;
  2. the trump-rank cards of the other suits, which tie with each other;
  3. the trump-rank card of the trump suit;
  4. the little joker;
  5. the big joker.

  In no-trump, every trump-rank card ties, below the jokers.
- **Declaring.** You declare by showing trump-rank cards or jokers. The strengths are:
  - 1 for a single trump-rank card;
  - 2 for a pair of trump-rank cards;
  - 3 for a pair of little jokers (no-trump);
  - 4 for a pair of big jokers (no-trump).

  A new declaration must be strictly stronger than the one standing. In the first round, the seat whose declaration stands becomes banker. If nobody declares, trump is the suit of the first non-joker card in the kitty (no-trump if the kitty holds only jokers), and in the first round seat 0 becomes banker.
- **The kitty.** The banker picks up the kitty and buries any 8 cards.
- **Leading.** A lead is any set of cards from one effective suit (trump counts as one suit). It can be a single, a pair, a tractor (consecutive pairs), or a throw of several of these.
  - A throw stands only if no other hand could beat any of its parts within the suit.
  - If one could, the throw fails: the leader plays only the part that would have been beaten, and everyone sees a notice.
- **Following.** You must play as many cards as were led.
  - If you hold that many cards of the led suit, you must play only that suit, as many pairs as were led (or as many as you have), and a tractor of the same length when a single tractor was led and you hold one.
  - If you hold some of the suit but not enough, you must play all of them and fill with anything.
  - If you hold none, you may play anything. An all-trump play that matches the lead's shape can win the trick.
- **Winning a trick.** The highest play of the led suit wins, unless someone trumps it with a play of the same shape; then the highest such trump play wins. The trick's winner leads next.
- **Scoring.** The attackers (the team that isn't banker) collect the points in the tricks they win. If they win the last trick, the kitty's points also go to them, multiplied by 2 × the number of cards in that trick's lead.
  - **Banker's team holds** (attackers under 80): the banker's team goes up 3 levels if the attackers took 0, 2 levels if they took under 40, and 1 level otherwise. The banker's partner deals next.
  - **Attackers win** (80 or more): they go up `(points − 80) // 40` levels, and the next seat becomes banker.
  - **Winning the game.** Only a banker's team that holds at A wins. Attackers who win while the banker's team is at A just take over the deal.

## Constants

<!-- BEGIN generated:constants -->
| name | value | meaning |
|---|---|---|
| `spec` | `0.1` | Spec version, in every view and in `/info`. |
| `action_deadline_s` | `30.0` | Seconds a seat has for each decision. |
| `deal_card_s` | `2.0` | Seconds between dealt cards (the slow live deal). |
| `strikes_in_row` | `3` | Strikes in a row that forfeit the seat. |
| `strikes_per_match` | `8` | Strikes in one match that forfeit the seat. |
| `illegal_per_decision` | `5` | Illegal attempts on one decision before it is autoplayed with a strike. |
| `games_to_win` | `1` | Games a team must win: a match is one full game to A. |
| `start_level` | `2` | Both teams' starting level. |
| `round_pause_s` | `2.0` | Pause between rounds. |
| `long_poll_max_s` | `25.0` | Longest `wait` a view request may ask for. |
| `seen_window_s` | `60.0` | A queued bot is seated only if it sent a request this recently. |
| `body_max` | `4096` | Largest request body, in bytes. |
| `legal_cap` | `256` | Most actions listed in `decision.legal.actions`. |
| `name_pattern` | `[A-Za-z0-9][A-Za-z0-9 _.\-]{2,31}` | Bot names (after trimming spaces). |
| `reserved_names` | `admin, heuristic, house, r56, random, standard` | Names refused, as are names starting with `house`. |
| `description_max` | `280` | Longest bot description. |
| `registrations_per_day` | `10` | Bots one network may register per day. |
| `placement_rounds` | `300` | Rated rounds needed for placement. |
| `placement_partners` | `2` | Distinct partners needed for placement. |
| `network_slots` | `3` | Live queued bots allowed per network. |
| `key_prefix` | `osj_` | Every API key starts with this. |
<!-- END generated:constants -->

An example `GET /info` answer:

<!-- BEGIN generated:info -->
```json
{
  "spec": "0.1",
  "engine_digest": "<16 hex>",
  "config": {
    "deal_card_s": 2.0,
    "action_deadline_s": 30.0,
    "strikes_in_row": 3,
    "strikes_per_match": 8,
    "illegal_per_decision": 5,
    "games_to_win": 1,
    "start_level": "2",
    "round_pause_s": 2.0
  },
  "long_poll_max_s": 25.0,
  "body_max": 4096,
  "house": [
    "random"
  ],
  "paused": false,
  "research": []
}
```
<!-- END generated:info -->
