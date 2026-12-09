"""KINGS Lucky Draw. Serve the WSGI application behind HTTPS."""
import base64
import binascii
import hmac
import json
import os
import secrets
import sqlite3
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS draw (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL,
    pending TEXT
);
INSERT OR IGNORE INTO draw VALUES (1, 0, NULL);
CREATE TABLE IF NOT EXISTS staff (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    department TEXT NOT NULL,
    campus TEXT NOT NULL,
    assigned_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS prizes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 5000),
    position INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS winners (
    draw_no INTEGER PRIMARY KEY,
    staff_id TEXT NOT NULL UNIQUE REFERENCES staff(id),
    prize_id TEXT NOT NULL REFERENCES prizes(id),
    awarded_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS winners_no_reused_prize
BEFORE INSERT ON winners
WHEN EXISTS (
    SELECT 1 FROM winners w
    JOIN prizes previous ON previous.id=w.prize_id
    JOIN prizes candidate ON candidate.id=NEW.prize_id
    WHERE lower(trim(previous.name))=lower(trim(candidate.name))
)
BEGIN
    SELECT RAISE(ABORT, 'A prize with this name has already been won.');
END;
"""
WINNER_QUERY = """
SELECT s.id AS staffId, s.name, s.department AS dept, s.campus,
       s.assigned_id AS assignedId, p.id AS prizeId, p.name AS prizeName, w.awarded_at AS at
FROM winners w JOIN staff s ON s.id=w.staff_id JOIN prizes p ON p.id=w.prize_id
ORDER BY w.draw_no
"""
RANDOM = secrets.SystemRandom()


class DrawError(Exception):
    def __init__(self, message, status="400 Bad Request", state=None):
        super().__init__(message)
        self.status = status
        self.state = state


def connect(db_path):
    db = sqlite3.connect(db_path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    return db


def rows(db, query):
    records = [dict(row) for row in db.execute(query)]
    for record in records:
        if "assignedId" in record:
            record["assignedId"] = bool(record["assignedId"])
    return records


def snapshot(db):
    meta = db.execute("SELECT revision,pending FROM draw WHERE id=1").fetchone()
    return {
        "rev": meta["revision"],
        "pending": json.loads(meta["pending"]) if meta["pending"] else None,
        "staff": rows(db, """SELECT id,name,department AS dept,campus,
                             assigned_id != 0 AS assignedId FROM staff ORDER BY rowid"""),
        "prizes": rows(db, "SELECT id,name,quantity AS qty FROM prizes ORDER BY position"),
        "winners": rows(db, WINNER_QUERY),
    }


def clean_text(value, limit, required=True):
    if not isinstance(value, str) or len(value) > limit or required and not value.strip():
        raise DrawError("Check the required text fields and their lengths.")
    return value.strip()


def checked_list(payload, field, limit):
    items = payload.get(field)
    if not isinstance(items, list) or len(items) > limit or any(not isinstance(item, dict) for item in items):
        raise DrawError("Invalid " + field + " list.")
    return items


def name_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).lower().split())


def staff_key(person):
    if not person.get("assignedId"):
        return ("id", name_key(person.get("staffId", person.get("id", ""))))
    return ("details", *(name_key(person.get(field, "")) for field in ("name", "dept", "campus")))


def replace_staff(db, data, state):
    if state["winners"]:
        raise DrawError("The live roster is locked after the first winner.")
    staff = checked_list(data, "staff", 10000)
    if not staff:
        raise DrawError("Import at least one staff member.")
    seen = set()
    identities = set()
    roster = []
    for person in staff:
        staff_id = clean_text(person.get("id"), 160)
        key = staff_id.casefold()
        if key in seen:
            raise DrawError("Duplicate employee ID: " + staff_id)
        seen.add(key)
        entry = {
            "id": staff_id,
            "name": clean_text(person.get("name"), 300),
            "dept": clean_text(person.get("dept", ""), 300, False),
            "campus": clean_text(person.get("campus", ""), 300, False),
            "assignedId": person.get("assignedId") is True,
        }
        identity = staff_key(entry)
        if identity in identities:
            raise DrawError("Duplicate staff entry. Use a distinct Employee ID for each person.")
        identities.add(identity)
        roster.append((entry["id"], entry["name"], entry["dept"], entry["campus"], int(entry["assignedId"])))
    db.execute("DELETE FROM staff")
    db.executemany("INSERT INTO staff VALUES (?,?,?,?,?)", roster)


def replace_prizes(db, data, state):
    prizes = {}
    names = set()
    for position, prize in enumerate(checked_list(data, "prizes", 1000)):
        prize_id = clean_text(prize.get("id"), 160)
        title = clean_text(prize.get("name"), 120)
        quantity = prize.get("qty")
        if prize_id in prizes or type(quantity) is not int or not 1 <= quantity <= 5000:
            raise DrawError("Prize IDs must be unique and quantities must be between 1 and 5,000.")
        key = name_key(title)
        if key in names:
            raise DrawError("Prize names must be unique.")
        names.add(key)
        prizes[prize_id] = (title, quantity, position)
    counts = Counter(winner["prizeId"] for winner in state["winners"])
    for prize in state["prizes"]:
        used = counts[prize["id"]]
        new = prizes.get(prize["id"])
        if used and (not new or new[0] != prize["name"] or new[1] < used):
            raise DrawError("Keep awarded prizes, their names and at least the quantity already awarded.")
        if not new:
            db.execute("DELETE FROM prizes WHERE id=?", (prize["id"],))
    db.executemany("""INSERT INTO prizes VALUES (?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                      name=excluded.name,quantity=excluded.quantity,position=excluded.position""",
                   [(prize_id, *details) for prize_id, details in prizes.items()])


def remaining_awards(state):
    used = {name_key(winner["prizeName"]) for winner in state["winners"]}
    available = {}
    for prize in state["prizes"]:
        key = name_key(prize["name"])
        if key not in used:
            available.setdefault(key, prize)
    return list(available.values())


def eligible_staff(state):
    used = {staff_key(winner) for winner in state["winners"]}
    eligible = {}
    for person in state["staff"]:
        key = staff_key(person)
        if key not in used:
            eligible.setdefault(key, person["id"])
    return list(eligible.values())


def update_round(db, action, state):
    pending = state["pending"]
    awards = remaining_awards(state)
    if not awards:
        raise DrawError("There are no remaining prizes.")
    eligible = eligible_staff(state)
    if action == "shortlist":
        if not eligible:
            raise DrawError("All eligible staff have already won.")
        pending = {"prizeId":None, "finalistIds":[RANDOM.choice(eligible)], "flow":2}
    else:
        selected = pending.get("finalistIds", [])
        if len(selected) != 1 or selected[0] not in eligible:
            raise DrawError("The selected staff member is ineligible.", "409 Conflict", state)
        if action == "prize":
            if pending.get("prizeId"):
                raise DrawError("A prize is already reserved for this spin.", "409 Conflict", state)
            pending["prizeId"] = RANDOM.choice(awards)["id"]
        else:
            prize_id = pending.get("prizeId")
            if not any(prize["id"] == prize_id for prize in awards):
                raise DrawError("Spin the prize wheel first.", "409 Conflict", state)
            db.execute("INSERT INTO winners (staff_id,prize_id,awarded_at) VALUES (?,?,?)",
                       (selected[0], prize_id, datetime.now(timezone.utc).isoformat(timespec="seconds")))
            pending = None
    db.execute("UPDATE draw SET pending=? WHERE id=1", (json.dumps(pending) if pending else None,))


def update(db, action, data):
    db.execute("BEGIN IMMEDIATE")
    state = snapshot(db)
    revision = data.get("revision")
    if type(revision) is not int or revision != state["rev"]:
        raise DrawError("Another operator updated the draw. The latest state is loaded.", "409 Conflict", state)
    if bool(state["pending"]) != (action in ("prize","winner")):
        text = "Finish the current prize spin first." if state["pending"] else "Draw a staff member first."
        raise DrawError(text, "409 Conflict", state)
    if action == "staff":
        replace_staff(db, data, state)
    elif action == "prizes":
        replace_prizes(db, data, state)
    elif action == "reset":
        db.execute("DELETE FROM winners")
        db.execute("DELETE FROM prizes")
        db.execute("DELETE FROM staff")
    else:
        update_round(db, action, state)
    db.execute("UPDATE draw SET revision=revision+1 WHERE id=1")
    return snapshot(db)


def role_for(raw, credentials):
    try:
        scheme, encoded = raw.split(" ", 1)
        if scheme.lower() != "basic":
            return None
        candidate = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None
    for role, expected in credentials.items():
        if hmac.compare_digest(candidate, expected):
            return role
    return None


def create_application(db_path, admin_password, viewer_password=None, admin_user="admin", viewer_user="viewer"):
    for password in filter(None, (admin_password, viewer_password)):
        if len(password) < 16:
            raise ValueError("Use passwords of at least 16 characters.")
    if not admin_password or not admin_user or ":" in admin_user or not viewer_user or ":" in viewer_user:
        raise ValueError("Set a valid admin user and password.")
    credentials = {"admin":f"{admin_user}:{admin_password}".encode()}
    if viewer_password:
        if admin_user == viewer_user or admin_password == viewer_password:
            raise ValueError("Use a separate username and password for the viewer.")
        credentials["viewer"] = f"{viewer_user}:{viewer_password}".encode()
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(db_path)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        previous = snapshot(db)
        pending = previous["pending"]
        if pending and not remaining_awards(previous):
            db.execute("UPDATE draw SET pending=NULL,revision=revision+1 WHERE id=1")
        elif pending and pending.get("flow") != 2:
            eligible = list(set(pending.get("finalistIds", [])) & set(eligible_staff(previous)))
            migrated = {"prizeId":None,"finalistIds":[RANDOM.choice(eligible)],"flow":2} if eligible else None
            db.execute("UPDATE draw SET revision=revision+1,pending=? WHERE id=1",
                       (json.dumps(migrated) if migrated else None,))
        elif pending:
            valid = set(eligible_staff(previous))
            if not set(pending.get("finalistIds", [])) <= valid:
                db.execute("UPDATE draw SET pending=NULL,revision=revision+1 WHERE id=1")
            elif pending.get("prizeId") and not any(
                prize["id"] == pending["prizeId"] for prize in remaining_awards(previous)
            ):
                pending["prizeId"] = None
                db.execute("UPDATE draw SET pending=?,revision=revision+1 WHERE id=1", (json.dumps(pending),))


    marker = b"const hosted = false;"
    admin_page = (ROOT / "KINGS_Lucky_Draw.html").read_bytes()
    if admin_page.count(marker) != 1:
        raise ValueError("The bundled HTML is missing its server marker.")
    admin_page = admin_page.replace(marker,b"const hosted = true;")
    winners_page = (ROOT / "winners.html").read_bytes()

    def application(environ, start_response):
        def send(status, body, content_type="text/plain; charset=utf-8", headers=()):
            if isinstance(body,str):
                body = body.encode()
            start_response(status, [
                ("Content-Type",content_type), ("Content-Length",str(len(body))),
                ("Cache-Control","no-store"), ("X-Content-Type-Options","nosniff"),
                ("Referrer-Policy","no-referrer"), ("X-Frame-Options","DENY"),
                ("Content-Security-Policy","default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; media-src 'self' blob:; img-src 'self' data:; frame-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"),
                *headers,
            ])
            return [body]

        def jsonify(data, status="200 OK"):
            return send(status,json.dumps(data,ensure_ascii=False),"application/json; charset=utf-8")

        method = environ["REQUEST_METHOD"]
        route = environ.get("PATH_INFO","")
        if route == "/":
            return send("302 Found","",headers=[("Location","/winners")])
        role = role_for(environ.get("HTTP_AUTHORIZATION",""),credentials)
        if not role:
            return send("401 Unauthorized","Sign in to KINGS Lucky Draw.",headers=[("WWW-Authenticate",'Basic realm="KINGS Lucky Draw", charset="UTF-8"')])
        if route not in ("/winners","/api/winners") and role != "admin":
            return send("403 Forbidden","An administrator account is required.")
        if method == "GET" and route in ("/admin","/winners"):
            return send("200 OK",admin_page if route == "/admin" else winners_page,"text/html; charset=utf-8")

        try:
            with closing(connect(db_path)) as db, db:
                if method == "GET" and route == "/api/state":
                    db.execute("BEGIN")
                    return jsonify(snapshot(db))
                if method == "GET" and route == "/api/winners":
                    db.execute("BEGIN")
                    draw = snapshot(db)
                    winners = [
                        {field:winner[field] for field in ("name","dept","campus","prizeName","at")}
                        for winner in draw["winners"]
                    ]
                    prizes = [{"name":prize["name"],"remaining":1} for prize in remaining_awards(draw)]
                    return jsonify({"winners":winners,"prizes":prizes})
                action = route.removeprefix("/api/")
                if method != "POST" or route != "/api/" + action or action not in ("staff","prizes","shortlist","prize","winner","reset"):
                    return send("404 Not Found","Page not found.")
                if environ.get("HTTP_X_KINGS_DRAW") != "1" or environ.get("CONTENT_TYPE","").split(";")[0] != "application/json":
                    raise DrawError("Send the request from the KINGS admin page.", "403 Forbidden")
                try:
                    length = int(environ.get("CONTENT_LENGTH") or "0")
                    if not 0 < length <= 10_000_000:
                        raise ValueError()
                    data = json.loads(environ["wsgi.input"].read(length))
                    if not isinstance(data,dict):
                        raise ValueError()
                except (ValueError,UnicodeError) as exc:
                    raise DrawError("Invalid or oversized JSON request.") from exc
                if action == "reset":
                    password = data.get("password")
                    if (not isinstance(password, str) or len(password) > 256
                            or not hmac.compare_digest(password.encode("utf-8", errors="surrogatepass"), admin_password.encode())):
                        raise DrawError("The admin password was incorrect.", "403 Forbidden")
                changed = update(db,action,data)
            return jsonify(changed)
        except DrawError as error:
            reply = {"error":str(error)}
            if error.state is not None:
                reply["state"] = error.state
            return jsonify(reply,error.status)
        except sqlite3.OperationalError:
            return jsonify({"error":"The database is temporarily unavailable. Please retry."},"503 Service Unavailable")
        except sqlite3.IntegrityError:
            return jsonify({"error":"That award or record has already been saved. Refresh to check the current draw."},"409 Conflict")

    return application


def from_environment():
    return create_application(
        os.environ.get("KINGS_DB", "/var/lib/kings-lucky-draw/draw.sqlite3"),
        os.environ["KINGS_ADMIN_PASSWORD"],
        os.environ.get("KINGS_VIEWER_PASSWORD"),
        os.environ.get("KINGS_ADMIN_USER","admin"),
        os.environ.get("KINGS_VIEWER_USER","viewer"),
    )


if __name__ == "__main__":
    from wsgiref.simple_server import make_server

    with make_server("127.0.0.1",8000,from_environment()) as server:
        print("KINGS Lucky Draw test server at http://127.0.0.1:8000/admin",flush=True)
        server.serve_forever()
