"""Versioned deck catalog and stable-card reads, scoped to one authenticated library."""

import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path

seed_lock = threading.Lock()
MAX_EXPANDED = 6 * 1024**3


class ContentError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def connection(path):
    db = sqlite3.connect(path, timeout=30)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    return db


def seed(folder, library, base, budget):
    dest = folder / "content.sqlite"
    # Serving a ready catalog must never queue behind an unrelated media upload.
    if dest.is_file():
        with closing(connection(dest)) as db:
            if db.execute("SELECT base FROM version").fetchone() == (base,):
                return dest
    with seed_lock:
        if dest.is_file():
            with closing(connection(dest)) as db:
                if db.execute("SELECT base FROM version").fetchone() == (base,):
                    return dest
        if not base or not re.fullmatch("[0-9a-f]{64}", base):
            raise ContentError(409, "Publish the source Mac first.")
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            stage = Path(tmp) / "content.sqlite"
            used = sum(
                p.stat().st_size for p in folder.parent.rglob("*") if p.is_file()
            )
            limit = min(
                MAX_EXPANDED,
                budget - used - 128 * 1024**2,
                shutil.disk_usage(folder).free - 512 * 1024**2,
            )
            with gzip.open(folder / base, "rb") as src, stage.open("wb") as dst:
                while block := src.read(1024 * 1024):
                    if dst.tell() + len(block) > limit:
                        raise ContentError(
                            507, "Insufficient space for the mobile catalog."
                        )
                    dst.write(block)
            with closing(connection(stage)) as db, db:
                if db.execute("SELECT id FROM deck").fetchone() != (library,):
                    raise ContentError(409, "Library identity mismatch.")
                db.executescript("""
                    CREATE TABLE version(base TEXT, seq INTEGER);
                    CREATE TABLE card_keys(id INTEGER PRIMARY KEY, pos INTEGER UNIQUE, ver INTEGER);
                    INSERT INTO card_keys SELECT card,min(position),0 FROM members GROUP BY card;
                    CREATE TABLE scopes(id INTEGER PRIMARY KEY, ver INTEGER);
                    INSERT INTO scopes SELECT id,0 FROM decks;
                    CREATE TABLE asset_versions(name TEXT PRIMARY KEY, ver INTEGER);
                    CREATE TABLE history(seq INTEGER PRIMARY KEY, digest TEXT UNIQUE, native BLOB);
                    CREATE INDEX members_by_card ON members(card,deck);
                """)
                db.execute("INSERT INTO version VALUES(?,0)", (base,))
            os.replace(stage, dest)
    return dest


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode()


def send(h, raw, mime, *, compressed=False):
    h.send_response(200)
    h.send_header("Content-Type", mime)
    h.send_header("Cache-Control", "private, no-store")
    if compressed:
        h.send_header("Content-Encoding", "gzip")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    h.wfile.write(raw)


def valid_int(value):
    return type(value) is int and 0 < value < 2**63


def card_rows(db, ids):
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    return db.execute(
        f"""SELECT k.id,k.ver,c.ordinal,c.question,c.answer FROM card_keys k
                          JOIN cards c ON c.position=k.pos WHERE k.id IN ({marks})""",
        ids,
    ).fetchall()


def index(db, library, seq, since, clock, cursor):
    if since < 0 or cursor < 0:
        changed = "SELECT id FROM scopes"
        args = ()
    else:
        changed = """SELECT id FROM scopes WHERE ver>? UNION SELECT DISTINCT m.deck
                     FROM progress.states s JOIN members m ON m.card=s.card WHERE s.library=? AND s.rev>?"""
        args = (since, library, cursor)
    rows = db.execute(
        f"""WITH changed(id) AS ({changed})
        SELECT d.id,d.name,v.ver,count(m.card),count(*) FILTER(WHERE s.stage=1),count(*) FILTER(WHERE s.stage=2)
        FROM changed JOIN decks d ON d.id=changed.id JOIN scopes v ON v.id=d.id
        LEFT JOIN members m ON m.deck=d.id LEFT JOIN progress.states s ON s.card=m.card AND s.library=?
        GROUP BY d.id""",
        (*args, library),
    ).fetchall()
    deleted = [
        r[0]
        for r in db.execute(
            "SELECT id FROM scopes WHERE ver>? AND id NOT IN(SELECT id FROM decks)",
            (since,),
        )
    ]
    assets = [
        r[0]
        for r in db.execute("SELECT name FROM asset_versions WHERE ver>?", (since,))
    ]
    return dict(seq=seq, clock=clock, decks=rows, deleted=deleted, assets=assets)


def apply(db, body, seq):
    # All edits, removed objects and the native change set share one commit.
    new = seq + 1
    for cid in body["dropCards"]:
        db.execute(
            "DELETE FROM cards WHERE position=(SELECT pos FROM card_keys WHERE id=?)",
            (cid,),
        )
        db.execute("DELETE FROM card_keys WHERE id=?", (cid,))
    for cid, ordinal, q, a in body["cards"]:
        row = db.execute("SELECT pos FROM card_keys WHERE id=?", (cid,)).fetchone()
        pos = (
            row[0]
            if row
            else db.execute(
                "SELECT coalesce(max(position),-1)+1 FROM cards"
            ).fetchone()[0]
        )
        db.execute("INSERT OR REPLACE INTO cards VALUES(?,?,?,?)", (pos, ordinal, q, a))
        db.execute("INSERT OR REPLACE INTO card_keys VALUES(?,?,?)", (cid, pos, new))
        db.execute(
            "UPDATE scopes SET ver=? WHERE id IN(SELECT deck FROM members WHERE card=?)",
            (new, cid),
        )
    for did in body["dropDecks"]:
        db.execute("DELETE FROM decks WHERE id=?", (did,))
        db.execute("DELETE FROM members WHERE deck=?", (did,))
        db.execute("INSERT OR REPLACE INTO scopes VALUES(?,?)", (did, new))
    for did, name, ids in body["decks"]:
        db.execute("INSERT OR REPLACE INTO decks VALUES(?,?)", (did, name))
        db.execute("DELETE FROM members WHERE deck=?", (did,))
        db.executemany(
            "INSERT INTO members VALUES(?,?,?)",
            ((did, i, cid) for i, cid in enumerate(ids)),
        )
        db.execute("INSERT OR REPLACE INTO scopes VALUES(?,?)", (did, new))
    for name, digest in body["media"]:
        db.execute("INSERT OR REPLACE INTO asset_versions VALUES(?,?)", (name, new))
        db.execute("DELETE FROM media WHERE name=?", (name,))
    return new


def serve(h, authdb, root, library, owner, budget):
    path = h.path
    if not path.startswith("/v2/"):
        return False
    if h.command not in ("POST", "PUT"):
        raise ContentError(405, "Use a signed-in sync client.")
    base, clock = authdb.execute(
        "SELECT package,clock FROM libraries WHERE id=?", (library,)
    ).fetchone()
    if not base:
        if path == "/v2/index":
            send(
                h,
                encode(
                    dict(seq=0, clock=clock, decks=[], deleted=[], assets=[], base="")
                ),
                "application/json",
            )
            return True
        raise ContentError(409, "Publish the source Mac first.")
    folder = root / library
    dbfile = seed(folder, library, base, budget)
    blobs = folder / "objects"
    if path.startswith("/v2/blob/") and h.command == "PUT" and owner:
        return store_blob(h, root, blobs, budget)
    with closing(connection(dbfile)) as db:
        db.execute("ATTACH DATABASE ? AS progress", (str(root / "sync.sqlite"),))
        if path == "/v2/commit" and owner:
            raw = h.rfile.read(h.length(24 * 1024**2))
            try:
                with seed_lock:
                    seq = commit(db, root, blobs, base, raw, budget)
                h.reply({"seq": seq})
                return True
            except (
                ValueError,
                KeyError,
                TypeError,
                EOFError,
                gzip.BadGzipFile,
                sqlite3.IntegrityError,
            ):
                raise ContentError(400, "Invalid change set.") from None
        if h.command != "POST":
            raise ContentError(404, "Unknown operation.")
        body = h.body()
        db.execute("BEGIN")
        seq = db.execute("SELECT seq FROM version").fetchone()[0]
        if path == "/v2/head":
            result = dict(seq=seq, base=base)
        elif path == "/v2/object" and owner:
            digest = body.get("hash", "")
            if (
                not re.fullmatch("[0-9a-f]{64}", digest)
                or not (blobs / digest).is_file()
            ):
                raise ContentError(404, "Missing object.")
            with (blobs / digest).open("rb") as f:
                h.send_response(200)
                h.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                h.end_headers()
                shutil.copyfileobj(f, h.wfile)
            return True
        elif path == "/v2/index":
            since = body.get("seq", -1) if body.get("base") == base else -1
            cursor = body.get("clock", -1)
            clock = db.execute(
                "SELECT clock FROM progress.libraries WHERE id=?", (library,)
            ).fetchone()[0]
            result = index(db, library, seq, since, clock, cursor)
            result["base"] = base
        elif path == "/v2/open":
            did = body.get("deck")
            scope = db.execute(
                "SELECT v.ver FROM scopes v JOIN decks d ON d.id=v.id WHERE v.id=?",
                (did,),
            ).fetchone()
            if not scope:
                raise ContentError(404, "Deck removed.")
            members = db.execute(
                """SELECT m.card,k.ver FROM members m JOIN card_keys k ON k.id=m.card
                                  WHERE m.deck=? ORDER BY m.position""",
                (did,),
            ).fetchall()
            first = db.execute(
                """SELECT m.card FROM members m LEFT JOIN progress.states s ON s.library=? AND s.card=m.card
                WHERE m.deck=? AND coalesce(s.stage,0)<2 ORDER BY coalesce(s.round,1),m.position LIMIT 12""",
                (library, did),
            ).fetchall()
            result = dict(
                base=base,
                seq=seq,
                version=scope[0],
                members=members,
                states=db.execute(
                    "SELECT s.card,s.epoch,s.stage,s.round FROM members m JOIN progress.states s ON s.card=m.card AND s.library=? WHERE m.deck=?",
                    (library, did),
                ).fetchall(),
                cards=card_rows(db, [r[0] for r in first]),
            )
        elif path == "/v2/cards":
            ids = body.get("ids")
            if (
                not isinstance(ids, list)
                or len(ids) > 32
                or not all(valid_int(i) for i in ids)
            ):
                raise ContentError(400, "Invalid cards.")
            result = dict(base=base, seq=seq, cards=card_rows(db, ids))
        elif path == "/v2/media":
            row = None
            if (
                seq
                and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='asset_objects'"
                ).fetchone()
            ):
                row = db.execute(
                    "SELECT hash FROM asset_objects WHERE name=?", (body.get("name"),)
                ).fetchone()
            if row and row[0]:
                with (blobs / row[0]).open("rb") as f:
                    h.send_response(200)
                    h.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                    h.send_header("Cache-Control", "private,no-store")
                    h.end_headers()
                    shutil.copyfileobj(f, h.wfile)
                return True
            item = db.execute(
                "SELECT data FROM media WHERE name=?", (body.get("name"),)
            ).fetchone()
            if not item:
                raise ContentError(404, "Missing media.")
            send(h, item[0], "application/octet-stream")
            return True
        elif path == "/v2/native" and owner:
            if "part" in body:
                row = db.execute(
                    "SELECT data FROM history_parts WHERE seq=? AND part=?",
                    (body.get("seq"), body["part"]),
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT native FROM history WHERE seq=?", (body.get("seq"),)
                ).fetchone()
            if not row:
                raise ContentError(404, "Revision unavailable.")
            send(h, row[0], "application/json", compressed=True)
            return True
        elif path == "/v2/assets":
            result = dict(
                names=[
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM media UNION SELECT name FROM asset_versions"
                    )
                ]
            )
        else:
            raise ContentError(404, "Unknown operation.")
        send(
            h,
            gzip.compress(encode(result), compresslevel=3, mtime=0),
            "application/json",
            compressed=True,
        )
    return True


def store_blob(h, root, blobs, budget):
    path = h.path
    digest = path.rsplit("/", 1)[-1]
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ContentError(400, "Invalid object digest.")
    size = h.length(512 * 1024**2)
    blobs.mkdir(exist_ok=True)
    with seed_lock:
        if (
            sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) + size
            > budget
        ):
            raise ContentError(507, "Library storage is full.")
        with tempfile.TemporaryDirectory(dir=blobs) as tmp:
            dest = Path(tmp) / "blob"
            sha = hashlib.sha256()
            with dest.open("wb") as stream:
                while size:
                    part = h.rfile.read(min(256 * 1024, size))
                    if not part:
                        raise ContentError(400, "Incomplete object.")
                    sha.update(part)
                    stream.write(part)
                    size -= len(part)
            if sha.hexdigest() != digest:
                raise ContentError(400, "Object digest mismatch.")
            os.replace(dest, blobs / digest)
    h.reply({"stored": True})
    return True


def read_section(stream):
    with gzip.GzipFile(fileobj=stream) as zipped:
        payload = zipped.read(32 * 1024**2 + 1)
    if len(payload) > 32 * 1024**2:
        raise ContentError(413, "Change section too large.")
    return json.loads(payload), len(payload)


def commit(db, root, blobs, base, raw, budget):
    import io

    digest = hashlib.sha256(raw).hexdigest()
    header, header_size = read_section(io.BytesIO(raw))
    parts = header.get("parts", [])
    if not isinstance(parts, list) or len(parts) > 65536:
        raise ContentError(400, "Invalid change sections.")
    used = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    with db:
        db.execute("BEGIN IMMEDIATE")
        seq = db.execute("SELECT seq FROM version").fetchone()[0]
        previous = db.execute(
            "SELECT seq FROM history WHERE digest=?", (digest,)
        ).fetchone()
        if previous:
            return previous[0]
        if header["seq"] != seq or header["base"] != base:
            raise ContentError(409, "Another Mac published changes. Sync again.")
        db.execute(
            "CREATE TABLE IF NOT EXISTS asset_objects(name TEXT PRIMARY KEY,hash TEXT)"
        )
        db.execute(
            "CREATE TABLE IF NOT EXISTS history_parts(seq INTEGER,part INTEGER,data BLOB,PRIMARY KEY(seq,part))"
        )
        for i, part in enumerate(parts or [None]):
            if part is None:
                if parts:
                    raise ContentError(400, "Invalid section.")
                section, size = header, header_size
            else:
                if (
                    not re.fullmatch("[0-9a-f]{64}", part)
                    or not (blobs / part).is_file()
                ):
                    raise ContentError(409, "Missing change section.")
                with (blobs / part).open("rb") as file:
                    section, size = read_section(file)
            used += size * 2
            if used > budget:
                raise ContentError(507, "Library storage is full.")
            for name, sha in section["media"]:
                if sha and (
                    not re.fullmatch("[0-9a-f]{64}", sha) or not (blobs / sha).is_file()
                ):
                    raise ContentError(409, "Missing media object.")
            apply(db, section, seq)
            db.executemany(
                "INSERT OR REPLACE INTO asset_objects VALUES(?,?)", section["media"]
            )
            native = gzip.compress(
                encode(dict(rows=section["native"], media=section["media"])), mtime=0
            )
            if parts:
                db.execute(
                    "INSERT INTO history_parts VALUES(?,?,?)", (seq + 1, i, native)
                )
        if parts:
            native = gzip.compress(encode({"parts": len(parts)}), mtime=0)
        db.execute("INSERT INTO history VALUES(?,?,?)", (seq + 1, digest, native))
        db.execute("UPDATE version SET seq=?", (seq + 1,))
    return seq + 1
