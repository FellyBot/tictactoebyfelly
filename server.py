import asyncio
import json
import random
import string
import time
import uuid
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI()

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# ---------- in-memory state ----------
# rooms[code] = {...room dict...}
# connections[code] = { uid: websocket }
rooms = {}
connections = {}

MAX_MARKS = 3
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def new_code():
    while True:
        code = "".join(random.choice(CODE_CHARS) for _ in range(4))
        if code not in rooms:
            return code


def new_id():
    return uuid.uuid4().hex[:10]


def empty_match(p1, p1name, p2, p2name):
    p1sym = random.choice(["X", "O"])
    p2sym = "O" if p1sym == "X" else "X"
    return {
        "p1": p1, "p1name": p1name, "p2": p2, "p2name": p2name,
        "p1symbol": p1sym, "p2symbol": p2sym,
        "board": [None] * 9, "marks": {"X": [], "O": []},
        "turn": "X", "winner": None, "processed": False,
        "createdAt": time.time(),
    }


def check_winner(board):
    lines = [(0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6)]
    for a, b, c in lines:
        if board[a] and board[a] == board[b] == board[c]:
            return board[a]
    return None


def default_room(host_uid, host_name):
    host_token = uuid.uuid4().hex
    return {
        "host_uid": host_uid,
        "host_token": host_token,
        "lobby_name": "Game Night",
        "locked": False,
        "allow_host_play": False,
        "mode": "freeform",
        "ffa_ends_at": None,
        "ffa_duration_min": 5,
        "players": {host_uid: {"name": host_name, "kicked": False, "isHost": True}},
        "scores": {},
        "games": {},
        "bracket": None,
    }


def public_state(code):
    room = rooms[code]
    return {
        "code": code,
        "lobbyName": room["lobby_name"],
        "locked": room["locked"],
        "allowHostPlay": room["allow_host_play"],
        "mode": room["mode"],
        "ffaEndsAt": room["ffa_ends_at"],
        "ffaDurationMin": room["ffa_duration_min"],
        "players": room["players"],
        "scores": room["scores"],
        "games": room["games"],
        "bracket": room["bracket"],
        "hostUid": room["host_uid"],
    }


async def broadcast(code):
    if code not in connections:
        return
    payload = json.dumps({"type": "state", "state": public_state(code)})
    dead = []
    for uid, ws in connections[code].items():
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(uid)
    for uid in dead:
        connections[code].pop(uid, None)


async def send_error(ws, message):
    try:
        await ws.send_text(json.dumps({"type": "error", "message": message}))
    except Exception:
        pass


def is_host(room, token):
    return token is not None and token == room["host_token"]


def eligible_pool(room):
    pool = [pid for pid, p in room["players"].items() if not p["kicked"]]
    if not room["allow_host_play"]:
        pool = [pid for pid in pool if pid != room["host_uid"]]
    return pool


def busy_ids(room):
    busy = set()
    for g in room["games"].values():
        if not g["winner"]:
            busy.add(g["p1"])
            busy.add(g["p2"])
    return busy


def create_matches(room, pairs):
    for a, b in pairs:
        mid = new_id()
        room["games"][mid] = empty_match(a, room["players"][a]["name"], b, room["players"][b]["name"])


def auto_pair_once(room):
    busy = busy_ids(room)
    pool = [pid for pid in eligible_pool(room) if pid not in busy]
    random.shuffle(pool)
    pairs = []
    while len(pool) >= 2:
        pairs.append((pool.pop(), pool.pop()))
    if pairs:
        create_matches(room, pairs)
    return len(pairs) > 0


def check_ffa_progress(room):
    if room["mode"] != "ffa":
        return
    now = time.time()
    unfinished = [g for g in room["games"].values() if not g["winner"]]
    if now >= (room["ffa_ends_at"] or 0):
        if not unfinished:
            room["mode"] = "ffa-ended"
        return
    finished_unprocessed = [mid for mid, g in room["games"].items() if g["winner"] and not g["processed"]]
    if not finished_unprocessed:
        return
    for mid in finished_unprocessed:
        room["games"][mid]["processed"] = True
    auto_pair_once(room)


def apply_score(room, pid, key):
    s = room["scores"].setdefault(pid, {"w": 0, "l": 0, "d": 0})
    s[key] += 1


def make_move(room, uid, match_id, idx):
    game = room["games"].get(match_id)
    if not game or game["winner"]:
        return
    my_symbol = None
    if game["p1"] == uid:
        my_symbol = game["p1symbol"]
    elif game["p2"] == uid:
        my_symbol = game["p2symbol"]
    if not my_symbol or game["turn"] != my_symbol:
        return
    if game["board"][idx]:
        return

    game["board"][idx] = my_symbol
    game["marks"][my_symbol].append(idx)
    if len(game["marks"][my_symbol]) > MAX_MARKS:
        oldest = game["marks"][my_symbol].pop(0)
        if game["board"][oldest] == my_symbol and oldest != idx:
            game["board"][oldest] = None

    winner_sym = check_winner(game["board"])
    if winner_sym:
        game["winner"] = winner_sym
        win_id = game["p1"] if winner_sym == game["p1symbol"] else game["p2"]
        lose_id = game["p2"] if winner_sym == game["p1symbol"] else game["p1"]
        apply_score(room, win_id, "w")
        apply_score(room, lose_id, "l")
    elif all(game["board"]):
        game["winner"] = "draw"
        apply_score(room, game["p1"], "d")
        apply_score(room, game["p2"], "d")
    else:
        game["turn"] = "O" if game["turn"] == "X" else "X"

    check_ffa_progress(room)
    sync_bracket_winners(room)


def sync_bracket_winners(room):
    bracket = room["bracket"]
    if not bracket:
        return
    current = bracket["rounds"][-1]
    for entry in current:
        if entry["matchId"] and not entry["winner"]:
            g = room["games"].get(entry["matchId"])
            if g and g["winner"] and g["winner"] != "draw":
                entry["winner"] = g["p1"] if g["winner"] == g["p1symbol"] else g["p2"]


def start_elimination(room):
    pool = eligible_pool(room)
    random.shuffle(pool)
    if len(pool) < 2:
        return False
    room["games"] = {}
    round_entries = []
    i = 0
    while i < len(pool):
        if i + 1 < len(pool):
            a, b = pool[i], pool[i+1]
            mid = new_id()
            room["games"][mid] = empty_match(a, room["players"][a]["name"], b, room["players"][b]["name"])
            round_entries.append({"p1": a, "p1name": room["players"][a]["name"],
                                   "p2": b, "p2name": room["players"][b]["name"],
                                   "winner": None, "matchId": mid})
        else:
            a = pool[i]
            round_entries.append({"p1": a, "p1name": room["players"][a]["name"],
                                   "p2": None, "p2name": None,
                                   "winner": a, "matchId": None})
        i += 2
    room["bracket"] = {"rounds": [round_entries], "champion": None}
    room["scores"] = {}
    room["mode"] = "elimination"
    return True


def advance_bracket_round(room):
    bracket = room["bracket"]
    if not bracket:
        return
    current = bracket["rounds"][-1]
    winners = [(e["winner"], e["p1name"] if e["winner"] == e["p1"] else e["p2name"])
               for e in current if e["winner"]]
    if len(winners) <= 1:
        bracket["champion"] = winners[0][0] if winners else None
        room["mode"] = "elimination-ended"
        return
    next_round = []
    i = 0
    while i < len(winners):
        if i + 1 < len(winners):
            (a, aname), (b, bname) = winners[i], winners[i+1]
            mid = new_id()
            room["games"][mid] = empty_match(a, aname, b, bname)
            next_round.append({"p1": a, "p1name": aname, "p2": b, "p2name": bname,
                                "winner": None, "matchId": mid})
        else:
            a, aname = winners[i]
            next_round.append({"p1": a, "p1name": aname, "p2": None, "p2name": None,
                                "winner": a, "matchId": None})
        i += 2
    bracket["rounds"].append(next_round)


# ---------- websocket endpoint ----------
@app.on_event("startup")
async def start_background_loop():
    async def loop():
        while True:
            await asyncio.sleep(2)
            for code, room in list(rooms.items()):
                if room["mode"] == "ffa":
                    before = room["mode"]
                    check_ffa_progress(room)
                    if room["mode"] != before or True:
                        await broadcast(code)
    asyncio.create_task(loop())


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    my_code = None
    my_uid = None
    try:
        while True:
            raw = await ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            action = msg.get("action")

            if action == "create_room":
                name = (msg.get("name") or "").strip()[:40]
                if not name:
                    await send_error(ws, "Enter a name first")
                    continue
                code = new_code()
                uid = new_id()
                rooms[code] = default_room(uid, name)
                connections.setdefault(code, {})[uid] = ws
                my_code, my_uid = code, uid
                await ws.send_text(json.dumps({
                    "type": "joined", "code": code, "uid": uid, "isHost": True,
                    "hostToken": rooms[code]["host_token"], "name": name
                }))
                await broadcast(code)
                continue

            if action == "join_room":
                code = (msg.get("code") or "").strip().upper()
                name = (msg.get("name") or "").strip()[:40]
                if code not in rooms:
                    await send_error(ws, "That room code doesn't exist")
                    continue
                if not name:
                    await send_error(ws, "Enter a name first")
                    continue
                room = rooms[code]
                if room["locked"]:
                    await send_error(ws, "This room is locked")
                    continue
                uid = new_id()
                room["players"][uid] = {"name": name, "kicked": False, "isHost": False}
                connections.setdefault(code, {})[uid] = ws
                my_code, my_uid = code, uid
                await ws.send_text(json.dumps({
                    "type": "joined", "code": code, "uid": uid, "isHost": False, "name": name
                }))
                await broadcast(code)
                continue

            if action == "reclaim_host":
                code = (msg.get("code") or "").strip().upper()
                token = msg.get("token")
                if code not in rooms or not is_host(rooms[code], token):
                    await send_error(ws, "Room code or host key not recognized")
                    continue
                room = rooms[code]
                uid = new_id()
                room["players"].setdefault(uid, {"name": "Host", "kicked": False, "isHost": True})
                connections.setdefault(code, {})[uid] = ws
                my_code, my_uid = code, uid
                await ws.send_text(json.dumps({
                    "type": "joined", "code": code, "uid": uid, "isHost": True,
                    "hostToken": token, "name": room["players"][uid]["name"]
                }))
                await broadcast(code)
                continue

            # all remaining actions require an active room
            if not my_code or my_code not in rooms:
                continue
            room = rooms[my_code]
            token = msg.get("hostToken")
            host_ok = is_host(room, token)

            if action == "make_move":
                make_move(room, my_uid, msg.get("matchId"), msg.get("idx"))
                await broadcast(my_code)

            elif action == "kick" and host_ok:
                target = msg.get("id")
                if target in room["players"]:
                    room["players"][target]["kicked"] = True
                await broadcast(my_code)

            elif action == "set_lobby_name" and host_ok:
                val = (msg.get("value") or "").strip()[:60]
                if val:
                    room["lobby_name"] = val
                await broadcast(my_code)

            elif action == "toggle_lock" and host_ok:
                room["locked"] = not room["locked"]
                await broadcast(my_code)

            elif action == "toggle_host_play" and host_ok:
                room["allow_host_play"] = not room["allow_host_play"]
                await broadcast(my_code)

            elif action == "reset_lobby" and host_ok:
                keep_host = room["players"].get(room["host_uid"])
                room["players"] = {room["host_uid"]: keep_host} if keep_host else {}
                room["scores"] = {}
                room["games"] = {}
                room["bracket"] = None
                room["mode"] = "freeform"
                room["ffa_ends_at"] = None
                await broadcast(my_code)

            elif action == "auto_pair" and host_ok:
                if not auto_pair_once(room):
                    await send_error(ws, "Nobody free to pair right now")
                await broadcast(my_code)

            elif action == "start_ffa" and host_ok:
                mins = float(msg.get("minutes") or 5)
                room["mode"] = "ffa"
                room["ffa_duration_min"] = mins
                room["ffa_ends_at"] = time.time() + mins * 60
                room["games"] = {}
                room["scores"] = {}
                auto_pair_once(room)
                await broadcast(my_code)

            elif action == "end_ffa" and host_ok:
                room["mode"] = "ffa-ended"
                await broadcast(my_code)

            elif action == "back_to_freeform" and host_ok:
                room["mode"] = "freeform"
                room["ffa_ends_at"] = None
                room["games"] = {}
                await broadcast(my_code)

            elif action == "set_manual_match" and host_ok:
                p1, p2 = msg.get("p1"), msg.get("p2")
                if p1 in room["players"] and p2 in room["players"]:
                    create_matches(room, [(p1, p2)])
                await broadcast(my_code)

            elif action == "start_elimination" and host_ok:
                if not start_elimination(room):
                    await send_error(ws, "Need at least 2 players")
                await broadcast(my_code)

            elif action == "advance_round" and host_ok:
                advance_bracket_round(room)
                await broadcast(my_code)

    except WebSocketDisconnect:
        pass
    finally:
        if my_code and my_code in connections:
            connections[my_code].pop(my_uid, None)
