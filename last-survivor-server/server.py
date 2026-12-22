#!/usr/bin/env python3
"""
«آخرین بازمانده» (Last Survivor) — online WebSocket game server, v1.4.

Single-file asyncio server built on the `websockets` library.

Design summary (full wire contract: PROTOCOL.md):
  * Deterministic battles: the server pairs players, hands both clients the
    same `seed`, and relays/validates moves in turn order. It does NOT
    simulate damage — both clients simulate identically from seed + moves.
  * Ranked queue, private rooms by 6-char code, global chat with a
    Persian+English profanity mask and rate limiting, emotes, rematch,
    reconnect with a 60s grace window, forfeit on grace expiry.
  * 8-entrant tournament bracket (quarter -> semi -> final). Empty slots
    can be filled with clearly labelled AI entrants; AI-vs-AI matches are
    simulated by the server, human-vs-AI matches are played locally by the
    client against its AI with a server seed and reported back.
  * Ranked points persist in a JSON file (DATA_PATH, default ./data.json),
    keyed by player name. There are no accounts or passwords.

Configuration (environment variables):
  PORT                      listen port                 (default 8765)
  HOST                      listen address              (default 0.0.0.0)
  DATA_PATH                 ranked-points JSON file     (default ./data.json)
  TURN_SECONDS              seconds per turn            (default 30)
  RECONNECT_GRACE_SECONDS   reconnect/forfeit grace     (default 60)
  HEAL_SECONDS              heal-choice window          (default 15)
  IDLE_SECONDS              drop idle connections after (default 300)
  CHAT_RATE_SECONDS         min seconds between chats   (default 1.5)

A plain HTTP GET on / (or /health) returns a JSON health response;
WebSocket upgrades on the same path are passed through normally.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import secrets
import string
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

try:  # websockets >= 14 (asyncio implementation)
    from websockets.asyncio.server import serve
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    _NEW_API = True
except ImportError:  # pragma: no cover - older websockets fallback
    from websockets.server import serve  # type: ignore

    _NEW_API = False

SERVER_VERSION = "1.4.0"
MAX_CHAT_CHARS = 200
MAX_MESSAGE_BYTES = 16 * 1024
TOURNEY_SIZE = 8
AI_NAMES = [
    "هوش مصنوعی اخگر",
    "هوش مصنوعی سایه",
    "هوش مصنوعی طوفان",
    "هوش مصنوعی مهتاب",
    "هوش مصنوعی آتش",
    "هوش مصنوعی باد",
    "هوش مصنوعی دریا",
    "هوش مصنوعی کوه",
]
HEAL_CHOICES = ("heal", "rage", "shield")


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


TURN_SECONDS = env_float("TURN_SECONDS", 30)
RECONNECT_GRACE = env_float("RECONNECT_GRACE_SECONDS", 60)
HEAL_SECONDS = env_float("HEAL_SECONDS", 15)
IDLE_SECONDS = env_float("IDLE_SECONDS", 300)
CHAT_RATE_SECONDS = env_float("CHAT_RATE_SECONDS", 1.5)
DATA_PATH = os.environ.get("DATA_PATH") or "./data.json"


def log(*args: Any) -> None:
    print(time.strftime("[%H:%M:%S]"), *args, flush=True)


# --------------------------------------------------------------------------
# Profanity filter (Persian + English). Whole-word matches are masked with
# "***". Whole-word matching avoids masking innocent words that merely
# contain a listed substring (e.g. Persian «کسی»).
# --------------------------------------------------------------------------
_PROFANITY = [
    # English
    "fuck", "fucking", "fucker", "shit", "bitch", "asshole", "bastard",
    "dick", "pussy", "cunt", "whore", "slut", "nigger", "faggot",
    "motherfucker", "bullshit", "damn",
    # Persian (script)
    "کس", "کیر", "کونی", "جنده", "حرومزاده", "مادرجنده", "کسکش",
    "خارکسه", "کص", "گاییدم", "گایید", "عن", "گه", "پفیوز", "دیوث",
    "قرمساق", "لاشی", "حرومی",
    # Persian (transliterated / Finglish)
    "kos", "kir", "koni", "jende", "haroomzade", "madarjende", "koskesh",
    "kharokose", "gaidam",
]
_PROFANITY_RE = re.compile(
    r"(?<!\w)(?:" + "|".join(re.escape(w) for w in _PROFANITY) + r")(?!\w)",
    re.IGNORECASE,
)


def mask_profanity(text: str) -> str:
    return _PROFANITY_RE.sub("***", text)


# --------------------------------------------------------------------------
# Persistence: ranked points keyed by (case-folded) player name.
# --------------------------------------------------------------------------
class Store:
    def __init__(self, path: str) -> None:
        self.path = path
        self.players: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("players"), dict):
                self.players = data["players"]
                log(f"loaded {len(self.players)} player record(s) from {self.path}")
        except FileNotFoundError:
            pass
        except Exception as exc:  # corrupt file must not kill the server
            log(f"WARNING: could not load {self.path}: {exc!r} (starting empty)")

    def save(self) -> None:
        """Atomic write: temp file in the same directory + os.replace."""
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        tmp = os.path.join(directory, f".data-{uuid.uuid4().hex}.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"players": self.players}, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)

    @staticmethod
    def _key(name: str) -> str:
        return name.strip().casefold()

    def record(self, name: str, avatar: Any) -> dict[str, Any]:
        rec = self.players.get(self._key(name))
        if rec is None:
            rec = {
                "name": name,
                "avatar": avatar,
                "ranked_points": 0,
                "wins": 0,
                "losses": 0,
                "draws": 0,
                "updated_at": time.time(),
            }
            self.players[self._key(name)] = rec
            self.save()
        else:
            rec["name"] = name
            rec["avatar"] = avatar
        return rec

    def apply_result(self, name: str, avatar: Any, outcome: str,
                     nominal_delta: int) -> tuple[int, int]:
        """Apply a ranked result. Returns (actual_delta, new_points)."""
        rec = self.record(name, avatar)
        old = int(rec.get("ranked_points", 0))
        new = max(0, old + nominal_delta)  # floor at 0
        rec["ranked_points"] = new
        if outcome == "win":
            rec["wins"] = int(rec.get("wins", 0)) + 1
        elif outcome == "loss":
            rec["losses"] = int(rec.get("losses", 0)) + 1
        elif outcome == "draw":
            rec["draws"] = int(rec.get("draws", 0)) + 1
        rec["updated_at"] = time.time()
        self.save()
        return new - old, new


# --------------------------------------------------------------------------
# State objects
# --------------------------------------------------------------------------
@dataclass
class Player:
    id: str
    token: str
    name: str
    avatar: Any
    version: Any = None
    ws: Any = None
    connected: bool = False
    ranked_points: int = 0
    team: list = field(default_factory=list)
    room_code: Optional[str] = None
    match_id: Optional[str] = None
    tourney_id: Optional[str] = None
    tourney_slot: Optional[int] = None
    rematch_wanted: bool = False
    last_chat_at: float = 0.0
    last_seen: float = field(default_factory=time.time)
    disconnected_at: Optional[float] = None
    grace_task: Optional[asyncio.Task] = None


@dataclass
class Match:
    id: str
    seed: int
    p1: str                      # player_id (always human)
    p2: Optional[str]            # player_id, or None for human-vs-AI
    teams: dict[str, list]       # player_id -> [3 char ids]
    kind: str                    # ranked | private | rematch | tourney | tourney_ai
    ranked: bool = False
    ai_opponent: Optional[dict] = None   # entrant dict when p2 is None
    turn: int = 1
    current: str = ""            # player_id whose turn it is
    finished: bool = False
    results: dict[str, Any] = field(default_factory=dict)  # pid -> winner pid | "draw"
    timer_task: Optional[asyncio.Task] = None
    tourney_id: Optional[str] = None
    tourney_round: Optional[str] = None
    tourney_match_index: Optional[int] = None
    slots: tuple = (None, None)  # (a_slot, b_slot) for tourney matches
    bonuses: dict[str, Optional[str]] = field(default_factory=dict)
    replay: bool = False


@dataclass
class Tourney:
    id: str
    entrants: list = field(default_factory=list)  # list of entrant dicts
    status: str = "waiting"      # waiting | running | finished
    round: Optional[str] = None  # quarter | semi | final
    bracket: dict = field(default_factory=dict)
    heal_choices: dict[int, str] = field(default_factory=dict)
    futures: dict[tuple, asyncio.Future] = field(default_factory=dict)
    champion_slot: Optional[int] = None
    task: Optional[asyncio.Task] = None


def valid_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, str) and 1 <= len(value) <= 32


def valid_team(value: Any) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 3
        and all(valid_id(v) for v in value)
    )


def new_seed() -> int:
    return secrets.randbelow(2**31 - 1) + 1


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------
class GameServer:
    def __init__(self) -> None:
        self.store = Store(DATA_PATH)
        self.players: dict[str, Player] = {}       # player_id -> Player
        self.tokens: dict[str, str] = {}           # token -> player_id
        self.queue: list[tuple[str, list]] = []    # (player_id, team) FIFO
        self.rooms: dict[str, dict] = {}           # code -> {host_id, team}
        self.matches: dict[str, Match] = {}
        self.tourneys: dict[str, Tourney] = {}
        self.waiting_tourney_id: Optional[str] = None

    # -- low-level send helpers -------------------------------------------
    @staticmethod
    async def _send_ws(ws: Any, payload: dict) -> None:
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass  # dead socket; disconnect handler will clean up

    async def send(self, player: Optional[Player], payload: dict) -> None:
        if player is not None and player.connected and player.ws is not None:
            await self._send_ws(player.ws, payload)

    async def error(self, ws: Any, code: str, message: str) -> None:
        await self._send_ws(ws, {"type": "error", "code": code, "message": message})

    def online_count(self) -> int:
        return sum(1 for p in self.players.values() if p.connected)

    async def broadcast_presence(self) -> None:
        payload = {"type": "presence", "online_count": self.online_count()}
        for p in list(self.players.values()):
            await self.send(p, payload)

    async def broadcast_all(self, payload: dict) -> None:
        for p in list(self.players.values()):
            await self.send(p, payload)

    # -- connection lifecycle ----------------------------------------------
    async def handler(self, ws: Any, *args: Any) -> None:
        player: Optional[Player] = None
        await self._send_ws(ws, {
            "type": "server_hello",
            "server_version": SERVER_VERSION,
            "turn_seconds": TURN_SECONDS,
            "reconnect_grace_seconds": RECONNECT_GRACE,
            "max_chat_chars": MAX_CHAT_CHARS,
        })
        try:
            async for raw in ws:
                if player is not None:
                    player.last_seen = time.time()
                try:
                    msg = json.loads(raw)
                except Exception:
                    await self.error(ws, "invalid_json", "message is not valid JSON")
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
                    await self.error(ws, "invalid_message",
                                     'expected a JSON object with a string "type"')
                    continue
                mtype = msg["type"]

                if mtype == "ping":
                    await self._send_ws(ws, {
                        "type": "pong",
                        "ts": msg.get("ts"),
                        "server_ts": time.time(),
                    })
                    continue

                if mtype in ("hello", "reconnect"):
                    if player is not None:
                        await self.error(ws, "already_hello",
                                         "this connection already has a session")
                        continue
                    if mtype == "hello":
                        player = await self.on_hello(ws, msg)
                    else:
                        player = await self.on_reconnect(ws, msg)
                    continue

                if player is None:
                    await self.error(ws, "need_hello",
                                     'send {"type":"hello",...} or {"type":"reconnect",...} first')
                    continue

                try:
                    await self.dispatch(player, msg)
                except Exception as exc:  # one bad message must not kill the socket
                    log(f"handler error for {player.name} ({mtype}): {exc!r}")
                    await self.error(ws, "internal", "server error handling message")
        except Exception:
            pass  # connection dropped / protocol error
        finally:
            if player is not None and player.ws is ws:
                await self.on_disconnect(player)

    async def dispatch(self, player: Player, msg: dict) -> None:
        mtype = msg["type"]
        handler = {
            "chat_global": self.on_chat,
            "queue_join": self.on_queue_join,
            "queue_leave": self.on_queue_leave,
            "room_create": self.on_room_create,
            "room_join": self.on_room_join,
            "room_leave": self.on_room_leave,
            "move": self.on_move,
            "emote": self.on_emote,
            "rematch_request": self.on_rematch_request,
            "rematch_accept": self.on_rematch_accept,
            "rematch_decline": self.on_rematch_decline,
            "match_result": self.on_match_result,
            "tourney_join": self.on_tourney_join,
            "tourney_leave": self.on_tourney_leave,
            "tourney_start_ai_fill": self.on_tourney_start_ai_fill,
            "heal_choice": self.on_heal_choice,
        }.get(mtype)
        if handler is None:
            await self.error(player.ws, "unknown_type", f"unknown message type: {mtype}")
            return
        await handler(player, msg)

    # -- hello / reconnect ---------------------------------------------------
    async def on_hello(self, ws: Any, msg: dict) -> Optional[Player]:
        name = msg.get("name")
        if not isinstance(name, str) or not (1 <= len(name.strip()) <= 24):
            await self.error(ws, "invalid_name", "name must be 1-24 characters")
            return None
        name = mask_profanity(name.strip())
        avatar = msg.get("avatar", 0)
        if not valid_id(avatar):
            avatar = 0
        rec = self.store.record(name, avatar)
        player = Player(
            id=uuid.uuid4().hex[:12],
            token=secrets.token_urlsafe(24),
            name=name,
            avatar=avatar,
            version=msg.get("version"),
            ws=ws,
            connected=True,
            ranked_points=int(rec.get("ranked_points", 0)),
        )
        self.players[player.id] = player
        self.tokens[player.token] = player.id
        log(f"hello: {name} ({player.id}) points={player.ranked_points}")
        await self.send(player, self._welcome(player, resumed=False))
        await self.broadcast_presence()
        return player

    def _welcome(self, player: Player, resumed: bool) -> dict:
        return {
            "type": "welcome",
            "player_id": player.id,
            "token": player.token,
            "name": player.name,
            "avatar": player.avatar,
            "ranked_points": player.ranked_points,
            "online_count": self.online_count(),
            "resumed": resumed,
            "server_version": SERVER_VERSION,
            "turn_seconds": TURN_SECONDS,
        }

    async def on_reconnect(self, ws: Any, msg: dict) -> Optional[Player]:
        token = msg.get("token")
        pid = self.tokens.get(token) if isinstance(token, str) else None
        player = self.players.get(pid) if pid else None
        if player is None:
            await self.error(ws, "invalid_token",
                             "token unknown or grace window expired; send hello")
            return None
        if player.grace_task is not None:
            player.grace_task.cancel()
            player.grace_task = None
        old_ws = player.ws
        player.ws = ws
        player.connected = True
        player.disconnected_at = None
        player.last_seen = time.time()
        if old_ws is not None and old_ws is not ws:
            try:
                await old_ws.close()
            except Exception:
                pass
        log(f"reconnect: {player.name} ({player.id})")
        await self.send(player, self._welcome(player, resumed=True))
        await self.broadcast_presence()

        match = self.matches.get(player.match_id or "")
        if match is not None and not match.finished and match.p2 is not None:
            opponent = self.players.get(self._opponent_id(match, player.id) or "")
            await self.send(player, {
                "type": "match_restored",
                "match_id": match.id,
                "seed": match.seed,
                "you_are": "p1" if match.p1 == player.id else "p2",
                "kind": match.kind,
                "ranked": match.ranked,
                "turn": match.turn,
                "current_turn": "p1" if match.current == match.p1 else "p2",
                "turn_seconds": TURN_SECONDS,
                "your_team": match.teams.get(player.id, []),
                "opponent": self._opponent_info(match, player.id),
                "bonus": match.bonuses.get(player.id),
            })
            await self.send(opponent, {
                "type": "opponent_reconnected",
                "match_id": match.id,
            })
            self._start_turn_timer(match)  # fresh clock for the current turn
        tourney = self.tourneys.get(player.tourney_id or "")
        if tourney is not None:
            await self.send(player, self._tourney_state(tourney, player))
        return player

    async def on_disconnect(self, player: Player) -> None:
        player.connected = False
        player.ws = None
        player.disconnected_at = time.time()
        log(f"disconnect: {player.name} ({player.id})")
        # Leave queue / cancel own room immediately.
        self.queue = [(pid, t) for pid, t in self.queue if pid != player.id]
        if player.room_code and self.rooms.get(player.room_code, {}).get("host_id") == player.id:
            del self.rooms[player.room_code]
        player.room_code = None
        await self.broadcast_presence()

        match = self.matches.get(player.match_id or "")
        if match is not None and not match.finished and match.p2 is not None:
            self._stop_turn_timer(match)  # pause the clock during grace
            opponent = self.players.get(self._opponent_id(match, player.id) or "")
            await self.send(opponent, {
                "type": "opponent_disconnected",
                "match_id": match.id,
                "grace_seconds": RECONNECT_GRACE,
            })
        if player.grace_task is not None:
            player.grace_task.cancel()
        player.grace_task = asyncio.create_task(self._grace_expire(player.id))

    async def _grace_expire(self, player_id: str) -> None:
        try:
            await asyncio.sleep(RECONNECT_GRACE)
        except asyncio.CancelledError:
            return
        player = self.players.get(player_id)
        if player is None or player.connected:
            return
        log(f"grace expired: {player.name} ({player.id})")
        match = self.matches.get(player.match_id or "")
        if match is not None and not match.finished:
            if match.p2 is not None:
                winner = self._opponent_id(match, player.id)
                await self.finish_match(match, winner, reason="forfeit")
            else:
                # Human-vs-AI tourney match abandoned: AI advances.
                await self.finish_match(match, None, reason="forfeit",
                                        ai_wins=True)
        tourney = self.tourneys.get(player.tourney_id or "")
        if tourney is not None and tourney.status == "waiting":
            await self._remove_tourney_entrant(tourney, player)
        self.tokens.pop(player.token, None)
        self.players.pop(player.id, None)
        await self.broadcast_presence()

    # -- chat ------------------------------------------------------------------
    async def on_chat(self, player: Player, msg: dict) -> None:
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            await self.error(player.ws, "empty_message", "text must be a non-empty string")
            return
        if len(text) > MAX_CHAT_CHARS:
            await self.error(player.ws, "message_too_long",
                             f"max {MAX_CHAT_CHARS} characters")
            return
        now = time.monotonic()
        if now - player.last_chat_at < CHAT_RATE_SECONDS:
            await self.error(player.ws, "rate_limited",
                             f"wait {CHAT_RATE_SECONDS}s between chat messages")
            return
        player.last_chat_at = now
        await self.broadcast_all({
            "type": "chat",
            "from_id": player.id,
            "name": player.name,
            "avatar": player.avatar,
            "text": mask_profanity(text.strip()),
            "ts": time.time(),
            "scope": "global",
        })

    # -- matchmaking: ranked queue --------------------------------------------
    def _in_active_match(self, player: Player) -> bool:
        match = self.matches.get(player.match_id or "")
        return match is not None and not match.finished

    async def _check_can_play(self, player: Player, team: Any) -> bool:
        if not valid_team(team):
            await self.error(player.ws, "invalid_team",
                             "team must be a list of exactly 3 character ids")
            return False
        if self._in_active_match(player):
            await self.error(player.ws, "in_match", "already in an active match")
            return False
        return True

    async def on_queue_join(self, player: Player, msg: dict) -> None:
        team = msg.get("team")
        if not await self._check_can_play(player, team):
            return
        if any(pid == player.id for pid, _ in self.queue):
            await self.error(player.ws, "already_queued", "already in the queue")
            return
        self._cancel_room(player)
        player.team = list(team)
        player.match_id = None
        player.rematch_wanted = False
        self.queue.append((player.id, list(team)))
        await self.send(player, {"type": "queue_joined", "position": len(self.queue)})
        await self._try_pair_queue()

    async def _try_pair_queue(self) -> None:
        # Drop stale entries, then pair FIFO.
        self.queue = [(pid, t) for pid, t in self.queue
                      if pid in self.players and self.players[pid].connected]
        while len(self.queue) >= 2:
            (pid1, team1), (pid2, team2) = self.queue.pop(0), self.queue.pop(0)
            await self.create_match(pid1, pid2, team1, team2,
                                    kind="ranked", ranked=True)

    async def on_queue_leave(self, player: Player, msg: dict) -> None:
        if not any(pid == player.id for pid, _ in self.queue):
            await self.error(player.ws, "not_queued", "not in the queue")
            return
        self.queue = [(pid, t) for pid, t in self.queue if pid != player.id]
        await self.send(player, {"type": "queue_left"})

    # -- private rooms -----------------------------------------------------------
    def _cancel_room(self, player: Player) -> None:
        if player.room_code and self.rooms.get(player.room_code, {}).get("host_id") == player.id:
            del self.rooms[player.room_code]
        player.room_code = None

    async def on_room_create(self, player: Player, msg: dict) -> None:
        team = msg.get("team")
        if not await self._check_can_play(player, team):
            return
        self.queue = [(pid, t) for pid, t in self.queue if pid != player.id]
        self._cancel_room(player)
        alphabet = string.ascii_uppercase + "23456789"  # no 0/1 ambiguity
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        while code in self.rooms:
            code = "".join(secrets.choice(alphabet) for _ in range(6))
        self.rooms[code] = {"host_id": player.id, "team": list(team)}
        player.room_code = code
        player.team = list(team)
        player.match_id = None
        await self.send(player, {"type": "room_created", "code": code})

    async def on_room_join(self, player: Player, msg: dict) -> None:
        team = msg.get("team")
        if not await self._check_can_play(player, team):
            return
        code = msg.get("code")
        if not isinstance(code, str) or len(code.strip()) != 6:
            await self.error(player.ws, "invalid_code", "code must be 6 characters")
            return
        code = code.strip().upper()
        room = self.rooms.get(code)
        if room is None:
            await self.error(player.ws, "room_not_found", "no room with that code")
            return
        if room["host_id"] == player.id:
            await self.error(player.ws, "own_room", "you cannot join your own room")
            return
        host = self.players.get(room["host_id"])
        if host is None or not host.connected:
            self.rooms.pop(code, None)
            await self.error(player.ws, "room_not_found", "room host is gone")
            return
        del self.rooms[code]
        host.room_code = None
        player.team = list(team)
        await self.create_match(host.id, player.id, room["team"], list(team),
                                kind="private", ranked=False)

    async def on_room_leave(self, player: Player, msg: dict) -> None:
        if not player.room_code:
            await self.error(player.ws, "room_not_found", "you have no open room")
            return
        self._cancel_room(player)
        await self.send(player, {"type": "room_left"})

    # -- match creation ------------------------------------------------------------
    def _opponent_id(self, match: Match, player_id: str) -> Optional[str]:
        if match.p1 == player_id:
            return match.p2
        if match.p2 == player_id:
            return match.p1
        return None

    def _opponent_info(self, match: Match, player_id: str) -> dict:
        if match.p2 is None:  # human-vs-AI
            ai = match.ai_opponent or {}
            return {"name": ai.get("name"), "avatar": ai.get("avatar"),
                    "team": ai.get("team", []), "is_ai": True}
        opp = self.players.get(self._opponent_id(match, player_id) or "")
        if opp is None:
            return {"name": "?", "avatar": 0, "team": [], "is_ai": False}
        return {"name": opp.name, "avatar": opp.avatar,
                "team": match.teams.get(opp.id, []), "is_ai": False}

    def _match_found_payload(self, match: Match, player_id: str) -> dict:
        tourney = None
        if match.tourney_id:
            your_slot = match.slots[0] if match.p1 == player_id else match.slots[1]
            opp_slot = match.slots[1] if match.p1 == player_id else match.slots[0]
            tourney = {
                "tourney_id": match.tourney_id,
                "round": match.tourney_round,
                "match_index": match.tourney_match_index,
                "your_slot": your_slot,
                "opponent_slot": opp_slot,
            }
        return {
            "type": "match_found",
            "match_id": match.id,
            "seed": match.seed,
            "you_are": "p1" if match.p1 == player_id else "p2",
            "kind": match.kind,
            "ranked": match.ranked,
            "turn_seconds": TURN_SECONDS,
            "first_turn": "p1",
            "your_team": match.teams.get(player_id, []),
            "opponent": self._opponent_info(match, player_id),
            "tourney": tourney,
            "bonus": match.bonuses.get(player_id),
            "replay": match.replay,
        }

    async def create_match(self, p1_id: str, p2_id: Optional[str],
                           team1: list, team2: list, kind: str,
                           ranked: bool = False,
                           ai_opponent: Optional[dict] = None,
                           tourney: Optional[Tourney] = None,
                           tourney_round: Optional[str] = None,
                           tourney_match_index: Optional[int] = None,
                           slots: tuple = (None, None),
                           bonuses: Optional[dict] = None,
                           replay: bool = False) -> Match:
        match = Match(
            id=uuid.uuid4().hex[:12],
            seed=new_seed(),
            p1=p1_id,
            p2=p2_id,
            teams={p1_id: list(team1), **({p2_id: list(team2)} if p2_id else {})},
            kind=kind,
            ranked=ranked,
            ai_opponent=ai_opponent,
            current=p1_id,
            tourney_id=tourney.id if tourney else None,
            tourney_round=tourney_round,
            tourney_match_index=tourney_match_index,
            slots=slots,
            bonuses=bonuses or {},
            replay=replay,
        )
        self.matches[match.id] = match
        for pid in (p1_id, p2_id):
            if pid:
                p = self.players.get(pid)
                if p:
                    p.match_id = match.id
                    p.rematch_wanted = False
                    await self.send(p, self._match_found_payload(match, pid))
        if p2_id is not None:
            self._start_turn_timer(match)
        log(f"match {match.id} kind={kind} seed={match.seed} "
            f"{self.players[p1_id].name if p1_id in self.players else p1_id} vs "
            f"{self.players[p2_id].name if p2_id in self.players else 'AI'}")
        return match

    # -- turn timer ------------------------------------------------------------------
    def _stop_turn_timer(self, match: Match) -> None:
        if match.timer_task is not None:
            match.timer_task.cancel()
            match.timer_task = None

    def _start_turn_timer(self, match: Match) -> None:
        self._stop_turn_timer(match)
        if match.finished or match.p2 is None:
            return
        match.timer_task = asyncio.create_task(self._turn_timeout(match.id, match.turn))

    async def _turn_timeout(self, match_id: str, turn: int) -> None:
        try:
            await asyncio.sleep(TURN_SECONDS)
        except asyncio.CancelledError:
            return
        match = self.matches.get(match_id)
        if match is None or match.finished or match.turn != turn:
            return
        timed_out = match.current
        match.turn += 1
        match.current = self._opponent_id(match, timed_out) or timed_out
        payload = {
            "type": "turn_timeout",
            "match_id": match.id,
            "turn": turn,
            "timed_out": "p1" if timed_out == match.p1 else "p2",
            "next_turn": match.turn,
            "current_turn": "p1" if match.current == match.p1 else "p2",
        }
        for pid in (match.p1, match.p2):
            if pid:
                await self.send(self.players.get(pid), payload)
        self._start_turn_timer(match)

    # -- moves / emotes -----------------------------------------------------------------
    async def on_move(self, player: Player, msg: dict) -> None:
        match = self.matches.get(msg.get("match_id") or player.match_id or "")
        if match is None:
            await self.error(player.ws, "match_not_found", "no such match")
            return
        if player.id not in (match.p1, match.p2):
            await self.error(player.ws, "not_in_match", "you are not in this match")
            return
        if match.finished:
            await self.error(player.ws, "match_finished", "match already finished")
            return
        if match.p2 is None:
            await self.error(player.ws, "ai_match_local",
                             "human-vs-AI matches are played locally; report match_result")
            return
        actor = msg.get("actor_index")
        target = msg.get("target_index")
        side = msg.get("target_side")
        power = msg.get("power_id")
        if (not isinstance(actor, int) or isinstance(actor, bool) or not 0 <= actor <= 2
                or not isinstance(target, int) or isinstance(target, bool)
                or not 0 <= target <= 2
                or side not in ("enemy", "ally")
                or not valid_id(power)):
            await self.error(player.ws, "invalid_move",
                             "actor_index/target_index must be 0-2, "
                             'target_side "enemy"|"ally", power_id required')
            return
        if msg.get("turn") != match.turn:
            await self.error(player.ws, "wrong_turn",
                             f"expected turn {match.turn}")
            return
        if match.current != player.id:
            await self.error(player.ws, "not_your_turn", "it is the opponent's turn")
            return
        played_turn = match.turn
        match.turn += 1
        match.current = self._opponent_id(match, player.id) or player.id
        opponent = self.players.get(self._opponent_id(match, player.id) or "")
        await self.send(opponent, {
            "type": "opponent_move",
            "match_id": match.id,
            "turn": played_turn,
            "actor_index": actor,
            "power_id": power,
            "target_side": side,
            "target_index": target,
            "from_id": player.id,
        })
        await self.send(player, {
            "type": "move_accepted",
            "match_id": match.id,
            "turn": played_turn,
            "next_turn": match.turn,
        })
        self._start_turn_timer(match)

    async def on_emote(self, player: Player, msg: dict) -> None:
        emote_id = msg.get("emote_id")
        if not valid_id(emote_id):
            await self.error(player.ws, "invalid_message", "emote_id required")
            return
        match = self.matches.get(player.match_id or "")
        if match is None or match.finished or match.p2 is None:
            await self.error(player.ws, "no_opponent",
                             "emotes are only relayed during a human-vs-human match")
            return
        opponent = self.players.get(self._opponent_id(match, player.id) or "")
        await self.send(opponent, {
            "type": "opponent_emote",
            "match_id": match.id,
            "emote_id": emote_id,
            "from_id": player.id,
        })

    # -- rematch ---------------------------------------------------------------------------
    def _rematch_pair(self, player: Player, msg: dict) -> Optional[tuple[Match, Player]]:
        match = self.matches.get(msg.get("match_id") or player.match_id or "")
        if match is None or player.id not in (match.p1, match.p2) or match.p2 is None:
            return None
        opponent = self.players.get(self._opponent_id(match, player.id) or "")
        if opponent is None:
            return None
        return match, opponent

    async def on_rematch_request(self, player: Player, msg: dict) -> None:
        pair = self._rematch_pair(player, msg)
        if pair is None or not pair[0].finished or pair[0].tourney_id:
            await self.error(player.ws, "rematch_not_available",
                             "rematch is available after a finished non-tournament match")
            return
        match, opponent = pair
        player.rematch_wanted = True
        await self.send(player, {"type": "rematch_requested", "match_id": match.id})
        if opponent.rematch_wanted:
            await self._start_rematch(match)
        else:
            await self.send(opponent, {
                "type": "rematch_request",
                "match_id": match.id,
                "from_id": player.id,
                "from_name": player.name,
            })

    async def on_rematch_accept(self, player: Player, msg: dict) -> None:
        pair = self._rematch_pair(player, msg)
        if pair is None or not pair[0].finished or not pair[1].rematch_wanted:
            await self.error(player.ws, "rematch_not_available",
                             "no pending rematch request from the opponent")
            return
        player.rematch_wanted = True
        await self._start_rematch(pair[0])

    async def on_rematch_decline(self, player: Player, msg: dict) -> None:
        pair = self._rematch_pair(player, msg)
        if pair is None:
            await self.error(player.ws, "rematch_not_available", "no rematch to decline")
            return
        match, opponent = pair
        player.rematch_wanted = False
        opponent.rematch_wanted = False
        await self.send(opponent, {"type": "rematch_declined", "match_id": match.id})

    async def _start_rematch(self, old: Match) -> None:
        # Friendly (unranked), sides swapped for fairness, fresh seed.
        await self.create_match(
            old.p2, old.p1, old.teams[old.p2], old.teams[old.p1],
            kind="rematch", ranked=False,
        )

    # -- match results ------------------------------------------------------------------------
    async def on_match_result(self, player: Player, msg: dict) -> None:
        match = self.matches.get(msg.get("match_id") or player.match_id or "")
        if match is None:
            await self.error(player.ws, "match_not_found", "no such match")
            return
        if player.id not in (match.p1, match.p2):
            await self.error(player.ws, "not_in_match", "you are not in this match")
            return
        if match.finished:
            await self.error(player.ws, "match_finished", "match already finished")
            return
        winner = msg.get("winner")
        if winner not in ("me", "opponent", "draw"):
            await self.error(player.ws, "invalid_result",
                             'winner must be "me", "opponent" or "draw"')
            return

        if match.p2 is None:
            # Human-vs-AI (tournament): the client's report is accepted as-is.
            if winner == "draw":
                await self._replay_tourney_ai_match(match)
            elif winner == "me":
                await self.finish_match(match, player.id, reason="agreed")
            else:
                await self.finish_match(match, None, reason="agreed", ai_wins=True)
            return

        if player.id in match.results:
            await self.error(player.ws, "duplicate_result",
                             "you already reported a result for this match")
            return
        claim: Any = "draw" if winner == "draw" else (
            player.id if winner == "me" else self._opponent_id(match, player.id))
        match.results[player.id] = claim
        await self.send(player, {"type": "result_received", "match_id": match.id})

        if len(match.results) < 2:
            return
        claims = list(match.results.values())
        if claims[0] != claims[1]:
            # Disagreement: no points. Tournament matches are replayed.
            match.finished = True
            self._stop_turn_timer(match)
            for pid in (match.p1, match.p2):
                await self.send(self.players.get(pid), {
                    "type": "result_disputed", "match_id": match.id,
                })
            if match.tourney_id:
                await self._replay_tourney_human_match(match)
            return
        agreed = claims[0]
        if agreed == "draw" and match.tourney_id:
            # A bracket needs a winner: confirm the draw, then replay.
            await self.finish_match(match, "draw", reason="agreed",
                                    resolve_tourney=False)
            await self._replay_tourney_human_match(match)
            return
        await self.finish_match(match, agreed, reason="agreed")

    async def finish_match(self, match: Match, winner: Any, reason: str,
                           ai_wins: bool = False,
                           resolve_tourney: bool = True) -> None:
        """winner: player_id | "draw" | None (AI won / no human winner)."""
        if match.finished:
            return
        match.finished = True
        self._stop_turn_timer(match)

        deltas: dict[str, tuple[int, int]] = {}
        if match.ranked and match.p2 is not None:
            for pid in (match.p1, match.p2):
                p = self.players.get(pid)
                if p is None:
                    continue
                if winner == "draw":
                    outcome, nominal = "draw", 5
                elif winner == pid:
                    outcome, nominal = "win", 25
                else:
                    outcome, nominal = "loss", -15
                delta, points = self.store.apply_result(p.name, p.avatar,
                                                         outcome, nominal)
                p.ranked_points = points
                deltas[pid] = (delta, points)

        for pid in (match.p1, match.p2):
            if not pid:
                continue
            p = self.players.get(pid)
            if p is None:
                continue
            if winner == "draw":
                rel = "draw"
            elif winner == pid:
                rel = "me"
            else:
                rel = "opponent"
            delta, points = deltas.get(pid, (0, p.ranked_points))
            await self.send(p, {
                "type": "result_confirmed",
                "match_id": match.id,
                "winner": rel,
                "winner_id": winner if isinstance(winner, str) and winner != "draw" else None,
                "ranked": match.ranked,
                "delta": delta,
                "ranked_points": points,
                "reason": reason,  # agreed | forfeit
            })
            if match.tourney_id:
                p.match_id = None  # bracket moves on; no rematch in tourney

        if match.tourney_id and resolve_tourney:
            tourney = self.tourneys.get(match.tourney_id)
            if tourney is not None:
                if ai_wins:
                    winner_slot = match.slots[1]
                elif winner == match.p1:
                    winner_slot = match.slots[0]
                elif winner == match.p2:
                    winner_slot = match.slots[1]
                else:
                    winner_slot = None
                fut = tourney.futures.get(
                    (match.tourney_round, match.tourney_match_index))
                if fut is not None and not fut.done():
                    fut.set_result(winner_slot)

    # -- tournament ------------------------------------------------------------------------------
    def _tourney_state(self, tourney: Tourney, player: Optional[Player]) -> dict:
        return {
            "type": "tourney_state",
            "tourney_id": tourney.id,
            "status": tourney.status,
            "round": tourney.round,
            "entrants": [
                {
                    "slot": e["slot"],
                    "name": e["name"],
                    "avatar": e["avatar"],
                    "is_ai": e["is_ai"],
                    "alive": e["alive"],
                    "connected": bool(
                        e["player_id"] and e["player_id"] in self.players
                        and self.players[e["player_id"]].connected),
                }
                for e in tourney.entrants
            ],
            "bracket": tourney.bracket,
            "your_slot": (player.tourney_slot
                          if player is not None and player.tourney_id == tourney.id
                          else None),
            "joined": len(tourney.entrants),
            "needed": TOURNEY_SIZE,
            "champion_slot": tourney.champion_slot,
        }

    async def _broadcast_tourney_state(self, tourney: Tourney) -> None:
        for e in tourney.entrants:
            if e["player_id"]:
                p = self.players.get(e["player_id"])
                await self.send(p, self._tourney_state(tourney, p))

    def _empty_bracket(self) -> dict:
        return {
            "quarter": [{"match_index": i, "a_slot": 2 * i, "b_slot": 2 * i + 1,
                         "winner_slot": None, "status": "pending",
                         "match_id": None} for i in range(4)],
            "semi": [{"match_index": i, "a_slot": None, "b_slot": None,
                      "winner_slot": None, "status": "pending",
                      "match_id": None} for i in range(2)],
            "final": [{"match_index": 0, "a_slot": None, "b_slot": None,
                       "winner_slot": None, "status": "pending",
                       "match_id": None}],
        }

    async def on_tourney_join(self, player: Player, msg: dict) -> None:
        team = msg.get("team")
        if not valid_team(team):
            await self.error(player.ws, "invalid_team",
                             "team must be a list of exactly 3 character ids")
            return
        if self._in_active_match(player):
            await self.error(player.ws, "in_match", "already in an active match")
            return
        current = self.tourneys.get(player.tourney_id or "")
        if current is not None and current.status in ("waiting", "running"):
            await self.error(player.ws, "already_in_tourney",
                             "already entered in a tournament")
            await self.send(player, self._tourney_state(current, player))
            return
        tourney = self.tourneys.get(self.waiting_tourney_id or "")
        if tourney is None or tourney.status != "waiting" \
                or len(tourney.entrants) >= TOURNEY_SIZE:
            tourney = Tourney(id=uuid.uuid4().hex[:12], bracket=self._empty_bracket())
            self.tourneys[tourney.id] = tourney
            self.waiting_tourney_id = tourney.id
        slot = len(tourney.entrants)
        tourney.entrants.append({
            "slot": slot, "name": player.name, "avatar": player.avatar,
            "is_ai": False, "alive": True, "player_id": player.id,
            "team": list(team),
        })
        player.tourney_id = tourney.id
        player.tourney_slot = slot
        player.team = list(team)
        self.queue = [(pid, t) for pid, t in self.queue if pid != player.id]
        self._cancel_room(player)
        log(f"tourney {tourney.id}: {player.name} joined slot {slot} "
            f"({len(tourney.entrants)}/{TOURNEY_SIZE})")
        await self._broadcast_tourney_state(tourney)
        if len(tourney.entrants) >= TOURNEY_SIZE:
            await self._start_tourney(tourney)

    async def on_tourney_leave(self, player: Player, msg: dict) -> None:
        tourney = self.tourneys.get(player.tourney_id or "")
        if tourney is None or tourney.status != "waiting":
            await self.error(player.ws, "not_in_tourney",
                             "you can only leave a tournament that has not started")
            return
        await self._remove_tourney_entrant(tourney, player)
        await self.send(player, {"type": "tourney_left", "tourney_id": tourney.id})

    async def _remove_tourney_entrant(self, tourney: Tourney, player: Player) -> None:
        tourney.entrants = [e for e in tourney.entrants
                            if e["player_id"] != player.id]
        for i, e in enumerate(tourney.entrants):  # compact slots
            e["slot"] = i
            if e["player_id"] in self.players:
                self.players[e["player_id"]].tourney_slot = i
        player.tourney_id = None
        player.tourney_slot = None
        await self._broadcast_tourney_state(tourney)

    async def on_tourney_start_ai_fill(self, player: Player, msg: dict) -> None:
        tourney = self.tourneys.get(player.tourney_id or "")
        if tourney is None:
            await self.error(player.ws, "not_in_tourney", "join a tournament first")
            return
        if tourney.status != "waiting":
            await self.error(player.ws, "tourney_already_started",
                             "tournament already started")
            return
        ai_index = 0
        while len(tourney.entrants) < TOURNEY_SIZE:
            slot = len(tourney.entrants)
            tourney.entrants.append({
                "slot": slot,
                "name": AI_NAMES[ai_index % len(AI_NAMES)],
                "avatar": f"ai_{ai_index + 1}",
                "is_ai": True,
                "alive": True,
                "player_id": None,
                "team": [ai_index % 10, (ai_index + 3) % 10, (ai_index + 6) % 10],
            })
            ai_index += 1
        log(f"tourney {tourney.id}: AI-filled by {player.name}")
        await self._start_tourney(tourney)

    async def _start_tourney(self, tourney: Tourney) -> None:
        if tourney.status != "waiting":
            return
        tourney.status = "running"
        if self.waiting_tourney_id == tourney.id:
            self.waiting_tourney_id = None
        await self._broadcast_tourney_state(tourney)
        tourney.task = asyncio.create_task(self._run_tourney(tourney))

    async def _run_tourney(self, tourney: Tourney) -> None:
        try:
            for round_name in ("quarter", "semi", "final"):
                tourney.round = round_name
                await self._broadcast_tourney_state(tourney)
                winners = await asyncio.gather(*[
                    self._play_tourney_match(tourney, round_name, m)
                    for m in tourney.bracket[round_name]
                ])
                await self._broadcast_tourney_state(tourney)
                if round_name == "quarter":
                    tourney.bracket["semi"][0]["a_slot"] = winners[0]
                    tourney.bracket["semi"][0]["b_slot"] = winners[1]
                    tourney.bracket["semi"][1]["a_slot"] = winners[2]
                    tourney.bracket["semi"][1]["b_slot"] = winners[3]
                elif round_name == "semi":
                    tourney.bracket["final"][0]["a_slot"] = winners[0]
                    tourney.bracket["final"][0]["b_slot"] = winners[1]
                if round_name != "final":
                    await self._heal_choice_window(tourney, round_name, winners)
            champion_slot = tourney.bracket["final"][0]["winner_slot"]
            tourney.champion_slot = champion_slot
            tourney.status = "finished"
            champ = tourney.entrants[champion_slot]
            log(f"tourney {tourney.id}: champion {champ['name']} "
                f"(slot {champion_slot}, is_ai={champ['is_ai']})")
            await self._broadcast_tourney_state(tourney)
            payload = {
                "type": "tourney_champion",
                "tourney_id": tourney.id,
                "champion_slot": champion_slot,
                "name": champ["name"],
                "avatar": champ["avatar"],
                "is_ai": champ["is_ai"],
                "prizes": {"diamonds": 150, "chest": "gold"},
            }
            for e in tourney.entrants:
                if e["player_id"]:
                    await self.send(self.players.get(e["player_id"]), payload)
        except Exception as exc:
            log(f"tourney {tourney.id} orchestrator error: {exc!r}")

    async def _heal_choice_window(self, tourney: Tourney, round_name: str,
                                  winners: list) -> None:
        advancing_humans = [
            tourney.entrants[s] for s in winners
            if s is not None and not tourney.entrants[s]["is_ai"]
        ]
        if not advancing_humans:
            return
        for e in advancing_humans:
            await self.send(self.players.get(e["player_id"]), {
                "type": "heal_choice_prompt",
                "tourney_id": tourney.id,
                "round_completed": round_name,
                "choices": list(HEAL_CHOICES),
                "timeout_seconds": HEAL_SECONDS,
            })
        deadline = time.monotonic() + HEAL_SECONDS
        while time.monotonic() < deadline:
            if all(e["slot"] in tourney.heal_choices for e in advancing_humans):
                break
            await asyncio.sleep(0.1)

    async def on_heal_choice(self, player: Player, msg: dict) -> None:
        choice = msg.get("choice")
        if choice not in HEAL_CHOICES:
            await self.error(player.ws, "invalid_choice",
                             'choice must be "heal", "rage" or "shield"')
            return
        tourney = self.tourneys.get(player.tourney_id or "")
        if tourney is None or player.tourney_slot is None:
            await self.error(player.ws, "not_in_tourney", "not in a tournament")
            return
        tourney.heal_choices[player.tourney_slot] = choice
        await self.send(player, {"type": "heal_choice_recorded", "choice": choice})

    async def _play_tourney_match(self, tourney: Tourney, round_name: str,
                                  bracket_match: dict) -> Optional[int]:
        a = tourney.entrants[bracket_match["a_slot"]]
        b = tourney.entrants[bracket_match["b_slot"]]
        bracket_match["status"] = "playing"
        idx = bracket_match["match_index"]

        if a["is_ai"] and b["is_ai"]:
            # Server-simulated: seeded 50/50 coin.
            seed = new_seed()
            winner = a if random.Random(seed).random() < 0.5 else b
            loser = b if winner is a else a
            loser["alive"] = False
            bracket_match["winner_slot"] = winner["slot"]
            bracket_match["status"] = "done"
            payload = {
                "type": "ai_match_result",
                "tourney_id": tourney.id,
                "round": round_name,
                "match_index": idx,
                "seed": seed,
                "a": {"slot": a["slot"], "name": a["name"], "is_ai": True},
                "b": {"slot": b["slot"], "name": b["name"], "is_ai": True},
                "winner_slot": winner["slot"],
                "winner_name": winner["name"],
            }
            for e in tourney.entrants:
                if e["player_id"]:
                    await self.send(self.players.get(e["player_id"]), payload)
            await self._broadcast_tourney_state(tourney)
            return winner["slot"]

        # At least one human. A human who vanished (grace expired) forfeits.
        for entrant, other in ((a, b), (b, a)):
            if not entrant["is_ai"] and entrant["player_id"] not in self.players:
                entrant["alive"] = False
                bracket_match["winner_slot"] = other["slot"]
                bracket_match["status"] = "done"
                await self._broadcast_tourney_state(tourney)
                return other["slot"]

        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        tourney.futures[(round_name, idx)] = fut
        if a["is_ai"] or b["is_ai"]:
            human, ai = (b, a) if a["is_ai"] else (a, b)
            bonus = tourney.heal_choices.pop(human["slot"], None)
            match = await self.create_match(
                human["player_id"], None, human["team"], ai["team"],
                kind="tourney_ai", ranked=False, ai_opponent=ai,
                tourney=tourney, tourney_round=round_name,
                tourney_match_index=idx,
                slots=(human["slot"], ai["slot"]),
                bonuses={human["player_id"]: bonus},
            )
        else:
            bonuses = {
                a["player_id"]: tourney.heal_choices.pop(a["slot"], None),
                b["player_id"]: tourney.heal_choices.pop(b["slot"], None),
            }
            match = await self.create_match(
                a["player_id"], b["player_id"], a["team"], b["team"],
                kind="tourney", ranked=False,
                tourney=tourney, tourney_round=round_name,
                tourney_match_index=idx,
                slots=(a["slot"], b["slot"]), bonuses=bonuses,
            )
        bracket_match["match_id"] = match.id
        await self._broadcast_tourney_state(tourney)

        winner_slot = await fut
        bracket_match["winner_slot"] = winner_slot
        bracket_match["status"] = "done"
        for e in (a, b):
            if e["slot"] != winner_slot:
                e["alive"] = False
        await self._broadcast_tourney_state(tourney)
        return winner_slot

    async def _replay_tourney_ai_match(self, old: Match) -> None:
        tourney = self.tourneys.get(old.tourney_id or "")
        if tourney is None:
            return
        human = self.players.get(old.p1)
        if human is None:
            return
        match = await self.create_match(
            old.p1, None, old.teams[old.p1],
            (old.ai_opponent or {}).get("team", []),
            kind="tourney_ai", ranked=False, ai_opponent=old.ai_opponent,
            tourney=tourney, tourney_round=old.tourney_round,
            tourney_match_index=old.tourney_match_index, slots=old.slots,
            bonuses=old.bonuses, replay=True,
        )
        tourney.bracket[old.tourney_round][old.tourney_match_index]["match_id"] = match.id

    async def _replay_tourney_human_match(self, old: Match) -> None:
        tourney = self.tourneys.get(old.tourney_id or "")
        if tourney is None:
            return
        match = await self.create_match(
            old.p1, old.p2, old.teams[old.p1], old.teams[old.p2],
            kind="tourney", ranked=False,
            tourney=tourney, tourney_round=old.tourney_round,
            tourney_match_index=old.tourney_match_index, slots=old.slots,
            bonuses=old.bonuses, replay=True,
        )
        tourney.bracket[old.tourney_round][old.tourney_match_index]["match_id"] = match.id

    # -- idle cleanup -------------------------------------------------------------------------------
    async def idle_sweeper(self) -> None:
        while True:
            await asyncio.sleep(10)
            now = time.time()
            for p in list(self.players.values()):
                if p.connected and now - p.last_seen > IDLE_SECONDS and p.ws is not None:
                    log(f"idle timeout: {p.name}")
                    try:
                        await p.ws.close(code=1001, reason="idle timeout")
                    except Exception:
                        pass


# --------------------------------------------------------------------------
# HTTP health check on / and /health (non-upgrade requests only, so that
# WebSocket clients connecting to wss://host/ still work).
# --------------------------------------------------------------------------
def make_process_request(server: GameServer):
    def health_body() -> bytes:
        return json.dumps({
            "status": "ok",
            "service": "last-survivor-server",
            "version": SERVER_VERSION,
            "online_count": server.online_count(),
        }).encode("utf-8")

    if _NEW_API:
        def process_request(connection: Any, request: Any):
            path = (request.path or "/").split("?")[0]
            upgrade = request.headers.get("Upgrade", "").lower()
            if path in ("/", "/health") and upgrade != "websocket":
                headers = Headers([
                    ("Content-Type", "application/json"),
                    ("Content-Length", str(len(health_body()))),
                ])
                return Response(200, "OK", headers, health_body())
            return None
    else:  # pragma: no cover
        def process_request(path: str, request_headers: Any):
            clean = (path or "/").split("?")[0]
            upgrade = request_headers.get("Upgrade", "").lower()
            if clean in ("/", "/health") and upgrade != "websocket":
                return (200, [("Content-Type", "application/json")], health_body())
            return None

    return process_request


async def main() -> None:
    host = os.environ.get("HOST") or "0.0.0.0"
    port = env_int("PORT", 8765)
    server = GameServer()
    asyncio.create_task(server.idle_sweeper())
    async with serve(
        server.handler,
        host,
        port,
        process_request=make_process_request(server),
        max_size=MAX_MESSAGE_BYTES,
        ping_interval=20,
        ping_timeout=20,
    ):
        log(f"last-survivor server v{SERVER_VERSION} listening on ws://{host}:{port} "
            f"(health: GET /) data={DATA_PATH} turn={TURN_SECONDS}s "
            f"grace={RECONNECT_GRACE}s")
        await asyncio.Future()  # serve forever


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
