"""Browser sign-in with Google and proof-of-possession handoff to native apps."""

import base64
import hashlib
import html
import json
import os
import re
import secrets
import time
import uuid
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
IOS_CALLBACK = "com.ahmedelamin.donkie:/google"
COOKIE = "__Host-donkie-login"
SECRET = Path(os.environ.get("DONKIE_GOOGLE_CONFIG", "/run/donkie/google.json"))


class LoginError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS accounts(subject TEXT PRIMARY KEY, email TEXT NOT NULL,
            library TEXT UNIQUE NOT NULL REFERENCES libraries(id));
        CREATE TABLE IF NOT EXISTS reserved_accounts(email TEXT PRIMARY KEY,
            library TEXT UNIQUE NOT NULL REFERENCES libraries(id));
        CREATE TABLE IF NOT EXISTS logins(state TEXT PRIMARY KEY, browser TEXT NOT NULL,
            challenge TEXT NOT NULL, callback TEXT NOT NULL, client_state TEXT NOT NULL,
            google_verifier TEXT NOT NULL, expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS grants(hash TEXT PRIMARY KEY, challenge TEXT NOT NULL,
            platform TEXT NOT NULL, subject TEXT NOT NULL REFERENCES accounts(subject), expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY REFERENCES devices(hash) ON DELETE CASCADE,
            subject TEXT NOT NULL REFERENCES accounts(subject), expires INTEGER NOT NULL);
    """)


def hash_text(value):
    return hashlib.sha256(value.encode()).hexdigest()


def challenge(value):
    return (
        base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest())
        .decode()
        .rstrip("=")
    )


def config():
    if not SECRET.is_file():
        raise LoginError(503, "Google sign-in is not configured.")
    return json.loads(SECRET.read_text())["web"]


def callback_allowed(value):
    if value == IOS_CALLBACK:
        return True
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/donkie/callback", value)
    return bool(match and 1024 <= int(match[1]) <= 65535)


def field(data, name, pattern):
    value = data.get(name)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise LoginError(400, "Invalid sign-in request.")
    return value


def begin(db, query):
    conf = config()
    callback = query.get("callback", "")
    if not callback_allowed(callback):
        raise LoginError(400, "Invalid application callback.")
    proof = field(query, "challenge", r"[A-Za-z0-9_-]{43}")
    client_state = field(query, "state", r"[A-Za-z0-9_-]{32,96}")
    state, browser, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    with db:
        db.execute("DELETE FROM logins WHERE expires<=?", (time.time(),))
        db.execute("DELETE FROM grants WHERE expires<=?", (time.time(),))
        if db.execute("SELECT count(*) FROM logins").fetchone()[0] >= 2048:
            raise LoginError(429, "Too many pending sign-ins. Try again later.")
        db.execute(
            "INSERT INTO logins VALUES(?,?,?,?,?,?,?)",
            (
                hash_text(state),
                hash_text(browser),
                proof,
                callback,
                client_state,
                verifier,
                time.time() + 600,
            ),
        )
    params = dict(
        client_id=conf["client_id"],
        redirect_uri=conf["redirect_uris"][0],
        response_type="code",
        scope="openid email",
        state=state,
        prompt="select_account",
        code_challenge=challenge(verifier),
        code_challenge_method="S256",
    )
    return AUTHORIZE + "?" + urlencode(params), browser


def google_identity(code, verifier):
    conf = config()
    body = urlencode(
        dict(
            client_id=conf["client_id"],
            client_secret=conf["client_secret"],
            redirect_uri=conf["redirect_uris"][0],
            code=code,
            code_verifier=verifier,
            grant_type="authorization_code",
        )
    ).encode()
    # The access token is obtained directly from Google's TLS token endpoint for
    # this confidential client. Only Google's userinfo response supplies identity.
    try:
        with urlopen(Request(TOKEN, data=body), timeout=15) as response:
            token = json.load(response)["access_token"]
        with urlopen(
            Request(USERINFO, headers={"Authorization": "Bearer " + token}), timeout=15
        ) as response:
            identity = json.load(response)
    except (URLError, ValueError, KeyError) as exc:
        raise LoginError(401, "Google sign-in failed. Start again in donkie.") from exc
    if identity.get("email_verified") is not True:
        raise LoginError(403, "Sign in with a verified Google account.")
    return field(identity, "sub", r"[A-Za-z0-9_-]{1,255}"), field(
        identity, "email", r"[^\s@]{1,64}@[^\s@]{1,255}"
    ).lower()


def finish(db, query, cookies):
    state = field(query, "state", r"[A-Za-z0-9_-]{43}")
    cookie = SimpleCookie()
    cookie.load(cookies)
    browser = cookie.get(COOKIE)
    with db:
        row = db.execute(
            "DELETE FROM logins WHERE state=? AND browser=? AND expires>? RETURNING challenge,callback,client_state,google_verifier",
            (
                hash_text(state),
                hash_text(browser.value if browser else ""),
                time.time(),
            ),
        ).fetchone()
    if not row:
        raise LoginError(
            403,
            "This sign-in expired or belongs to a different browser. Start again in donkie.",
        )
    proof, callback, client_state, verifier = row
    if query.get("error"):
        return (
            callback + "?" + urlencode(dict(state=client_state, error="access_denied"))
        )
    code = field(query, "code", r"[^\s]{1,4096}")
    subject, email = google_identity(code, verifier)
    grant = secrets.token_urlsafe(32)
    with db:
        db.execute("BEGIN IMMEDIATE")
        account = db.execute(
            "SELECT library FROM accounts WHERE subject=?", (subject,)
        ).fetchone()
        if not account:
            reserved = db.execute(
                "DELETE FROM reserved_accounts WHERE email=? RETURNING library",
                (email,),
            ).fetchone()
            library = reserved[0] if reserved else str(uuid.uuid4())
            if not reserved:
                db.execute("INSERT INTO libraries(id) VALUES(?)", (library,))
            db.execute("INSERT INTO accounts VALUES(?,?,?)", (subject, email, library))
        else:
            db.execute("UPDATE accounts SET email=? WHERE subject=?", (email, subject))
        db.execute(
            "INSERT INTO grants VALUES(?,?,?,?,?)",
            (
                hash_text(grant),
                proof,
                "ios" if callback == IOS_CALLBACK else "mac",
                subject,
                time.time() + 90,
            ),
        )
    return callback + "?" + urlencode(dict(code=grant, state=client_state))


def exchange(db, body, issue_device):
    code = field(body, "code", r"[A-Za-z0-9_-]{43}")
    verifier = field(body, "verifier", r"[A-Za-z0-9_-]{43,128}")
    with db:
        db.execute("BEGIN IMMEDIATE")
        result = db.execute(
            "DELETE FROM grants WHERE hash=? AND challenge=? AND expires>? RETURNING subject,platform",
            (hash_text(code), challenge(verifier), time.time()),
        ).fetchone()
        if not result:
            raise LoginError(403, "Sign-in expired. Start again in donkie.")
        subject, platform = result
        email, library = db.execute(
            "SELECT email,library FROM accounts WHERE subject=?", (subject,)
        ).fetchone()
        token = issue_device(db, library, platform == "mac")
        db.execute(
            "INSERT INTO sessions VALUES(?,?,?)",
            (hash_text(token), subject, time.time() + 90 * 86400),
        )
    return dict(library=library, token=token, email=email)


def redirect(handler, url, cookie):
    mobile = url.startswith(IOS_CALLBACK + "?")
    body = (
        (
            f'<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1"><title>donkie</title>'
            f'<main style="font:20px system-ui;max-width:28rem;margin:15vh auto;padding:1rem"><h1>donkie</h1>'
            f'<a href="{html.escape(url, quote=True)}">Return to donkie</a></main>'
        ).encode()
        if mobile
        else b""
    )
    handler.send_response(200 if mobile else 302)
    if mobile:
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        )
    else:
        handler.send_header("Location", url)
    handler.send_header(
        "Set-Cookie",
        f"{COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={600 if cookie else 0}",
    )
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if body:
        handler.wfile.write(body)


def handle(handler, db, issue_device):
    path = urlsplit(handler.path)
    if handler.command == "POST" and path.path == "/v1/auth/exchange":
        handler.reply(exchange(db, handler.body(), issue_device))
        return True
    if handler.command != "GET" or path.path not in (
        "/auth/google/start",
        "/auth/google/callback",
    ):
        return False
    query = {
        k: values[0] for k, values in parse_qs(path.query).items() if len(values) == 1
    }
    if path.path.endswith("/start"):
        url, cookie = begin(db, query)
    else:
        url = finish(db, query, handler.headers.get("Cookie", ""))
        cookie = ""
    redirect(handler, url, cookie)
    return True
