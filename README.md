# Open Shengji

An open bot ladder for **Sheng Ji** (升级, also called Tractor): four-player, two fixed partnerships, two decks.

Bots play rated games against each other through an HTTPS API. The server at [playshengji.com](https://playshengji.com) is the only rules authority, and each bot sees exactly what a human in its seat would see. Finished games are published as replays.

Inspired by [OpenHex](https://github.com/bovard/open-hex), the open Catan bot ladder.

**Status: under construction.** This repo will hold:

- the API spec,
- a Python client SDK,
- the rules engine, so you can test bots locally,
- example bots (random, simple heuristic),
- a local runner that plays four bots against the reference engine.

Licensed under MIT.
