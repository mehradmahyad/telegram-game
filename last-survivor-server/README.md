# «آخرین بازمانده» — Online Server (v1.4)

A small, deployable WebSocket game server in Python (`websockets` library,
single file: `server.py`). It provides ranked matchmaking, private rooms
by code, global chat, emotes, rematch, reconnect/forfeit handling, and an
8-player tournament bracket with clearly labelled AI fill-ins.

The full client↔server wire contract is in [PROTOCOL.md](PROTOCOL.md).

> **Honest status:** there is **no public server yet**. Online play only
> works after you deploy this package to a host (steps below, ~10 minutes)
> and paste the resulting `wss://…` URL into the game's settings. Until
> then the game must keep its offline/AI modes as the default and label
> online play as unavailable.

## Run locally

```bash
cd server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python server.py
# → listening on ws://0.0.0.0:8765   (health: http://127.0.0.1:8765/)
```

Configuration is via environment variables (all optional):
`PORT` (default `8765`), `HOST` (default `0.0.0.0`),
`DATA_PATH` (default `./data.json` — ranked points, written atomically),
`TURN_SECONDS` (30), `RECONNECT_GRACE_SECONDS` (60), `HEAL_SECONDS` (15),
`IDLE_SECONDS` (300), `CHAT_RATE_SECONDS` (1.5).

## Run with Docker

```bash
cd server
docker build -t last-survivor-server .
docker run --rm -p 8765:8765 last-survivor-server
# health:  curl http://127.0.0.1:8765/
# client:  ws://127.0.0.1:8765
```

To keep ranked points across container replacements, mount a volume and
point `DATA_PATH` at it:

```bash
docker run --rm -p 8765:8765 \
  -v last-survivor-data:/data -e DATA_PATH=/data/data.json \
  last-survivor-server
```

## Deploy free (pick one host)

All three hosts below terminate TLS for you, so players connect with
`wss://…` even though the server itself speaks plain `ws://` on `$PORT`.
The server binds `0.0.0.0:$PORT` automatically — do not hard-code a port.

### Option A — Render (easiest, no CLI)

1. Push this `server/` folder to a GitHub repository (it can be a folder
   inside the game repo; note the path for step 3).
2. On [render.com](https://render.com): **New → Web Service** → connect
   the repository.
3. Settings:
   - **Root Directory:** `server` (the folder containing `Dockerfile`)
   - **Runtime:** Docker (auto-detected from the `Dockerfile`)
   - **Instance type:** Free
   - No environment variables are required (`PORT` is injected by Render).
4. Click **Create Web Service** and wait for the deploy to go green.
5. Your URL looks like `https://last-survivor-server.onrender.com`.
   Open it in a browser — you should see `{"status":"ok",…}`.
6. **Paste into the game settings:** `wss://last-survivor-server.onrender.com`
   (same host, `wss://` scheme, no port, no path).

Free-tier notes: the service **sleeps after ~15 minutes** without traffic
and takes ~30–60 s to wake on the next connection, so the first player of
the day may see a long "connecting…" — the client should show a patient
connecting state and retry. The filesystem is ephemeral: `data.json`
(ranked points) resets on redeploy/restart unless you add a paid
persistent disk and set `DATA_PATH` to a path on it.

### Option B — Fly.io (CLI, small free allowance)

```bash
cd server
fly launch --no-deploy        # choose a unique app name, e.g. last-survivor-server
# In fly.toml make sure the service listens on the injected PORT, e.g.:
#   [env] PORT = "8765"  is NOT needed; Fly sets PORT via internal_port.
# Set internal_port = 8765 under [[services]] / [http_service].
fly deploy
fly open                      # browser health check: {"status":"ok",…}
```

**Paste into the game settings:** `wss://last-survivor-server.fly.dev`
(your app name instead of `last-survivor-server`, no port, no path).

Notes: Fly machines can auto-stop when idle (cold start on first
connection) depending on your `fly.toml` (`auto_stop_machines`). For
persistent ranked points, create a volume
(`fly volumes create data --size 1`), mount it in `fly.toml`, and set
`DATA_PATH=/data/data.json` via `fly secrets set` or `[env]`.

### Option C — Railway

1. On [railway.app](https://railway.app): **New Project → Deploy from
   GitHub repo**, pick the repository.
2. In the service settings set **Root Directory** to `server` (Railway
   detects the `Dockerfile`).
3. Under **Settings → Networking**, click **Generate Domain**.
4. Open the generated `https://…up.railway.app` URL — health JSON should
   appear. Railway injects `PORT` automatically.
5. **Paste into the game settings:** `wss://<your-domain>.up.railway.app`
   (no port, no path).

Notes: Railway's free/trial credit is limited and services may sleep or
stop when credit runs out; attach a volume and set `DATA_PATH` if you
want ranked points to survive redeploys.

## Setting the URL in the game

In the game's settings screen there is a **server URL** field (added by
the v1.4 client work). Paste exactly one of:

| Where the server runs | Paste this |
|---|---|
| Render | `wss://last-survivor-server.onrender.com` |
| Fly.io | `wss://last-survivor-server.fly.dev` |
| Railway | `wss://<your-domain>.up.railway.app` |
| Your PC, same Wi-Fi (testing) | `ws://192.168.x.x:8765` (your PC's LAN IP) |
| Emulator on same PC | `ws://10.0.2.2:8765` |

Rules: use `wss://` for any public host (plain `ws://` will be blocked
or insecure), no trailing path needed, no port for hosted services.
After saving, the online lobby should show the online-player count —
that is the sign the connection works. If it cannot connect, check the
health URL (`https://…/`) in a browser first; on free tiers give it up
to a minute to wake up.

## What the server does / does not do

- **Does:** matchmaking (ranked queue + private 6-char room codes),
  turn-order validation with a 30 s clock, global chat with Persian +
  English profanity masking and rate limiting, emotes, rematch,
  60 s reconnect grace then forfeit, 8-player tournaments
  (quarter/semi/final, heal/rage/shield bonus choice between rounds,
  AI fill-ins clearly labelled `is_ai`), ranked points persisted to
  `DATA_PATH`.
- **Does not:** simulate battle damage (both clients simulate
  deterministically from the shared seed + exchanged moves — see
  PROTOCOL.md), accounts/passwords (ranked points are keyed by player
  name only), or anti-cheat beyond cross-checking both players' reported
  results (disagreement = disputed, no points).

## Tests

```bash
cd server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python test_server.py
```

The test suite starts the server as a subprocess on a test port and
plays through: health check, hello/chat, rate limiting, profanity
masking (English + Persian), malformed messages, ranked queue match,
turn validation, emotes, agreed/disputed results and ranked points,
rematch, private rooms, reconnect, a full 2-human + AI-fill tournament
to a declared champion, plus turn timeout and forfeit on a second
instance with shortened timers.
