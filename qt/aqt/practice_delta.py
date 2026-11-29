# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Compare native Anki records against the last acknowledged collection snapshot."""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from aqt.practice_export import _parents, portable_side
from aqt.practice_sync import put_meta

# All SQL identifiers come from the local supported collection schema.
KEYS = {
    "notes": ("id",),
    "cards": ("id",),
    "decks": ("id",),
    "notetypes": ("id",),
    "fields": ("ntid", "ord"),
    "templates": ("ntid", "ord"),
    "deck_config": ("id",),
    "revlog": ("id",),
    "tags": ("tag",),
    "graves": ("oid", "type"),
}


def api(config, path, data=None, *, output=None, binary=False):
    host = urlsplit(config["server"])
    if host.scheme != "https" or not host.hostname:
        raise ValueError("Sync requires HTTPS.")
    with closing(
        http.client.HTTPSConnection(host.hostname, host.port, timeout=300)
    ) as conn:
        headers = {"Authorization": "Bearer " + config["token"]}
        if isinstance(data, Path):
            headers["Content-Length"] = str(data.stat().st_size)
            with data.open("rb") as stream:
                conn.request(
                    "PUT" if "/blob/" in path else "POST", path, stream, headers
                )
        else:
            conn.request("POST", path, json.dumps(data or {}).encode(), headers)
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError(
                f"Sync returned {res.status}: " + res.read(300).decode(errors="replace")
            )
        if output is not None:
            with output.open("wb") as stream:
                shutil.copyfileobj(res, stream, 256 * 1024)
            return
        raw = res.read()
        if res.getheader("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return raw if binary else json.loads(raw)


def open_db(path):
    db = sqlite3.connect(path)
    db.create_collation(
        "unicase",
        lambda a, b: (a.casefold() > b.casefold()) - (a.casefold() < b.casefold()),
    )
    return db


def snapshot(col, dest):
    dest.unlink(missing_ok=True)
    col.db.all("VACUUM INTO ?", str(dest))


def signature_of(path):
    with closing(open_db(path)) as db:
        return db.execute("SELECT signature,seq,base FROM donkie_baseline").fetchone()


def stamp(db, signature, seq, base):
    db.execute(
        "CREATE TABLE IF NOT EXISTS donkie_baseline(signature TEXT,seq INTEGER,base TEXT)"
    )
    db.execute("DELETE FROM donkie_baseline")
    db.execute("INSERT INTO donkie_baseline VALUES(?,?,?)", (signature, seq, base))


def media_files(col):
    return {
        p.name: (p.stat().st_size, p.stat().st_mtime_ns)
        for p in Path(col.media.dir()).iterdir()
        if p.is_file() and not p.is_symlink()
    }


def add_media_manifest(db, files):
    db.execute(
        "CREATE TABLE donkie_files(name TEXT PRIMARY KEY,size INTEGER,mtime INTEGER)"
    )
    db.executemany(
        "INSERT INTO donkie_files VALUES(?,?,?)", ((n, *v) for n, v in files.items())
    )


def baseline(col, cache, sig, seq, base):
    cache.mkdir(exist_ok=True)
    candidate = cache / "baseline-tmp.sqlite"
    snapshot(col, candidate)
    with closing(open_db(candidate)) as db, db:
        stamp(db, sig, seq, base)
        add_media_manifest(db, media_files(col))
    candidate.replace(cache / "baseline.sqlite")


def portable(row):
    return [
        {"blob": base64.b64encode(x).decode()} if isinstance(x, bytes) else x
        for x in row
    ]


def delta_rows(db):
    out = {}
    for table, keys in KEYS.items():
        cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
        join = " AND ".join(f"n.{k}=o.{k}" for k in keys)
        same = " AND ".join(f"n.{k} IS o.{k}" for k in cols if k not in keys)
        select = ",".join("o." + k for k in keys)
        deleted = db.execute(
            f"SELECT {select} FROM old.{table} o WHERE NOT EXISTS(SELECT 1 FROM main.{table} n WHERE {join})"
        ).fetchall()
        rows = [
            portable(row)
            for row in db.execute(
                f"SELECT n.* FROM main.{table} n WHERE NOT EXISTS(SELECT 1 FROM old.{table} o WHERE {join} AND {same})"
            )
        ]
        if rows or deleted:
            out[table] = dict(cols=cols, rows=rows, drop=deleted)
    return out


def memberships(db, schema):
    names = {
        name.replace("\x1f", "::"): did
        for did, name in db.execute(f"SELECT id,name FROM {schema}.decks")
    }
    lineage = {
        did: {names[p] for p in _parents(name) if p in names}
        for name, did in names.items()
    }
    decks = {did: [name, []] for name, did in names.items()}
    for cid, did, odid in db.execute(
        f"SELECT id,did,odid FROM {schema}.cards WHERE queue>=0 ORDER BY (type=0) DESC,CASE WHEN type=0 THEN due END,id"
    ):
        for scope in lineage.get(did, set()) | lineage.get(odid, set()):
            decks[scope][1].append(cid)
    return decks


def rendered(col, db, rows):
    a = memberships(db, "main")
    b = memberships(db, "old")
    decks = [[did, *item] for did, item in a.items() if b.get(did) != item]
    old_ids = {cid for _, ids in b.values() for cid in ids}
    ids = {cid for _, cs in a.values() for cid in cs}
    changed = ids - old_ids
    for table, op in rows.items():
        entries = op["rows"] + op["drop"]
        keys = {r[0] for r in entries}
        if table == "cards":
            changed.update(keys)
        if table in ("notes", "fields", "templates", "notetypes", "decks"):
            colname = {"notes": "nid", "decks": "did"}.get(table, "mid")
            query = (
                "SELECT c.id,n.mid FROM cards c JOIN notes n ON n.id=c.nid"
                if colname == "mid"
                else f"SELECT id,{colname} FROM cards"
            )
            changed.update(cid for cid, k in db.execute(query) if k in keys)
    cards = []
    for cid in sorted(changed & ids):
        card = col.get_card(cid)
        cards.append(
            [cid, card.ord, portable_side(card, True), portable_side(card, False)]
        )
    return dict(
        cards=cards,
        dropCards=sorted(old_ids - ids),
        decks=decks,
        dropDecks=sorted(b.keys() - a.keys()),
    )


BATCH_BYTES = 4 * 1024**2


def pack_changes(body, objects):
    """Keep common edits to one request and large imports to one atomic revision."""
    keys = ("dropCards", "cards", "dropDecks", "decks", "media")

    def empty():
        return {**{k: [] for k in keys}, "native": {}}

    current = empty()
    size = 0
    parts = []

    def save():
        payload = gzip.compress(
            json.dumps(current, ensure_ascii=False, separators=(",", ":")).encode(),
            compresslevel=3,
            mtime=0,
        )
        digest = hashlib.sha256(payload).hexdigest()
        (objects / digest).write_bytes(payload)
        parts.append(digest)

    def events():
        for key in keys:
            for row in body[key]:
                yield key, None, None, row
        for table, changes in body["native"].items():
            for action in ("drop", "rows"):
                for row in changes[action]:
                    yield "native", table, action, row

    for key, table, action, row in events():
        row_size = len(json.dumps(row, ensure_ascii=False).encode())
        if size and size + row_size > BATCH_BYTES:
            save()
            current = empty()
            size = 0
        size += row_size
        if table:
            block = current["native"].setdefault(
                table, dict(cols=body["native"][table]["cols"], rows=[], drop=[])
            )
            block[action].append(row)
        else:
            current[key].append(row)
    if parts:
        save()
        return dict(base=body["base"], seq=body["seq"], parts=parts)
    return body


def prepare(col, config, cache, sig, seq, base):
    candidate = cache / "candidate.sqlite"
    snapshot(col, candidate)
    files = media_files(col)
    with closing(open_db(candidate)) as db, db:
        db.execute("ATTACH DATABASE ? AS old", (str(cache / "baseline.sqlite"),))
        native = delta_rows(db)
        body = rendered(col, db, native)
        previous = {
            n: (s, t) for n, s, t in db.execute("SELECT * FROM old.donkie_files")
        }
        media = [[n, ""] for n in sorted(previous.keys() - files.keys())]
        objects = cache / "pending-objects"
        objects.mkdir(exist_ok=True)
        for name, stat in files.items():
            if previous.get(name) == stat:
                continue
            source = Path(col.media.dir()) / name
            with (
                tempfile.NamedTemporaryFile(dir=objects, delete=False) as f,
                source.open("rb") as src,
            ):
                sha = hashlib.sha256()
                while block := src.read(256 * 1024):
                    sha.update(block)
                    f.write(block)
            digest = sha.hexdigest()
            Path(f.name).replace(objects / digest)
            media.append([name, digest])
        dirty = bool(native or media or any(body.values()))
        stamp(db, sig, seq + int(dirty), base)
        add_media_manifest(db, files)
        body.update(seq=seq, base=base, native=native, media=media)
    if dirty:
        body = pack_changes(body, objects)
        temp = cache / "new.gz"
        with (
            temp.open("wb") as dst,
            gzip.GzipFile(filename="", fileobj=dst, mode="wb", mtime=0) as gz,
        ):
            for part in json.JSONEncoder(
                ensure_ascii=False, separators=(",", ":")
            ).iterencode(body):
                gz.write(part.encode())
        temp.replace(cache / "pending.gz")
    else:
        candidate.replace(cache / "baseline.sqlite")
    return dirty


def acknowledge(path, signature, seq):
    with closing(sqlite3.connect(path)) as db, db:
        put_meta(db, "signature", signature)
        put_meta(db, "native_seq", str(seq))


def publish(cache, config, path):
    for item in (cache / "pending-objects").iterdir():
        if len(item.name) == 64:
            api(config, "/v2/blob/" + item.name, item)
    answer = api(config, "/v2/commit", cache / "pending.gz")
    candidate = cache / "candidate.sqlite"
    # A crash after replacement can safely replay the identical commit.
    sig, seq, _ = signature_of(
        candidate if candidate.exists() else cache / "baseline.sqlite"
    )
    if seq != answer["seq"]:
        raise ValueError("Unexpected server revision.")
    if candidate.exists():
        candidate.replace(cache / "baseline.sqlite")
    acknowledge(path, sig, seq)
    (cache / "pending.gz").unlink()
    shutil.rmtree(cache / "pending-objects", ignore_errors=True)


def apply_rows(db, native):
    for table, op in native.items():
        if table not in KEYS:
            raise ValueError("Unsupported collection change.")
        columns = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
        if columns != op["cols"]:
            raise ValueError("Collection versions differ.")
        keys = KEYS[table]
        db.executemany(
            f"DELETE FROM {table} WHERE " + " AND ".join(k + "=?" for k in keys),
            op["drop"],
        )
        marks = ",".join("?" for _ in columns)
        db.executemany(
            f"INSERT OR REPLACE INTO {table} VALUES({marks})",
            (
                [
                    base64.b64decode(v["blob"], validate=True)
                    if isinstance(v, dict)
                    else v
                    for v in r
                ]
                for r in op["rows"]
            ),
        )


def apply_revisions(stage, config, first, last):
    media = stage / "collection.media"
    updates = {}
    with closing(open_db(stage / "collection.anki2")) as db, db:
        for seq in range(first, last + 1):
            patch = api(config, "/v2/native", {"seq": seq})
            patches = (
                (
                    api(config, "/v2/native", {"seq": seq, "part": i})
                    for i in range(patch["parts"])
                )
                if "parts" in patch
                else (patch,)
            )
            for section in patches:
                apply_rows(db, section["rows"])
                updates.update(section["media"])
        db.execute(
            "UPDATE col SET mod=max(mod+1,unixepoch()*1000),scm=max(scm+1,unixepoch()*1000)"
        )
        if db.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("The received collection failed validation.")
    for name, digest in updates.items():
        if Path(name).name != name or name in (".", ".."):
            raise ValueError("Invalid media name.")
        target = media / name
        target.unlink(missing_ok=True)
        if digest:
            api(config, "/v2/object", {"hash": digest}, output=target)
            from aqt.practice_cloud import file_hash

            if file_hash(target) != digest:
                raise ValueError("Media download incomplete.")


def stage_delta(col, config, cache, first, last):
    staging = tempfile.TemporaryDirectory(dir=cache)
    stage = Path(staging.name)
    try:
        snapshot(col, stage / "collection.anki2")
        media = stage / "collection.media"
        media.mkdir()
        # Unchanged assets share an inode until the staged tree is installed.
        for source in Path(col.media.dir()).iterdir():
            if source.is_file() and not source.is_symlink():
                os.link(source, media / source.name)
        apply_revisions(stage, config, first, last)
        return staging
    except BaseException:
        staging.cleanup()
        raise


def plan(col, config, cache, path, remote, sig, last):
    base = remote["revision"]
    local = cache / "baseline.sqlite"
    if (cache / "pending.gz").exists():
        return ("delta-upload", cache)
    from aqt.practice_cloud import local_meta

    applied = int(local_meta(path, "native_seq") or 0)
    if (
        local.exists()
        and signature_of(local)[2] == base
        and signature_of(local)[1] < applied
        and sig == last
    ):
        baseline(col, cache, sig, applied, base)
    if not local.exists() or signature_of(local)[2] != base:
        if sig != last:
            # Fetch the known base collection to compare edits made before upgrading.
            from aqt.practice_cloud import stage_remote

            with stage_remote(config, remote, cache) as tmp:
                import anki.collection

                source = anki.collection.Collection(str(Path(tmp) / "collection.anki2"))
                try:
                    baseline(source, cache, last, 0, base)
                finally:
                    source.close()
        else:
            baseline(col, cache, sig, applied, base)
    prev, seq, _ = signature_of(local)
    head = api(config, "/v2/head")["seq"]
    if head > seq:
        if prev != sig:
            raise ValueError(
                "This Mac and another Mac both have changes. Your edits are saved locally. Resolve them before syncing."
            )
        return (
            "delta-download",
            stage_delta(col, config, cache, seq + 1, head),
            sig,
            head,
            base,
        )
    with closing(open_db(local)) as saved:
        local_changed = saved.execute("SELECT mod FROM col").fetchone()[
            0
        ] != col.db.scalar("SELECT mod FROM col")
    if sig != prev or local_changed:
        if prepare(col, config, cache, sig, seq, base):
            return ("delta-upload", cache)
        acknowledge(path, sig, seq)
    return None
