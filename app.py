"""KINGS Lucky Draw. Serve the WSGI application behind HTTPS."""
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS draw (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL,
    pending TEXT
);
INSERT OR IGNORE INTO draw VALUES (1, 0, NULL);
CREATE TABLE IF NOT EXISTS operators (
    username TEXT PRIMARY KEY,
    salt BLOB NOT NULL,
    password_hash BLOB NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    role TEXT NOT NULL,
    expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (
    key TEXT PRIMARY KEY,
    window INTEGER NOT NULL,
    attempts INTEGER NOT NULL
);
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
SESSION_COOKIE = "__Host-kings_session"
LAN_SESSION_COOKIE = "kings_lan_session"
SESSION_LIFETIME = 12 * 60 * 60
LAN_SESSION_LIFETIME = 8 * 60 * 60
LOGIN_WINDOW = 15 * 60
OPERATOR_NAME = re.compile(r"[a-z0-9._-]{3,48}")
LAN_NETWORKS = tuple(ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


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


def encode_password(value):
    return value.encode("utf-8", errors="surrogatepass")


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", encode_password(password), salt, 600_000)


def is_lan_ip(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return False
    return any(address in network for network in LAN_NETWORKS)


def token_digest(token, lan):
    value = ("lan:" if lan else "") + token
    return hashlib.sha256(value.encode()).hexdigest()


def session_hash(raw, lan):
    cookie = SimpleCookie()
    try:
        cookie.load(raw)
    except CookieError:
        return None
    token = cookie.get(LAN_SESSION_COOKIE if lan else SESSION_COOKIE)
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token.value):
        return None
    return token_digest(token.value, lan)


def session_cookie(token, age, lan):
    name = LAN_SESSION_COOKIE if lan else SESSION_COOKIE
    secure = "" if lan else "; Secure"
    return ("Set-Cookie", f"{name}={token}; Path=/; Max-Age={age}{secure}; HttpOnly; SameSite=Strict")


def limit_login(db, username, address, now):
    window = now // LOGIN_WINDOW
    db.execute("BEGIN IMMEDIATE")
    db.execute("DELETE FROM login_attempts WHERE window < ?", (window,))
    keys = ((f"client:{address[:64]}", 60), (f"user:{username}", 8))
    for key, limit in keys:
        row = db.execute("SELECT attempts FROM login_attempts WHERE key=?", (key,)).fetchone()
        if row and row["attempts"] >= limit:
            raise DrawError("Too many sign-in attempts. Try again in a few minutes.", "429 Too Many Requests")
    db.executemany("""INSERT INTO login_attempts VALUES (?,?,1)
                      ON CONFLICT(key) DO UPDATE SET attempts=attempts+1""",
                   [(key, window) for key, _ in keys])
    db.commit()


def manage_operators(db, data, admin_user):
    username = data.get("username")
    if not isinstance(username, str) or not OPERATOR_NAME.fullmatch(username.strip().lower()):
        raise DrawError("Use 3 to 48 letters, numbers, dots, underscores or hyphens for the username.")
    username = username.strip().lower()
    if username == admin_user.casefold():
        raise DrawError("That username is reserved for the administrator.", "409 Conflict")
    action = data.get("action")
    if action == "create":
        password = data.get("password")
        if not isinstance(password, str) or not 16 <= len(password) <= 256:
            raise DrawError("Use a password of 16 to 256 characters.")
        salt = secrets.token_bytes(16)
        created = db.execute("INSERT OR IGNORE INTO operators (username,salt,password_hash) VALUES (?,?,?)",
                             (username, salt, password_hash(password, salt)))
        if not created.rowcount:
            raise DrawError("That username already exists.", "409 Conflict")
    elif action in ("disable", "enable"):
        updated = db.execute("UPDATE operators SET enabled=? WHERE username=?", (action == "enable", username))
        if not updated.rowcount:
            raise DrawError("That operator account does not exist.", "404 Not Found")
        if action == "disable":
            db.execute("DELETE FROM sessions WHERE role='operator' AND username=?", (username,))
    else:
        raise DrawError("Choose an account action.")


def create_application(db_path, admin_password, admin_user="admin", lan_http_host=""):
    if not admin_password or len(admin_password) < 16 or not admin_user or ":" in admin_user:
        raise ValueError("Set a valid admin user and password.")
    admin_secret = encode_password(admin_password)
    if lan_http_host:
        address, _, port = lan_http_host.partition(":")
        if not is_lan_ip(address) or not re.fullmatch(r"[1-9][0-9]{0,4}", port) or int(port) > 65535:
            raise ValueError("KINGS_LAN_HTTP_HOST must be a private IPv4 address and port.")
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
    login_page = (ROOT / "login.html").read_bytes()
    lan_login_page = login_page.replace(b'data-lan-http=""',b'data-lan-http="enabled"')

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

        def jsonify(data, status="200 OK", headers=()):
            return send(status,json.dumps(data,ensure_ascii=False),"application/json; charset=utf-8",headers)

        def json_input(limit):
            if environ.get("HTTP_X_KINGS_DRAW") != "1" or environ.get("CONTENT_TYPE","").split(";")[0] != "application/json":
                raise DrawError("Send the request from the KINGS Lucky Draw page.", "403 Forbidden")
            try:
                length = int(environ.get("CONTENT_LENGTH") or "0")
                if not 0 < length <= limit:
                    raise ValueError()
                data = json.loads(environ["wsgi.input"].read(length))
                if not isinstance(data,dict):
                    raise ValueError()
                return data
            except (ValueError,UnicodeError) as exc:
                raise DrawError("Invalid or oversized JSON request.") from exc

        method = environ["REQUEST_METHOD"]
        route = environ.get("PATH_INFO","")
        lan = bool(lan_http_host and environ.get("HTTP_HOST") == lan_http_host
                   and environ.get("wsgi.url_scheme") == "http"
                   and not environ.get("HTTP_X_FORWARDED_PROTO")
                   and is_lan_ip(environ.get("REMOTE_ADDR","")))
        if route == "/":
            return send("302 Found","",headers=[("Location","/winners")])
        if method == "GET" and route in ("/login", "/winners"):
            page = (lan_login_page if lan else login_page) if route == "/login" else winners_page
            return send("200 OK",page,"text/html; charset=utf-8",
                        headers=[("X-Robots-Tag","noindex")])

        try:
            with closing(connect(db_path)) as db, db:
                if method == "GET" and route == "/api/winners":
                    db.execute("BEGIN")
                    winners = rows(db, """SELECT s.name, p.name AS prizeName
                                          FROM winners w JOIN staff s ON s.id=w.staff_id
                                          JOIN prizes p ON p.id=w.prize_id ORDER BY w.draw_no""")
                    draw = {"winners":winners, "prizes":rows(db, "SELECT name FROM prizes ORDER BY position")}
                    prizes = [{"name":prize["name"],"remaining":1} for prize in remaining_awards(draw)]
                    return jsonify({"winners":winners,"prizes":prizes},headers=[("X-Robots-Tag","noindex")])
                now = int(time.time())
                token_hash = session_hash(environ.get("HTTP_COOKIE",""), lan)
                if method == "POST" and route == "/api/login":
                    data = json_input(4096)
                    username, password = data.get("username"), data.get("password")
                    if (not isinstance(username, str) or not 1 <= len(username.strip()) <= 128
                            or not isinstance(password, str) or not 1 <= len(password) <= 256):
                        raise DrawError("Enter your username and password.")
                    username = username.strip().casefold()
                    limit_login(db, username, environ.get("REMOTE_ADDR",""), now)
                    operator = db.execute("SELECT * FROM operators WHERE username=?", (username,)).fetchone()
                    salt = operator["salt"] if operator else bytes(16)
                    digest = password_hash(password, salt)
                    role = None
                    if username == admin_user.casefold() and hmac.compare_digest(encode_password(password), admin_secret):
                        role = "admin"
                    elif operator and operator["enabled"] and hmac.compare_digest(digest, operator["password_hash"]):
                        role = "operator"
                    if not role:
                        raise DrawError("Incorrect username or password.", "401 Unauthorized")
                    token = secrets.token_urlsafe(32)
                    lifetime = LAN_SESSION_LIFETIME if lan else SESSION_LIFETIME
                    db.execute("DELETE FROM sessions WHERE expires<=? OR token_hash=?", (now, token_hash))
                    db.execute("INSERT INTO sessions VALUES (?,?,?,?)",
                               (token_digest(token,lan), username, role, now+lifetime))
                    return jsonify({"ok":True},headers=[session_cookie(token,lifetime,lan)])

                account = db.execute("""SELECT username,role FROM sessions s WHERE token_hash=? AND expires>?
                    AND ((role='admin' AND username=?) OR
                         (role='operator' AND EXISTS(SELECT 1 FROM operators o WHERE o.username=s.username AND o.enabled)))""",
                                     (token_hash, now, admin_user.casefold())).fetchone()
                if method == "GET" and route == "/admin":
                    if not account:
                        return send("303 See Other","",headers=[("Location","/login")])
                    page = admin_page.replace(b"const accountRole = 'offline';", f"const accountRole = '{account['role']}';".encode())
                    return send("200 OK",page,"text/html; charset=utf-8")
                if not account:
                    raise DrawError("Sign in to KINGS Lucky Draw.", "401 Unauthorized")
                if method == "GET" and route == "/api/state":
                    db.execute("BEGIN")
                    return jsonify(snapshot(db))
                if method == "POST" and route == "/api/logout":
                    json_input(4096)
                    db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))
                    return jsonify({"ok":True},headers=[session_cookie("",0,lan)])
                if route == "/api/users" and method in ("GET","POST"):
                    if account["role"] != "admin":
                        raise DrawError("An administrator account is required.", "403 Forbidden")
                    if method == "POST":
                        manage_operators(db,json_input(8192),admin_user)
                    return jsonify({"users":rows(db,"SELECT username,enabled FROM operators ORDER BY username")})
                action = route.removeprefix("/api/")
                if method != "POST" or route != "/api/" + action or action not in ("staff","prizes","shortlist","prize","winner","reset"):
                    return send("404 Not Found","Page not found.")
                data = json_input(4096 if action == "reset" else 10_000_000)
                if action == "reset":
                    if account["role"] != "admin":
                        raise DrawError("An administrator account is required.", "403 Forbidden")
                    password = data.get("password")
                    if (not isinstance(password, str) or len(password) > 256
                            or not hmac.compare_digest(encode_password(password), admin_secret)):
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
        os.environ.get("KINGS_ADMIN_USER","admin"),
        os.environ.get("KINGS_LAN_HTTP_HOST",""),
    )


if __name__ == "__main__":
    from wsgiref.simple_server import make_server

    with make_server("127.0.0.1",8000,from_environment()) as server:
        print("KINGS Lucky Draw test server at http://127.0.0.1:8000/admin",flush=True)
        server.serve_forever()
