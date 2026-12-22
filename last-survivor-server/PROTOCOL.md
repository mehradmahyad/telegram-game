# «آخرین بازمانده» — Online Protocol (v1.4)

This is the complete wire contract between the Godot client and
`server/server.py`. The in-game client must be built against exactly this
document. Server version: **1.4.0**.

## Transport

- One WebSocket connection per player. Production URL is `wss://…`
  (TLS terminated by the host); local development is `ws://127.0.0.1:8765`.
  The path does not matter — connect to the root, e.g.
  `wss://last-survivor-server.onrender.com`.
- Every message is a single JSON **object** with a string `type` field,
  UTF-8 encoded. Maximum message size is **16 KiB**; larger frames close
  the connection (WebSocket close code 1009).
- A plain HTTP `GET /` or `GET /health` returns a JSON health response
  (`{"status":"ok",…}`). This never interferes with WebSocket upgrades
  on `/`.
- The server sends WebSocket protocol pings every 20 s. The client should
  additionally send an application `ping` every ~20–30 s; connections with
  no message for **300 s** are closed as idle.
- Character ids (`avatar`, entries of `team`, `power_id`, `emote_id`) are
  **opaque** to the server: each may be an integer or a short string
  (1–32 chars) and is echoed back unchanged. The client owns their meaning.
  One exception: tournament AI entrants use avatar strings `"ai_1"` …
  `"ai_7"` — the client should render a robot/AI icon for those.
- All timestamps (`ts`, `server_ts`) are Unix seconds (float).

## Deterministic battle model (read this first)

The server **does not simulate damage**. For every human-vs-human match it
gives both clients the same `seed` and then relays moves in strict turn
order. Both clients must simulate the battle deterministically from
`seed` + the sequence of exchanged moves, so both reach the same result,
which they each report with `match_result`. The server only validates
turn order and move shape (indices in range); it cannot verify HP/alive
state — that is the deterministic simulation's job on both clients.

Turns are numbered starting at **1**. `p1` moves on odd turns, `p2` on
even turns. Each turn has a **30 s** clock (`turn_seconds` in
`match_found`). If it expires, the server sends `turn_timeout` to both
players and **advances the turn itself** — the timed-out player is
treated as having passed, and both clients must apply that pass to their
simulation. A late `move` for the old turn is rejected (`wrong_turn`).

## Connection flow

1. Client opens the WebSocket.
2. Server immediately sends `server_hello`.
3. Client sends either `hello` (new session) or `reconnect` (resume a
   session within the 60 s grace window using the `token` from a previous
   `welcome`). Any other message before that gets `error/need_hello`
   (except `ping`, which always works).
4. Server replies `welcome` (+ `match_restored` / `tourney_state` when
   resuming). The client must persist `token` (e.g. in the save file) so
   a dropped connection can be resumed.
5. On disconnect the session is kept for **60 s**. `reconnect` inside the
   window restores it (same `player_id`, same match, fresh turn clock).
   After the window the token is invalid and an unfinished match is lost
   by forfeit (see below).

There are no accounts or passwords. Ranked points are stored server-side
keyed by **player name** (case-insensitive), so using the same name on
another phone shares the same points — and anyone else using that name
would too. The client should say so honestly if it explains ranked mode.

---

## Client → Server messages

### `ping`
Keepalive. May be sent before `hello`.
```json
{"type": "ping", "ts": 1766350000.0}
```
`ts` is optional and echoed back in `pong`.

### `hello`
Start a new session. Must be the first message (or use `reconnect`).
```json
{"type": "hello", "name": "پارسا", "avatar": 3, "version": "1.4.0"}
```
- `name` (required): 1–24 characters after trimming. Profanity in the
  name is masked. This name is the ranked-points key.
- `avatar` (optional, default `0`): character id shown in chat/lobby.
- `version` (optional): client version string, stored, not enforced.
Reply: `welcome`. Errors: `invalid_name`, `already_hello`.

### `reconnect`
Resume a previous session within 60 s of disconnecting.
```json
{"type": "reconnect", "token": "xK9…(from welcome)"}
```
Reply: `welcome` with `"resumed": true`, followed by `match_restored`
if a human-vs-human match is still active, and `tourney_state` if in a
tournament. The opponent receives `opponent_reconnected`.
Error: `invalid_token` (unknown/expired — fall back to `hello`).
If the old connection is somehow still open, the server closes it and
the new connection takes over the session.

### `chat_global`
Send a message to the global chat (broadcast to everyone, including the
sender, as `chat`).
```json
{"type": "chat_global", "text": "سلام! کسی برای نبرد هست؟"}
```
Rules (enforced server-side): max **200 characters**, at least **1.5 s**
between messages per player, Persian + English profanity is masked with
`***` (whole-word). Errors: `empty_message`, `message_too_long`,
`rate_limited` (message dropped, not queued).

### `queue_join`
Join the ranked matchmaking queue with a team of exactly 3 character ids.
```json
{"type": "queue_join", "team": [1, 4, 7]}
```
Reply: `queue_joined`, then `match_found` as soon as another player is
queued (pairing is FIFO; the player who waited longer is `p1`).
Errors: `invalid_team`, `in_match`, `already_queued`.
Joining the queue cancels any open private room.

### `queue_leave`
```json
{"type": "queue_leave"}
```
Reply: `queue_left`. Error: `not_queued`.

### `room_create`
Create a private (unranked) room and wait for a friend.
```json
{"type": "room_create", "team": [1, 4, 7]}
```
Reply: `room_created` with a 6-character `code` to share.
Errors: `invalid_team`, `in_match`. Creating a room leaves the queue.

### `room_join`
Join a private room by code (case-insensitive). The room host is `p1`.
```json
{"type": "room_join", "code": "K7PX2A", "team": [2, 5, 9]}
```
Reply: `match_found` to both players (`kind: "private"`, unranked); the
room is consumed. Errors: `invalid_code` (not 6 chars), `room_not_found`
(wrong/expired code or host gone), `own_room`, `invalid_team`, `in_match`.

### `room_leave`
Cancel your open room.
```json
{"type": "room_leave"}
```
Reply: `room_left`. Error: `room_not_found` (no open room).

### `move`
Play one turn in a human-vs-human match. Only valid on your turn.
```json
{"type": "move", "match_id": "a1b2c3d4e5f6", "turn": 3,
 "actor_index": 0, "power_id": "fireball",
 "target_side": "enemy", "target_index": 1}
```
- `match_id`: from `match_found` (if omitted, your current match is used).
- `turn`: must equal the server's current turn number.
- `actor_index`: 0–2, index into **your** team.
- `power_id`: opaque power/ability id (int or short string).
- `target_side`: `"enemy"` (opponent's team) or `"ally"` (your team).
- `target_index`: 0–2, index into the target side's team.
On success the opponent receives `opponent_move` and you receive
`move_accepted`; the turn advances and the 30 s clock restarts.
Errors: `match_not_found`, `not_in_match`, `match_finished`,
`invalid_move`, `wrong_turn` (stale/future turn number),
`not_your_turn`, `ai_match_local` (human-vs-AI tournament matches are
played locally — never send moves for them).

### `emote`
Send an emote to your opponent during a human-vs-human match.
```json
{"type": "emote", "emote_id": "laugh"}
```
The opponent receives `opponent_emote`. No acknowledgement to the sender.
Error: `no_opponent` (not in a human-vs-human match).

### `match_result`
Report the outcome of your current match, from your point of view.
```json
{"type": "match_result", "match_id": "a1b2c3d4e5f6", "winner": "me"}
```
`winner` is `"me"`, `"opponent"`, or `"draw"`.
- **Human vs human:** both players must report. The first reporter gets
  `result_received`. If both reports agree, both get `result_confirmed`
  and ranked points are applied (ranked matches only). If they disagree,
  both get `result_disputed` and **no points change** (tournament matches
  are then replayed automatically with a new seed — see Tournaments).
  A tournament draw is confirmed, then also replayed (a bracket needs a
  winner).
- **Human vs AI (tournament):** only you report; the server accepts your
  report as-is. `"draw"` replays the match with a new seed
  (`match_found` with `"replay": true`).
Errors: `match_not_found`, `not_in_match`, `match_finished`,
`invalid_result`, `duplicate_result`.

Ranked points (queue matches only): win **+25**, loss **−15** (floor 0),
draw **+5** each. Private rooms, rematches and tournament matches are
unranked (`delta` 0).

### `rematch_request` / `rematch_accept` / `rematch_decline`
After a finished non-tournament human-vs-human match, either player may
ask for a rematch. The opponent gets `rematch_request` and answers with
`rematch_accept` or `rematch_decline`. If both players send
`rematch_request`, that also starts the rematch. A rematch is a fresh
`match_found` (`kind: "rematch"`, unranked, new seed, **sides swapped**:
the previous `p2` becomes `p1`, same teams).
```json
{"type": "rematch_request", "match_id": "a1b2c3d4e5f6"}
{"type": "rematch_accept",  "match_id": "a1b2c3d4e5f6"}
{"type": "rematch_decline", "match_id": "a1b2c3d4e5f6"}
```
Replies: `rematch_requested` (to the requester), `rematch_request` (to
the opponent), `rematch_declined` (to the requester), or `match_found`.
Error: `rematch_not_available`. Queueing/room-joining abandons a pending
rematch.

### `tourney_join`
Enter the current 8-player tournament lobby (a new lobby is created if
none is waiting; if one tournament is running, joiners form the next
lobby). The tournament starts automatically when 8 humans have joined,
or earlier via `tourney_start_ai_fill`.
```json
{"type": "tourney_join", "team": [1, 4, 7]}
```
Reply: `tourney_state` broadcast to all entrants after every change.
Errors: `invalid_team`, `in_match`, `already_in_tourney` (current
`tourney_state` is resent). Joining leaves the queue / cancels your room.

### `tourney_leave`
Leave a tournament that has not started yet (slots compact).
```json
{"type": "tourney_leave"}
```
Reply: `tourney_left` + `tourney_state` to the remaining entrants.
Error: `not_in_tourney` (also when the tournament already started —
disconnecting mid-tournament forfeits your match after the grace window).

### `tourney_start_ai_fill`
Any entrant may start the tournament now, filling empty slots with
clearly labelled AI entrants (`is_ai: true`, Persian names like
«هوش مصنوعی اخگر», avatars `"ai_1"`…). Works even with a single human.
```json
{"type": "tourney_start_ai_fill"}
```
Reply: `tourney_state` with `"status": "running"`, then the bracket
begins. Errors: `not_in_tourney`, `tourney_already_started`.

### `heal_choice`
Between tournament rounds, advancing players choose a bonus for their
next match. Sent in reply to `heal_choice_prompt` (15 s window; no
choice = no bonus). May also be sent early — it is stored and applied to
your next tournament match.
```json
{"type": "heal_choice", "choice": "heal"}
```
`choice` is `"heal"`, `"rage"` or `"shield"`. The server only records
and echoes it as `bonus` in your next `match_found`; the client applies
the effect locally (suggested: `heal` = restore 30% HP, `rage` = start
with +50 rage, `shield` = +20% shield). Both clients in a human-vs-human
match see only their own `bonus` — if the opponent also chose one, the
client learns it only through the deterministic simulation inputs, so
bonuses must be applied symmetrically by design (see note under
`match_found`).
Reply: `heal_choice_recorded`. Errors: `invalid_choice`, `not_in_tourney`.

---

## Server → Client messages

### `server_hello`
Sent immediately on connect, before anything else.
```json
{"type": "server_hello", "server_version": "1.4.0",
 "turn_seconds": 30.0, "reconnect_grace_seconds": 60.0,
 "max_chat_chars": 200}
```

### `welcome`
Reply to `hello` / `reconnect`. Persist `token` for reconnects.
```json
{"type": "welcome", "player_id": "9f2c…", "token": "xK9…",
 "name": "پارسا", "avatar": 3, "ranked_points": 125,
 "online_count": 7, "resumed": false,
 "server_version": "1.4.0", "turn_seconds": 30.0}
```

### `presence`
Broadcast whenever the online count changes (join/leave/reconnect).
```json
{"type": "presence", "online_count": 7}
```

### `pong`
Reply to `ping`.
```json
{"type": "pong", "ts": 1766350000.0, "server_ts": 1766350000.12}
```

### `error`
Any rejected message. The connection stays open; the client should
surface `message` or map `code` to a Persian string. Full code list:
`invalid_json`, `invalid_message`, `unknown_type`, `need_hello`,
`already_hello`, `invalid_name`, `invalid_token`, `empty_message`,
`message_too_long`, `rate_limited`, `invalid_team`, `in_match`,
`already_queued`, `not_queued`, `invalid_code`, `room_not_found`,
`own_room`, `match_not_found`, `not_in_match`, `match_finished`,
`invalid_move`, `wrong_turn`, `not_your_turn`, `ai_match_local`,
`no_opponent`, `invalid_result`, `duplicate_result`,
`rematch_not_available`, `already_in_tourney`, `not_in_tourney`,
`tourney_already_started`, `invalid_choice`, `internal`.
```json
{"type": "error", "code": "not_your_turn", "message": "it is the opponent's turn"}
```

### `chat`
A global chat message (also delivered to its sender).
```json
{"type": "chat", "from_id": "9f2c…", "name": "پارسا", "avatar": 3,
 "text": "سلام!", "ts": 1766350000.5, "scope": "global"}
```

### `queue_joined` / `queue_left`
```json
{"type": "queue_joined", "position": 1}
{"type": "queue_left"}
```
`position` is your place in the queue at join time (1 = next to be
paired). `match_found` may follow immediately.

### `room_created` / `room_left`
```json
{"type": "room_created", "code": "K7PX2A"}
{"type": "room_left"}
```

### `match_found`
A match is starting. Both players receive it with the same `match_id`
and `seed`; `you_are` differs.
```json
{"type": "match_found", "match_id": "a1b2c3d4e5f6", "seed": 123456789,
 "you_are": "p1", "kind": "ranked", "ranked": true,
 "turn_seconds": 30.0, "first_turn": "p1",
 "your_team": [1, 4, 7],
 "opponent": {"name": "سارا", "avatar": 5, "team": [2, 5, 9], "is_ai": false},
 "tourney": null, "bonus": null, "replay": false}
```
- `kind`: `"ranked"` (queue), `"private"` (room), `"rematch"`,
  `"tourney"` (human vs human), `"tourney_ai"` (play locally vs AI).
- `tourney`: `null`, or
  `{"tourney_id": "…", "round": "quarter"|"semi"|"final",
    "match_index": 0, "your_slot": 0, "opponent_slot": 1}`.
- `bonus`: your heal-choice bonus for this match
  (`"heal"|"rage"|"shield"|null`). Note: in a human-vs-human tournament
  match each side receives only its own bonus. For the deterministic
  simulation to stay in sync, the client must treat bonuses as part of
  the shared match setup — the safe design is that a bonus affects only
  the choosing player's team and is applied identically by both clients
  from the same rule; if the client cannot guarantee that, it should
  apply bonuses only in `tourney_ai` matches and treat human-vs-human
  bonuses as cosmetic. (Server echoes faithfully; sync is a client rule.)
- `replay`: `true` when this match replaces a disputed/drawn tournament
  match with a fresh seed.
- For `tourney_ai`: play the battle locally against the AI team with
  this `seed`, do not send `move`s, then send one `match_result`.

### `match_restored`
Sent after a successful `reconnect` when a human-vs-human match is
still active. Rebuild the battle from `seed` + the moves exchanged so
far (the client must keep that log), then continue at `turn`.
```json
{"type": "match_restored", "match_id": "a1b2c3d4e5f6", "seed": 123456789,
 "you_are": "p1", "kind": "ranked", "ranked": true, "turn": 5,
 "current_turn": "p1", "turn_seconds": 30.0,
 "your_team": [1, 4, 7],
 "opponent": {"name": "سارا", "avatar": 5, "team": [2, 5, 9], "is_ai": false},
 "bonus": null}
```
The turn clock restarts fresh for the current turn.

### `opponent_move`
The opponent played a turn; apply it to your simulation.
```json
{"type": "opponent_move", "match_id": "a1b2c3d4e5f6", "turn": 3,
 "actor_index": 0, "power_id": "fireball",
 "target_side": "enemy", "target_index": 1, "from_id": "77ab…"}
```
`target_side` is from the mover's point of view: `"enemy"` means **your**
team, `"ally"` means the mover's own team.

### `move_accepted`
Your move was accepted and relayed.
```json
{"type": "move_accepted", "match_id": "a1b2c3d4e5f6", "turn": 3, "next_turn": 4}
```

### `turn_timeout`
The current player's 30 s expired. The turn has already advanced
server-side; both clients must apply a pass for the timed-out player.
```json
{"type": "turn_timeout", "match_id": "a1b2c3d4e5f6", "turn": 3,
 "timed_out": "p1", "next_turn": 4, "current_turn": "p2"}
```

### `opponent_emote`
```json
{"type": "opponent_emote", "match_id": "a1b2c3d4e5f6",
 "emote_id": "laugh", "from_id": "77ab…"}
```

### `opponent_disconnected` / `opponent_reconnected`
```json
{"type": "opponent_disconnected", "match_id": "a1b2c3d4e5f6", "grace_seconds": 60.0}
{"type": "opponent_reconnected", "match_id": "a1b2c3d4e5f6"}
```
During the grace window the turn clock is paused. If the opponent does
not return within `grace_seconds`, you win by forfeit and receive
`result_confirmed` with `"reason": "forfeit"` (ranked points applied as
a normal win/loss).

### `result_received`
Your `match_result` was recorded; waiting for the opponent's report.
```json
{"type": "result_received", "match_id": "a1b2c3d4e5f6"}
```

### `result_confirmed`
Final outcome, from your point of view. `delta` is the actual ranked
points change (0 for unranked; a loss at 0 points has `delta: 0`).
```json
{"type": "result_confirmed", "match_id": "a1b2c3d4e5f6",
 "winner": "me", "winner_id": "9f2c…", "ranked": true,
 "delta": 25, "ranked_points": 150, "reason": "agreed"}
```
`winner` is `"me" | "opponent" | "draw"`; `winner_id` is `null` for a
draw or when an AI opponent won. `reason` is `"agreed"` or `"forfeit"`.

### `result_disputed`
The two reports disagreed. No points change. (Tournament matches are
automatically replayed: a new `match_found` with `"replay": true`
follows.)
```json
{"type": "result_disputed", "match_id": "a1b2c3d4e5f6"}
```

### `rematch_requested` / `rematch_request` / `rematch_declined`
```json
{"type": "rematch_requested", "match_id": "a1b2c3d4e5f6"}
{"type": "rematch_request", "match_id": "a1b2c3d4e5f6",
 "from_id": "77ab…", "from_name": "سارا"}
{"type": "rematch_declined", "match_id": "a1b2c3d4e5f6"}
```

### `tourney_state`
Broadcast to every entrant after any tournament change. `your_slot` is
personalised per recipient (`null` if not an entrant).
```json
{"type": "tourney_state", "tourney_id": "t123…", "status": "running",
 "round": "quarter",
 "entrants": [
   {"slot": 0, "name": "پارسا", "avatar": 3, "is_ai": false,
    "alive": true, "connected": true},
   {"slot": 1, "name": "هوش مصنوعی اخگر", "avatar": "ai_1",
    "is_ai": true, "alive": true, "connected": false}
 ],
 "bracket": {
   "quarter": [{"match_index": 0, "a_slot": 0, "b_slot": 1,
                "winner_slot": null, "status": "playing", "match_id": "…"},
               "… 4 matches total"],
   "semi":    ["… 2 matches; a_slot/b_slot filled after quarter"],
   "final":   ["… 1 match; filled after semi"]
 },
 "your_slot": 0, "joined": 8, "needed": 8, "champion_slot": null}
```
- `status`: `"waiting"` (lobby) → `"running"` → `"finished"`.
- `round`: `null` while waiting, else `"quarter" | "semi" | "final"`.
- Quarter pairings are slots (0v1, 2v3, 4v5, 6v7); semi is
  (winner q0 v winner q1, winner q2 v winner q3); final is the semi
  winners. Bracket match `status`: `"pending" | "playing" | "done"`.
- Eliminated entrants have `"alive": false` and keep receiving state as
  spectators until the champion is declared.

### `tourney_left`
```json
{"type": "tourney_left", "tourney_id": "t123…"}
```

### `ai_match_result`
An AI-vs-AI tournament match was simulated by the server (seeded 50/50
coin) and the bracket has advanced. Broadcast to all entrants.
```json
{"type": "ai_match_result", "tourney_id": "t123…", "round": "quarter",
 "match_index": 1, "seed": 987654,
 "a": {"slot": 2, "name": "هوش مصنوعی سایه", "is_ai": true},
 "b": {"slot": 3, "name": "هوش مصنوعی طوفان", "is_ai": true},
 "winner_slot": 3, "winner_name": "هوش مصنوعی طوفان"}
```

### `heal_choice_prompt`
You advanced; choose a bonus for the next round within the window.
Reply with `heal_choice`. The bracket waits until every advancing human
has chosen or the window expires, whichever comes first.
```json
{"type": "heal_choice_prompt", "tourney_id": "t123…",
 "round_completed": "quarter",
 "choices": ["heal", "rage", "shield"], "timeout_seconds": 15.0}
```

### `heal_choice_recorded`
```json
{"type": "heal_choice_recorded", "choice": "heal"}
```

### `tourney_champion`
Tournament over. Broadcast to all entrants. If the champion is the
local player, the **client grants the prizes locally** (150 diamonds +
gold chest); the server only declares the result.
```json
{"type": "tourney_champion", "tourney_id": "t123…", "champion_slot": 0,
 "name": "پارسا", "avatar": 3, "is_ai": false,
 "prizes": {"diamonds": 150, "chest": "gold"}}
```

---

## Typical flows

**Ranked match:** `hello` → `welcome` → `queue_join` → `queue_joined` →
`match_found` → alternating `move`/`opponent_move` (30 s each) →
both send `match_result` → `result_confirmed` (points applied).

**Private room:** host `room_create` → `room_created {code}` → friend
`room_join {code}` → both `match_found` (`kind:"private"`).

**Disconnect mid-match:** opponent gets `opponent_disconnected`, clock
pauses → `reconnect {token}` within 60 s → `welcome{resumed:true}` +
`match_restored`, opponent gets `opponent_reconnected` → play continues.
No reconnect → opponent gets `result_confirmed{reason:"forfeit"}`.

**Tournament (2 humans + AI fill):** both `tourney_join` →
`tourney_state` → one sends `tourney_start_ai_fill` → 8 entrants,
quarter starts → human-vs-human pairs get `match_found kind:"tourney"`,
human-vs-AI get `kind:"tourney_ai"` (play locally, report result),
AI-vs-AI results arrive as `ai_match_result` → `heal_choice_prompt` →
`heal_choice` → semi → heal choice → final → `tourney_champion`.

## Server configuration (environment)

| Variable | Default | Meaning |
|---|---|---|
| `PORT` | `8765` | listen port (hosts inject this) |
| `HOST` | `0.0.0.0` | listen address |
| `DATA_PATH` | `./data.json` | ranked-points JSON file (atomic writes) |
| `TURN_SECONDS` | `30` | seconds per turn |
| `RECONNECT_GRACE_SECONDS` | `60` | reconnect / forfeit grace |
| `HEAL_SECONDS` | `15` | heal-choice window |
| `IDLE_SECONDS` | `300` | idle connection timeout |
| `CHAT_RATE_SECONDS` | `1.5` | minimum seconds between chat messages |

Defaults are the values this protocol promises the client; overrides exist
for testing/hosting and change the numbers echoed in `server_hello`,
`welcome`, `match_found`, etc. — the client should read those fields
instead of hard-coding.
