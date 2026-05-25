from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import json
import random

app = FastAPI()

rooms: dict[str, dict] = {}          # code -> room data
room_clients: dict[str, list] = {}   # code -> list of WebSockets


def generate_code() -> str:
    while True:
        code = str(random.randint(1000, 9999))
        if code not in rooms:
            return code


async def broadcast(code: str, message: dict):
    text = json.dumps(message, ensure_ascii=False)
    dead = []
    for ws in room_clients.get(code, []):
        try:
            await ws.send_text(text)
        except Exception:
            dead.append(ws)
    for ws in dead:
        room_clients[code].remove(ws)


def get_room(code: str) -> dict:
    if code not in rooms:
        raise HTTPException(status_code=404, detail="חדר לא נמצא")
    return rooms[code]


def position_update_msg(room: dict) -> dict:
    cr = room.get("current_round")
    return {
        "type": "position_update",
        "positions": cr["positions"] if cr else {},
        "assignment_order": cr["assignment_order"] if cr else [],
    }


def round_state_msg(room: dict) -> dict | None:
    cr = room.get("current_round")
    if cr is None:
        return None
    rt = cr.get("round_type", "arrival_order")
    if rt == "arrival_order":
        return position_update_msg(room)
    if rt == "tzukon":
        return {"type": "lap_update", "laps": cr["laps"]}
    if rt == "bor":
        return {"type": "rating_update", "ratings": cr["ratings"]}
    return None


# ---- Models ----

class SetupRequest(BaseModel):
    participants: int

class AssignRequest(BaseModel):
    position: int
    participant: int

class StartRoundRequest(BaseModel):
    activity: str = ""
    round_type: str = "arrival_order"  # "arrival_order" | "tzukon" | "bor"
    activity_value: int = 100          # total points this activity is worth
    num_rounds: int = 1                # for arrival_order: how many rounds in the activity

class LapRequest(BaseModel):
    participant: int
    increment: float  # ±1, ±0.5, ±0.25

class RatingRequest(BaseModel):
    participant: int
    rating: int  # 1-10

class EndRoundRequest(BaseModel):
    n_participants: int = 0
    notes: str = ""

class AdjustRequest(BaseModel):
    participant: int
    points: float
    reason: str = ""


# ---- WebSocket ----

@app.websocket("/ws/{code}")
async def websocket_endpoint(ws: WebSocket, code: str):
    if code not in rooms:
        await ws.close(code=4004)
        return
    await ws.accept()
    room_clients.setdefault(code, []).append(ws)
    room = rooms[code]
    msg = round_state_msg(room)
    if msg is not None:
        await ws.send_text(json.dumps(msg, ensure_ascii=False))
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        clients = room_clients.get(code, [])
        if ws in clients:
            clients.remove(ws)


# ---- Room management ----

@app.post("/api/rooms")
async def create_room():
    code = generate_code()
    rooms[code] = {
        "participants": 0,
        "scores": {},
        "current_activity": None,
        "current_round": None,
        "round_history": [],
    }
    room_clients[code] = []
    return {"ok": True, "code": code}


@app.post("/api/rooms/{code}/join")
def join_room(code: str):
    room = get_room(code)
    return {
        "ok": True,
        "participants": room["participants"],
        "scores": room["scores"],
        "round_count": len(room["round_history"]),
        "round_active": room["current_round"] is not None,
    }


@app.post("/api/rooms/{code}/setup")
async def setup_room(code: str, req: SetupRequest):
    room = get_room(code)
    if req.participants < 1 or req.participants > 100:
        raise HTTPException(status_code=400, detail="מספר משתתפים חייב להיות בין 1 ל-100")
    room["participants"] = req.participants
    room["scores"] = {i: 0 for i in range(1, req.participants + 1)}
    room["current_activity"] = None
    room["current_round"] = None
    room["round_history"] = []
    await broadcast(code, {"type": "session_created", "participants": req.participants})
    return {"ok": True, "participants": req.participants}


@app.get("/api/rooms/{code}/state")
def get_room_state(code: str):
    room = get_room(code)
    return {
        "initialized": room["participants"] > 0,
        "participants": room["participants"],
        "scores": room["scores"],
        "current_round": room["current_round"],
        "round_count": len(room["round_history"]),
    }


# ---- Round ----

@app.post("/api/rooms/{code}/round/start")
async def start_round(code: str, req: StartRoundRequest = StartRoundRequest()):
    room = get_room(code)
    if room["participants"] == 0:
        raise HTTPException(status_code=400, detail="החדר לא הוגדר עדיין")
    if room["current_round"] is not None:
        raise HTTPException(status_code=400, detail="סיבוב כבר פעיל")

    ca = room["current_activity"]
    if ca is None:
        # Starting a brand-new activity
        n_rounds = req.num_rounds if req.round_type == "arrival_order" and req.num_rounds > 0 else 1
        per_round = round(req.activity_value / n_rounds, 4)
        ca = {
            "type": req.round_type,
            "activity": req.activity,
            "activity_value": req.activity_value,
            "num_rounds": n_rounds,
            "rounds_done": 0,
            "per_round_value": per_round,
        }
        room["current_activity"] = ca

    round_num = ca["rounds_done"] + 1
    if ca["type"] == "tzukon":
        room["current_round"] = {"round_type": "tzukon", "activity": ca["activity"],
                                  "laps": {}, "lap_history": []}
    elif ca["type"] == "bor":
        room["current_round"] = {"round_type": "bor", "activity": ca["activity"],
                                  "ratings": {}}
    else:
        room["current_round"] = {"round_type": "arrival_order", "activity": ca["activity"],
                                  "positions": {}, "assignment_order": []}

    await broadcast(code, {
        "type": "round_started",
        "activity": ca["activity"],
        "round_type": ca["type"],
        "round_num": round_num,
        "num_rounds": ca["num_rounds"],
    })
    return {"ok": True, "round_num": round_num, "num_rounds": ca["num_rounds"]}


@app.post("/api/rooms/{code}/round/assign")
async def assign_position(code: str, req: AssignRequest):
    room = get_room(code)
    if room["current_round"] is None:
        raise HTTPException(status_code=400, detail="אין סיבוב פעיל")
    if req.position < 1 or req.participant < 1:
        raise HTTPException(status_code=400, detail="ערך לא תקין")

    positions = room["current_round"]["positions"]
    order = room["current_round"]["assignment_order"]

    existing = next((p for p, v in positions.items() if v == req.participant and p != req.position), None)
    if existing is not None:
        raise HTTPException(status_code=400, detail=f"משתתף {req.participant} כבר במקום {existing}")

    if req.position in positions and req.position in order:
        order.remove(req.position)

    positions[req.position] = req.participant
    order.append(req.position)

    await broadcast(code, position_update_msg(room))
    return {"ok": True, "positions": positions, "assignment_order": order}


@app.post("/api/rooms/{code}/round/clear/{position}")
async def clear_position(code: str, position: int):
    room = get_room(code)
    if room["current_round"] is None:
        raise HTTPException(status_code=400, detail="אין סיבוב פעיל")
    positions = room["current_round"]["positions"]
    order = room["current_round"]["assignment_order"]
    if position not in positions:
        raise HTTPException(status_code=400, detail="המיקום ריק")
    removed = positions.pop(position)
    if position in order:
        order.remove(position)
    await broadcast(code, position_update_msg(room))
    return {"ok": True, "removed_participant": removed, "positions": positions, "assignment_order": order}


@app.post("/api/rooms/{code}/round/compact")
async def compact_positions(code: str):
    room = get_room(code)
    if room["current_round"] is None:
        raise HTTPException(status_code=400, detail="אין סיבוב פעיל")
    positions = room["current_round"]["positions"]
    sorted_entries = sorted(positions.items(), key=lambda x: int(x[0]))
    new_positions = {i + 1: part for i, (_, part) in enumerate(sorted_entries)}
    room["current_round"]["positions"] = new_positions
    room["current_round"]["assignment_order"] = list(new_positions.keys())
    await broadcast(code, position_update_msg(room))
    return {"ok": True, "positions": new_positions, "assignment_order": list(new_positions.keys())}


@app.post("/api/rooms/{code}/round/lap")
async def add_lap(code: str, req: LapRequest):
    room = get_room(code)
    cr = room["current_round"]
    if cr is None or cr.get("round_type") != "tzukon":
        raise HTTPException(status_code=400, detail="לא מצב צוקון")
    if req.increment not in (1, 0.5, 0.25, -1, -0.5, -0.25):
        raise HTTPException(status_code=400, detail="קפיצה לא תקינה")
    laps = cr["laps"]
    new_val = round(laps.get(req.participant, 0) + req.increment, 2)
    if new_val <= 0:
        laps.pop(req.participant, None)
    else:
        laps[req.participant] = new_val
    cr["lap_history"].append({"participant": req.participant, "increment": req.increment})
    await broadcast(code, {"type": "lap_update", "laps": laps})
    return {"ok": True, "laps": laps}


@app.post("/api/rooms/{code}/round/lap/undo")
async def undo_lap(code: str):
    room = get_room(code)
    cr = room["current_round"]
    if cr is None or cr.get("round_type") != "tzukon":
        raise HTTPException(status_code=400, detail="לא מצב צוקון")
    history = cr["lap_history"]
    if not history:
        raise HTTPException(status_code=400, detail="אין מה לבטל")
    last = history.pop()
    laps = cr["laps"]
    laps[last["participant"]] = round(laps.get(last["participant"], 0) - last["increment"], 2)
    if laps[last["participant"]] <= 0:
        laps.pop(last["participant"], None)
    await broadcast(code, {"type": "lap_update", "laps": laps})
    return {"ok": True, "laps": laps, "removed": last}


@app.post("/api/rooms/{code}/round/rating")
async def set_rating(code: str, req: RatingRequest):
    room = get_room(code)
    cr = room["current_round"]
    if cr is None or cr.get("round_type") != "bor":
        raise HTTPException(status_code=400, detail="לא מצב חפירת בור")
    if req.rating < 1 or req.rating > 10:
        raise HTTPException(status_code=400, detail="דירוג חייב להיות בין 1 ל-10")
    cr["ratings"][req.participant] = req.rating
    await broadcast(code, {"type": "rating_update", "ratings": cr["ratings"]})
    return {"ok": True, "ratings": cr["ratings"]}


@app.post("/api/rooms/{code}/round/rating/clear/{participant}")
async def clear_rating(code: str, participant: int):
    room = get_room(code)
    cr = room["current_round"]
    if cr is None or cr.get("round_type") != "bor":
        raise HTTPException(status_code=400, detail="לא מצב חפירת בור")
    if participant not in cr["ratings"]:
        raise HTTPException(status_code=400, detail="לא הוגדר דירוג")
    cr["ratings"].pop(participant)
    await broadcast(code, {"type": "rating_update", "ratings": cr["ratings"]})
    return {"ok": True, "ratings": cr["ratings"]}


@app.post("/api/rooms/{code}/round/undo")
async def undo_last(code: str):
    room = get_room(code)
    if room["current_round"] is None:
        raise HTTPException(status_code=400, detail="אין סיבוב פעיל")
    order = room["current_round"]["assignment_order"]
    positions = room["current_round"]["positions"]
    if not order:
        raise HTTPException(status_code=400, detail="אין מה לבטל")
    last_pos = order.pop()
    removed = positions.pop(last_pos)
    await broadcast(code, position_update_msg(room))
    return {"ok": True, "removed_position": last_pos, "removed_participant": removed,
            "positions": positions, "assignment_order": order}


@app.post("/api/rooms/{code}/round/end")
async def end_round(code: str, req: EndRoundRequest = EndRoundRequest()):
    room = get_room(code)
    cr = room["current_round"]
    if cr is None:
        raise HTTPException(status_code=400, detail="אין סיבוב פעיל")
    ca = room["current_activity"]
    if ca is None:
        raise HTTPException(status_code=400, detail="אין אקט פעיל")

    round_type = cr.get("round_type", "arrival_order")
    round_scores = {}
    value = ca["per_round_value"]  # points available for 1st in this round

    def award(sorted_entries):
        # Use client-sent active count; fall back to entries only if not provided
        n = req.n_participants if req.n_participants > 0 else len(sorted_entries)
        for rank, participant in enumerate(sorted_entries):
            pts = round(value * (n - rank) / n, 2) if n > 0 else 0
            if pts > 0:
                room["scores"].setdefault(participant, 0)
                room["scores"][participant] = round(room["scores"][participant] + pts, 2)
                round_scores[participant] = pts

    if round_type == "tzukon":
        laps = cr.get("laps", {})
        sorted_entries = sorted(laps.items(), key=lambda x: -x[1])
        award([int(p) for p, _ in sorted_entries])
        sorted_laps = [[int(p), float(l)] for p, l in sorted_entries]
        room["round_history"].append({
            "round_type": "tzukon", "activity": ca["activity"],
            "round_num": ca["rounds_done"] + 1, "num_rounds": ca["num_rounds"],
            "laps": {str(k): v for k, v in laps.items()}, "round_scores": round_scores,
            "notes": req.notes,
        })
        extra = {"sorted_laps": sorted_laps}
    elif round_type == "bor":
        ratings = cr.get("ratings", {})
        sorted_entries = sorted(ratings.items(), key=lambda x: -x[1])
        n = req.n_participants if req.n_participants > 0 else len(sorted_entries)
        rank, i = 0, 0
        while i < len(sorted_entries):
            current_rating = sorted_entries[i][1]
            j = i
            while j < len(sorted_entries) and sorted_entries[j][1] == current_rating:
                j += 1
            pts = round(value * (n - rank) / n, 2) if n > 0 else 0
            for k in range(i, j):
                participant = int(sorted_entries[k][0])
                if pts > 0:
                    room["scores"].setdefault(participant, 0)
                    room["scores"][participant] = round(room["scores"][participant] + pts, 2)
                    round_scores[participant] = pts
            rank += (j - i)
            i = j
        sorted_ratings = [[int(p), int(r)] for p, r in sorted_entries]
        room["round_history"].append({
            "round_type": "bor", "activity": ca["activity"],
            "round_num": ca["rounds_done"] + 1, "num_rounds": ca["num_rounds"],
            "ratings": {str(k): v for k, v in ratings.items()}, "round_scores": round_scores,
            "notes": req.notes,
        })
        extra = {"sorted_ratings": sorted_ratings}
    else:
        positions = cr.get("positions", {})
        sorted_entries = sorted(positions.items(), key=lambda x: int(x[0]))
        award([part for _, part in sorted_entries])
        sorted_positions = [[int(p), part] for p, part in sorted_entries]
        room["round_history"].append({
            "round_type": "arrival_order", "activity": ca["activity"],
            "round_num": ca["rounds_done"] + 1, "num_rounds": ca["num_rounds"],
            "positions": {str(k): v for k, v in positions.items()}, "round_scores": round_scores,
            "notes": req.notes,
        })
        extra = {"sorted_positions": sorted_positions}

    ca["rounds_done"] += 1
    activity_done = ca["rounds_done"] >= ca["num_rounds"]
    room["current_round"] = None
    if activity_done:
        room["current_activity"] = None

    msg = {
        "type": "round_ended",
        "round_type": round_type,
        "activity_done": activity_done,
        "round_num": ca["rounds_done"],
        "num_rounds": ca["num_rounds"],
        "round_scores": round_scores,
        "scores": room["scores"],
        **extra,
    }
    await broadcast(code, msg)
    return {"ok": True, **{k: v for k, v in msg.items() if k != "type"}}


@app.post("/api/rooms/{code}/adjust")
async def adjust_points(code: str, req: AdjustRequest):
    room = get_room(code)
    if req.participant not in room["scores"]:
        raise HTTPException(status_code=400, detail="משתתף לא נמצא")
    room["scores"][req.participant] = round(room["scores"][req.participant] + req.points, 2)
    room["round_history"].append({
        "round_type": "adjustment",
        "activity": req.reason or "התאמה ידנית",
        "round_num": 1,
        "num_rounds": 1,
        "participant": req.participant,
        "points": req.points,
        "reason": req.reason,
        "round_scores": {req.participant: req.points},
        "notes": "",
    })
    msg = {
        "type": "adjustment",
        "participant": req.participant,
        "points": req.points,
        "reason": req.reason,
        "scores": room["scores"],
    }
    await broadcast(code, msg)
    return {"ok": True, **msg}


@app.get("/api/rooms/{code}/summary")
def get_summary(code: str):
    room = get_room(code)
    all_participants = set(room["scores"].keys())
    for rnd in room["round_history"]:
        all_participants.update(rnd["round_scores"].keys())
    return {
        "participants": room["participants"],
        "scores": room["scores"],
        "round_history": room["round_history"],
        "round_count": len(room["round_history"]),
        "all_participants": sorted(all_participants),
    }


app.mount("/", StaticFiles(directory="static", html=True), name="static")

if __name__ == "__main__":
    import uvicorn, os
    port = int(os.environ.get("PORT", 8083))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=True)
