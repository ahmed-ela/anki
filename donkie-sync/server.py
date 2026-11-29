"""Single-user-per-library sync API. Run behind an HTTPS terminator."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import google_login
import incremental
import review_history

ROOT = Path(os.environ.get("DONKIE_DATA", "/data"))
MAX_PACKAGE = 3 * 1024**3
MAX_STORAGE = int(os.environ.get("DONKIE_MAX_STORAGE_BYTES", str(12 * 1024**3)))
PAGE = 1000
upload_lock = threading.Lock()


def db_open():
    db = sqlite3.connect(ROOT / "sync.sqlite", timeout=20)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def initialize():
    ROOT.mkdir(parents=True, exist_ok=True)
    with closing(db_open()) as db, db:
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS libraries(id TEXT PRIMARY KEY, package TEXT, size INTEGER, clock INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS devices(hash TEXT PRIMARY KEY, library TEXT NOT NULL REFERENCES libraries(id), owner INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS pairs(hash TEXT PRIMARY KEY, library TEXT NOT NULL REFERENCES libraries(id), expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS states(library TEXT NOT NULL, card INTEGER NOT NULL, epoch INTEGER NOT NULL, stage INTEGER NOT NULL, round INTEGER NOT NULL, rev INTEGER NOT NULL, PRIMARY KEY(library,card));
        CREATE INDEX IF NOT EXISTS changes ON states(library,rev);
        CREATE TABLE IF NOT EXISTS desktops(library TEXT PRIMARY KEY REFERENCES libraries(id),
            revision TEXT NOT NULL, sha TEXT NOT NULL);
        """)
        google_login.initialize(db)
        review_history.initialize(db)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def device(db, library, owner):
    token = secrets.token_urlsafe(40)
    db.execute("INSERT INTO devices VALUES(?,?,?)", (digest(token), library, owner))
    return token


class Problem(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def reconcile(db, library, body):
    rows = body.get("rows")
    cursor = body.get("cursor")
    if (
        type(cursor) is not int
        or not 0 <= cursor < 2**63
        or not isinstance(rows, list)
        or len(rows) > PAGE
    ):
        raise Problem(400, "Invalid progress page")
    db.execute("BEGIN IMMEDIATE")
    (clock,) = db.execute(
        "SELECT clock FROM libraries WHERE id=?", (library,)
    ).fetchone()
    if cursor > clock:
        raise Problem(409, "Progress cursor belongs to another library")
    history = {}
    protected = {}
    if "historyCursor" in body:
        try:
            history, protected = review_history.exchange(db, library, body)
        except ValueError as exc:
            raise Problem(400, str(exc)) from exc
    # A correction made offline must not erase a newer answer already recorded
    # on another device. Publish the preserved state at a fresh epoch to every client.
    rows = list(rows) + list(protected.values())
    for row in rows:
        if (
            not isinstance(row, list)
            or len(row) != 4
            or any(type(n) is not int for n in row)
        ):
            raise Problem(400, "Invalid card state")
        card, epoch, stage, round_no = row
        if not (
            0 < card < 2**63
            and 0 <= epoch < 2**53
            and 0 <= stage <= 2
            and 1 <= round_no < 2**31
        ):
            raise Problem(400, "Invalid card state")
        old = db.execute(
            "SELECT epoch, stage, round FROM states WHERE library=? AND card=?",
            (library, card),
        ).fetchone()
        if old and old[0] > epoch:
            continue
        if old and old[0] == epoch:
            stage, round_no = max(stage, old[1]), max(round_no, old[2])
        if old == (epoch, stage, round_no):
            continue
        clock += 1
        db.execute(
            "INSERT OR REPLACE INTO states VALUES(?,?,?,?,?,?)",
            (library, card, epoch, stage, round_no, clock),
        )
    db.execute("UPDATE libraries SET clock=? WHERE id=?", (clock, library))
    results = db.execute(
        "SELECT rev,card,epoch,stage,round FROM states WHERE library=? AND rev>? ORDER BY rev LIMIT ?",
        (library, cursor, PAGE),
    ).fetchall()
    next_cursor = results[-1][0] if results else clock
    return {
        **history,
        "rows": [r[1:] for r in results],
        "cursor": next_cursor,
        "more": next_cursor < clock,
    }


class API(BaseHTTPRequestHandler):
    # Never log access credentials, pairing codes or library data.
    def log_message(self, fmt, *args):
        pass

    def reply(self, obj, status=200):
        raw = json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def length(self, maximum):
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise Problem(411, "Content-Length required") from None
        if not 0 <= size <= maximum:
            raise Problem(413, "Request too large")
        return size

    def body(self):
        try:
            obj = json.loads(self.rfile.read(self.length(256 * 1024)))
        except (ValueError, UnicodeError):
            raise Problem(400, "Invalid JSON") from None
        if not isinstance(obj, dict):
            raise Problem(400, "Invalid JSON")
        return obj

    def dispatch(self):
        self.connection.settimeout(90)
        try:
            with closing(db_open()) as db:
                if google_login.handle(self, db, device):
                    return
                if self.command == "GET" and self.path == "/health":
                    self.reply({"ok": True})
                    return
                auth = self.headers.get("Authorization", "")
                ident = (
                    db.execute(
                        """SELECT d.library,d.owner FROM devices d LEFT JOIN sessions s ON s.hash=d.hash
                        WHERE d.hash=? AND (s.expires>unixepoch() OR (s.hash IS NULL AND
                        NOT EXISTS (SELECT 1 FROM accounts WHERE library=d.library)))""",
                        (digest(auth[7:]),),
                    ).fetchone()
                    if auth.startswith("Bearer ")
                    else None
                )
                if not ident:
                    raise Problem(401, "Sign in with Google to sync")
                library, owner = ident
                if incremental.serve(self, db, ROOT, library, owner, MAX_STORAGE):
                    return
                if self.command == "POST" and self.path == "/v1/auth/logout":
                    with db:
                        db.execute(
                            "DELETE FROM devices WHERE hash=?", (digest(auth[7:]),)
                        )
                    self.reply({"signed_out": True})
                    return
                if self.command == "GET" and self.path in (
                    "/v1/catalog",
                    "/v1/package",
                    "/v1/desktop",
                ):
                    if (
                        self.headers.get("X-Donkie-Sync") != "2"
                        and (ROOT / library / "content.sqlite").is_file()
                    ):
                        with closing(
                            incremental.connection(ROOT / library / "content.sqlite")
                        ) as view:
                            if (
                                view.execute("SELECT seq FROM version").fetchone()[0]
                                > 0
                            ):
                                raise Problem(
                                    426, "Update donkie to receive card edits."
                                )
                    sha, size = db.execute(
                        "SELECT package,size FROM libraries WHERE id=?", (library,)
                    ).fetchone()
                    desktop = (
                        db.execute(
                            "SELECT sha,revision FROM desktops WHERE library=?",
                            (library,),
                        ).fetchone()
                        if owner
                        else None
                    )
                    if self.path == "/v1/catalog":
                        self.reply(
                            {
                                "incremental": 2,
                                "library": library,
                                "revision": sha or "",
                                "size": size or 0,
                                "desktop": desktop[0]
                                if desktop and desktop[1] == sha
                                else "",
                                "desktop_base": desktop[0] if desktop else "",
                            }
                        )
                    elif self.path == "/v1/desktop":
                        if not desktop or desktop[1] != sha:
                            raise Problem(404, "Sync the source Mac first.")
                        with (ROOT / library / ("desktop-" + desktop[0])).open(
                            "rb"
                        ) as f:
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Cache-Control", "private, no-store")
                            self.send_header("ETag", '"' + desktop[0] + '"')
                            self.send_header(
                                "Content-Length", str(os.fstat(f.fileno()).st_size)
                            )
                            self.end_headers()
                            shutil.copyfileobj(f, self.wfile, 256 * 1024)
                    elif sha:
                        # Open before sending headers so concurrent uploads always yield one complete version.
                        with (ROOT / library / sha).open("rb") as f:
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Encoding", "gzip")
                            self.send_header("ETag", '"' + sha + '"')
                            self.send_header("Cache-Control", "private, no-store")
                            self.send_header(
                                "Content-Length", str(os.fstat(f.fileno()).st_size)
                            )
                            self.end_headers()
                            shutil.copyfileobj(f, self.wfile, 256 * 1024)
                    else:
                        raise Problem(404, "Sync your Mac first")
                elif self.command == "POST" and self.path == "/v1/progress":
                    with db:
                        result = reconcile(db, library, self.body())
                    content = ROOT / library / "content.sqlite"
                    if self.headers.get("X-Donkie-Sync") == "2" and content.is_file():
                        with closing(incremental.connection(content)) as view:
                            result["content_seq"] = view.execute(
                                "SELECT seq FROM version"
                            ).fetchone()[0]
                    self.reply(result)
                elif (
                    self.command == "PUT"
                    and self.path in ("/v1/package", "/v1/desktop")
                    and owner
                ):
                    self.upload(db, library)
                else:
                    raise Problem(404, "Unknown operation")
        except (Problem, google_login.LoginError, incremental.ContentError) as exc:
            self.reply({"error": str(exc)}, exc.status)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            return
        except (sqlite3.Error, OSError):
            self.reply({"error": "Storage temporarily unavailable"}, 503)

    def upload(self, db, library):
        size = self.length(MAX_PACKAGE)
        sha = self.headers.get("X-Package-SHA256", "")
        if not re.fullmatch("[a-f0-9]{64}", sha):
            raise Problem(400, "Missing package digest")
        with upload_lock:
            folder = ROOT / library
            folder.mkdir(exist_ok=True)
            (old,) = db.execute(
                "SELECT package FROM libraries WHERE id=?", (library,)
            ).fetchone()
            native = self.path == "/v1/desktop"
            previous = db.execute(
                "SELECT sha FROM desktops WHERE library=?", (library,)
            ).fetchone()
            desktop = previous[0] if previous else ""
            if self.headers.get("X-Desktop-Base", "") != desktop and not (
                native and sha == desktop
            ):
                raise Problem(409, "The editable library changed. Sync again.")
            content = folder / "content.sqlite"
            if content.is_file():
                with closing(incremental.connection(content)) as view:
                    if view.execute("SELECT seq FROM version").fetchone()[0] > 0:
                        raise Problem(
                            409, "Update donkie to publish incremental edits."
                        )
            if native and not old:
                raise Problem(409, "Publish the practice library first.")
            if self.headers.get("If-Match") != (old or "") and (native or old != sha):
                raise Problem(409, "Library changed. Sync again.")
            # Local-path volumes can share the host filesystem with other pods.
            # Serialize admission with publication so concurrent uploads share one budget.
            used = sum(p.stat().st_size for p in ROOT.rglob("*") if p.is_file())
            if (
                used + size > MAX_STORAGE
                or shutil.disk_usage(folder).free < size + 512 * 1024**2
            ):
                raise Problem(507, "Insufficient storage")
            with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
                tmp = Path(f.name)
            try:
                hash_ = hashlib.sha256()
                remaining = size
                with tmp.open("wb") as f:
                    while remaining:
                        chunk = self.rfile.read(min(remaining, 256 * 1024))
                        if not chunk:
                            raise Problem(400, "Incomplete upload")
                        f.write(chunk)
                        hash_.update(chunk)
                        remaining -= len(chunk)
                    f.flush()
                    os.fsync(f.fileno())
                if not hmac.compare_digest(hash_.hexdigest(), sha):
                    raise Problem(400, "Corrupt upload")
                filename = "desktop-" + sha if native else sha
                tmp.replace(folder / filename)
                if native:
                    with db:
                        db.execute(
                            "INSERT OR REPLACE INTO desktops VALUES(?,?,?)",
                            (library, old, sha),
                        )
                    for other in folder.glob("desktop-*"):
                        if other.name != filename and re.fullmatch(
                            r"desktop-[0-9a-f]{64}", other.name
                        ):
                            other.unlink(missing_ok=True)
                    self.reply({"revision": sha})
                    return
                with db:
                    db.execute(
                        "UPDATE libraries SET package=?,size=? WHERE id=?",
                        (sha, size, library),
                    )
                # Retain the preceding revision during in-flight reads.
                for other in folder.iterdir():
                    if other.name not in (sha, old) and re.fullmatch(
                        "[a-f0-9]{64}", other.name
                    ):
                        other.unlink(missing_ok=True)
            finally:
                tmp.unlink(missing_ok=True)
        self.reply({"revision": sha})

    do_GET = do_POST = do_PUT = dispatch


if __name__ == "__main__":
    initialize()
    ThreadingHTTPServer(("127.0.0.1", 8787), API).serve_forever()
