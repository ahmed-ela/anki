# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from anki.collection import Collection
from aqt.practice import open_practice_db
from aqt.practice_export import export_practice_deck

DEFAULT_SERVER = "https://donkie-sync.tail75af56.ts.net"


def request(
    config: dict,
    path: str,
    data: dict | Path | None = None,
    headers: dict | None = None,
) -> dict:
    url = urlsplit(config["server"])
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username
        or url.password
        or url.path.strip("/")
        or url.query
        or url.fragment
    ):
        raise ValueError("Enter the HTTPS address of the sync server.")
    hdr = {"Authorization": "Bearer " + config["token"], **(headers or {})}
    with closing(
        http.client.HTTPSConnection(url.hostname, url.port, timeout=300)
    ) as conn:
        if isinstance(data, Path):
            hdr["Content-Length"] = str(data.stat().st_size)
            with data.open("rb") as stream:
                conn.request("PUT", path, stream, hdr)
        elif data is None:
            conn.request("GET", path, headers=hdr)
        else:
            hdr["Content-Type"] = "application/json"
            conn.request("POST", path, json.dumps(data).encode(), hdr)
        res = conn.getresponse()
        raw = res.read(1_000_000)
        if res.status != 200:
            raise ValueError(f"Sync server returned {res.status} {res.reason}.")
        return json.loads(raw)


def meta(db: sqlite3.Connection, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def put_meta(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute("INSERT OR REPLACE INTO sync_meta VALUES (?,?)", (key, value))


def exchange(db_path: Path, config: dict) -> bool:
    changed = False
    with closing(sqlite3.connect(db_path, timeout=20)) as db:
        while True:
            rows = db.execute(
                "SELECT card,epoch,stage,round FROM card_state WHERE dirty=1 ORDER BY card LIMIT 1000"
            ).fetchall()
            cursor = int(meta(db, "cursor", "0"))
            data = request(config, "/v1/progress", {"cursor": cursor, "rows": rows})
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(
                    "UPDATE card_state SET dirty=0 WHERE card=? AND epoch=? AND stage=? AND round=?",
                    rows,
                )
                for cid, epoch, stage, rnd in data["rows"]:
                    old = db.execute(
                        "SELECT epoch,stage,round FROM card_state WHERE card=?", (cid,)
                    ).fetchone()
                    if old and old[0] > epoch:
                        continue
                    if old and old[0] == epoch:
                        stage, rnd = max(stage, old[1]), max(rnd, old[2])
                    if old == (epoch, stage, rnd):
                        continue
                    changed = True
                    db.execute(
                        """INSERT INTO card_state VALUES (?,?,?,?,0) ON CONFLICT(card)
                        DO UPDATE SET epoch=excluded.epoch,stage=excluded.stage,round=excluded.round""",
                        (cid, epoch, stage, rnd),
                    )
                put_meta(db, "cursor", str(data["cursor"]))
            if not data["more"] and len(rows) < 1000:
                return changed


def catalog_signature(col: Collection) -> str:
    digest = hashlib.sha256(b"donkie-library-v1")
    # Read in pages, including full note text so same-second edits are detected.
    for table, cols in (
        ("notes", "id,mid,flds,tags"),
        ("cards", "id,nid,did,odid,ord,type,queue,due,flags"),
        ("decks", "id,name"),
        ("notetypes", "id,name,hex(config)"),
    ):
        last = -1
        while rows := col.db.all(
            f"SELECT {cols} FROM {table} WHERE id>? ORDER BY id LIMIT 512", last
        ):
            for row in rows:
                digest.update(repr(row).encode())
            last = rows[-1][0]
    for table in ("templates", "fields"):
        for row in col.db.all(
            f"SELECT ntid,ord,name,hex(config) FROM {table} ORDER BY ntid,ord"
        ):
            digest.update(repr(row).encode())
    for p in sorted(Path(col.media.dir()).iterdir()):
        if p.is_file() and not p.is_symlink():
            stat = p.stat()
            digest.update(repr((p.name, stat.st_size, stat.st_mtime_ns)).encode())
    return digest.hexdigest()


def prepare(
    col: Collection, config: dict, cache: Path, db_path: Path
) -> tuple[str, Path, str] | None:
    signature = catalog_signature(col)
    with closing(sqlite3.connect(db_path)) as db:
        if meta(db, "signature") == signature:
            return None
    cache.mkdir(exist_ok=True)
    archive = cache / (signature + ".gz")
    if not archive.exists():
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            file = Path(tmp) / "library.sqlite"
            export_practice_deck(col, None, file, library=UUID(config["library"]))
            gz = Path(tmp) / "library.gz"
            with (
                file.open("rb") as src,
                gz.open("wb") as out,
                gzip.GzipFile(
                    filename="", mode="wb", fileobj=out, compresslevel=3, mtime=0
                ) as dest,
            ):
                shutil.copyfileobj(src, dest, 1024 * 1024)
            gz.replace(archive)
    digest = hashlib.sha256()
    with archive.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return signature, archive, digest.hexdigest()


def upload(package: tuple[str, Path, str], config: dict, db_path: Path) -> None:
    signature, file, sha = package
    remote = request(config, "/v1/catalog")
    if remote["library"] != config["library"]:
        raise ValueError("Wrong sync library.")
    if remote["revision"] != sha:
        request(
            config,
            "/v1/package",
            file,
            {"If-Match": remote["revision"], "X-Package-SHA256": sha},
        )
    with closing(sqlite3.connect(db_path)) as db, db:
        put_meta(db, "signature", signature)
    for old in file.parent.glob("*.gz"):
        old.unlink(missing_ok=True)


class PracticeSync:
    def __init__(self, mw: Any):
        from aqt.qt import QTimer, qconnect

        self.mw = mw
        self.timer = QTimer(mw)
        self.timer.setInterval(15_000)
        qconnect(self.timer.timeout, self.tick)
        self.active = False
        self.message = ""
        self.last_catalog = 0.0
        self.folder: Path | None = None
        self.busy = False
        self.config: dict = {}
        for title, operation in (
            ("Sync donkie now", lambda: self.tick(True)),
            ("Pair iPhone with donkie", self.pair),
            ("Configure donkie sync", self.configure),
        ):
            action = mw.form.menuTools.addAction(title)
            qconnect(action.triggered, lambda _=False, fn=operation: fn())

    def start(self):
        self.folder = Path(self.mw.pm.profileFolder())
        file = self.folder / "donkie-sync.json"
        self.config = json.loads(file.read_text()) if file.is_file() else {}
        self.last_catalog = 0
        self.active = True
        open_practice_db(self.mw.col).close()
        self.timer.start()
        self.tick()

    def stop(self):
        self.active = False
        self.timer.stop()

    def tick(self, manual=False):
        from aqt.utils import tooltip

        if not self.active or not self.mw.col or not self.folder:
            return
        if not self.config:
            if manual:
                self.configure()
            return
        if self.busy:
            if manual:
                tooltip("donkie sync is in progress.")
            return
        self.busy = True
        col = self.mw.col
        config = self.config.copy()
        folder = self.folder
        path = Path(col.path).with_suffix(".practice.sqlite")
        check_catalog = (
            manual
            or time.monotonic() - self.last_catalog >= 300
            or not self.last_catalog
        )

        def same_profile():
            return self.active and self.mw.col is col and self.folder == folder

        def finish(error=None):
            self.busy = False
            if same_profile():
                self.message = str(error) if error else "Up to date"
                if manual:
                    tooltip("donkie sync: " + self.message)

        def uploaded(fut):
            try:
                fut.result()
            except Exception as exc:
                finish(exc)
                return
            self.last_catalog = time.monotonic()
            finish()

        def prepared(fut):
            try:
                package = fut.result()
            except Exception as exc:
                finish(exc)
                return
            if not package or not same_profile():
                self.last_catalog = time.monotonic()
                finish()
                return
            self.mw.taskman.run_in_background(
                lambda: upload(package, config, path), uploaded, uses_collection=False
            )

        def exchanged(fut):
            try:
                changed = fut.result()
            except Exception as exc:
                finish(exc)
                return
            if not same_profile():
                finish()
                return
            if changed:
                if self.mw.state == "deckBrowser":
                    self.mw.deckBrowser.refresh()
                elif self.mw.state == "overview":
                    self.mw.overview.refresh()
                elif self.mw.state == "review":
                    reviewer = self.mw.reviewer
                    current = reviewer.session.current() if reviewer.session else None
                    if not reviewer.card or current != (
                        reviewer.card.id,
                        reviewer.pass_number,
                    ):
                        reviewer.nextCard()
                    elif reviewer.state == "answer":
                        reviewer._showEaseButtons()
                    else:
                        reviewer._showAnswerButton()
            if check_catalog:
                self.mw.taskman.run_in_background(
                    lambda: prepare(col, config, folder / "donkie-cache", path),
                    prepared,
                )
            else:
                finish()

        self.mw.taskman.run_in_background(
            lambda: exchange(path, config), exchanged, uses_collection=False
        )

    def pair(self):
        from aqt.utils import showInfo

        if not self.config:
            self.configure()
            return
        config = self.config.copy()

        def done(fut):
            try:
                code = fut.result()["code"]
            except Exception as exc:
                showInfo(str(exc))
                return
            showInfo(
                f"On iPhone, open donkie and tap Pair with Mac.\n\n{code}\n\nThis code expires in ten minutes.\nServer: {config['server']}",
                title="Pair iPhone",
            )

        self.mw.taskman.run_in_background(
            lambda: request(config, "/v1/pair", {}), done, uses_collection=False
        )

    def configure(self):
        from aqt.qt import QInputDialog, QLineEdit
        from aqt.utils import showInfo

        if self.busy:
            showInfo("Wait for the current sync to finish.")
            return
        server, ok = QInputDialog.getText(
            self.mw,
            "donkie sync",
            "HTTPS server",
            text=self.config.get("server", DEFAULT_SERVER),
        )
        if not ok:
            return
        token, ok = QInputDialog.getText(
            self.mw, "donkie sync", "Mac access token", QLineEdit.EchoMode.Password
        )
        if not ok or not token:
            return
        config = {"server": server.strip().rstrip("/"), "token": token.strip()}
        folder = self.folder
        if not folder:
            return

        def done(fut):
            try:
                config["library"] = fut.result()["library"]
                if self.folder != folder or not self.active:
                    return
                if self.config and config["library"] != self.config["library"]:
                    raise ValueError(
                        "Use a separate Anki profile for a different library."
                    )
                with tempfile.NamedTemporaryFile(
                    mode="w", dir=folder, delete=False
                ) as f:
                    json.dump(config, f)
                os.replace(f.name, folder / "donkie-sync.json")
                self.config = config
                self.tick(True)
            except Exception as exc:
                showInfo(str(exc))

        self.mw.taskman.run_in_background(
            lambda: request(config, "/v1/catalog"), done, uses_collection=False
        )
