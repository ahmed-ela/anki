# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit
from uuid import UUID

from anki.collection import Collection
from aqt import practice_history as history
from aqt.practice import open_practice_db
from aqt.practice_export import export_practice_deck

if TYPE_CHECKING:
    from aqt.practice_stream import Reader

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
    hdr = {
        "Authorization": "Bearer " + config["token"],
        "X-Donkie-Sync": "2",
        **(headers or {}),
    }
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
        if res.status == 401 and path == "/v1/auth/logout":
            return {}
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
        history.initialize(db)
        while True:
            rows = db.execute(
                "SELECT card,epoch,stage,round FROM card_state WHERE dirty=1 ORDER BY card LIMIT 1000"
            ).fetchall()
            cursor = int(meta(db, "cursor", "0"))
            receipts = history.outgoing(db)
            data = request(
                config,
                "/v1/progress",
                {
                    "cursor": cursor,
                    "rows": rows,
                    "historyCursor": int(meta(db, "historyCursor", "0")),
                    "history": receipts,
                },
            )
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
                if "historyCursor" in data:
                    changed = history.merge(db, data["history"], receipts) or changed
                    put_meta(db, "historyCursor", str(data["historyCursor"]))
                put_meta(db, "cursor", str(data["cursor"]))
                if "content_seq" in data:
                    put_meta(db, "cloud_seq", str(data["content_seq"]))
            if (
                not data["more"]
                and len(rows) < 1000
                and not data.get("historyMore")
                and (len(receipts) < 100 or "historyCursor" not in data)
            ):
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
        from aqt import gui_hooks

        self.last_catalog: float = 0.0
        self.edit_generation = 0
        self.edit_timer = QTimer(mw)
        self.edit_timer.setSingleShot(True)
        qconnect(self.edit_timer.timeout, self.tick)

        def edited(changes, _initiator):
            if self.active and any(
                (
                    changes.card,
                    changes.note,
                    changes.deck,
                    changes.notetype,
                    changes.deck_config,
                    changes.tag,
                )
            ):
                self.edit_generation += 1
                self.last_catalog = 0
                self.edit_timer.start(900)

        gui_hooks.operation_did_execute.append(edited)
        self.authenticating = False
        self.cloud_reader: Reader | None = None
        self.message = ""
        self.last_catalog = 0.0
        self.folder: Path | None = None
        self.busy = False
        self.config: dict = {}
        for title, operation in (
            ("Sign in with Google…", self.sign_in),
            ("Sign out of donkie", self.sign_out),
            ("Sync donkie now", lambda: self.tick(True)),
        ):
            action = mw.form.menuTools.addAction(title)
            if operation == self.sign_out:
                self.account_action = action
            qconnect(action.triggered, lambda _=False, fn=operation: fn())

    def start(self):
        self.folder = Path(self.mw.pm.profileFolder())
        file = self.folder / "donkie-sync.json"
        from aqt.practice_login import load_credentials, save_credentials

        try:
            self.config = load_credentials(file)
            if self.config.get("email") and "keychain" not in self.config:
                save_credentials(file, self.config)
        except (OSError, ValueError) as exc:
            from aqt.utils import tooltip

            self.config = {}
            tooltip(str(exc))
        self.update_account_menu()
        self.last_catalog = 0
        self.active = True
        open_practice_db(self.mw.col).close()
        self.timer.start()
        self.tick()

    def stop(self):
        self.active = False
        self.timer.stop()
        if self.cloud_reader:
            self.cloud_reader.close()
            self.cloud_reader = None

    def tick(self, manual=False):
        from aqt.utils import tooltip

        if not self.active or not self.mw.col or not self.folder:
            return
        if not self.config:
            if manual:
                self.sign_in()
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
        generation = self.edit_generation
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
                if self.edit_generation != generation:
                    self.last_catalog = 0
                    self.edit_timer.start(900)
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
                if reader := getattr(self, "cloud_reader", None):
                    reader.refresh_progress()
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
            remote_edits = False
            if config.get("email"):
                with closing(sqlite3.connect(path)) as db:
                    remote_edits = meta(db, "cloud_seq", "0") != meta(
                        db, "native_seq", "0"
                    )
            if (check_catalog or remote_edits) and config.get("email"):
                self.google_catalog(
                    col,
                    config,
                    folder / "donkie-cache",
                    path,
                    same_profile,
                    uploaded,
                    finish,
                )
            elif check_catalog:
                self.mw.taskman.run_in_background(
                    lambda: prepare(col, config, folder / "donkie-cache", path),
                    prepared,
                )
            else:
                finish()

        self.mw.taskman.run_in_background(
            lambda: exchange(path, config), exchanged, uses_collection=False
        )

    def google_catalog(self, col, config, cache, path, same_profile, uploaded, finish):
        from aqt import practice_cloud as cloud

        def planned(future):
            try:
                action = future.result()
                if not action or not same_profile():
                    self.last_catalog = time.monotonic()
                    finish()
                    return
                if action[0] == "delta-upload":
                    from aqt import practice_delta

                    self.mw.taskman.run_in_background(
                        lambda: practice_delta.publish(cache, config, path),
                        uploaded,
                        uses_collection=False,
                    )
                elif action[0] == "delta-download":
                    from aqt import practice_delta

                    _, staging, signature, seq, base = action
                    with staging as name:
                        if (
                            self.mw.state not in ("deckBrowser", "overview")
                            or self.mw.app.activeModalWidget()
                        ):
                            finish("Return to the deck list to finish syncing edits.")
                            return
                        cloud.install(
                            col,
                            Path(name),
                            path,
                            signature,
                            base,
                            cloud.local_meta(path, "server_desktop"),
                            seq,
                        )
                        practice_delta.baseline(
                            col, cache, catalog_signature(col), seq, base
                        )
                        self.mw.reset()
                        self.last_catalog = time.monotonic()
                    finish()
                elif action[0] == "upload":
                    self.mw.taskman.run_in_background(
                        lambda: cloud.publish(action, config, path),
                        uploaded,
                        uses_collection=False,
                    )
                else:
                    _, remote, signature = action
                    if (
                        remote.get("incremental") == 2
                        and not col.db.scalar("SELECT count(*) FROM notes")
                        and not self.cloud_reader
                    ):
                        from aqt.practice_stream import Reader

                        self.cloud_reader = Reader(self, path)
                        self.cloud_reader.show()

                    def restore():
                        from aqt import practice_delta

                        staged = cloud.stage_remote(config, remote, cache)
                        try:
                            head = (
                                practice_delta.api(config, "/v2/head")["seq"]
                                if remote.get("incremental") == 2
                                else 0
                            )
                            if head:
                                practice_delta.apply_revisions(
                                    Path(staged.name), config, 1, head
                                )
                            return staged, head
                        except BaseException:
                            staged.cleanup()
                            raise

                    def downloaded(fut):
                        try:
                            staged, head = fut.result()
                            with staged as name:
                                if (
                                    not same_profile()
                                    or self.mw.state not in ("deckBrowser", "overview")
                                    or self.mw.app.activeModalWidget() is not None
                                ):
                                    finish(
                                        "Return to the deck list to finish downloading."
                                    )
                                    return
                                cloud.install(
                                    col,
                                    Path(name),
                                    path,
                                    signature,
                                    remote["revision"],
                                    remote["desktop"],
                                    head,
                                )
                                self.mw.reset()
                                self.last_catalog = time.monotonic()
                            finish()
                        except Exception as exc:
                            finish(exc)

                    self.mw.taskman.run_in_background(
                        restore,
                        downloaded,
                        uses_collection=False,
                    )
            except Exception as exc:
                finish(exc)

        self.mw.taskman.run_in_background(
            lambda: cloud.plan(col, config, cache, path), planned
        )

    def update_account_menu(self):
        email = self.config.get("email")
        self.account_action.setEnabled(bool(email))
        self.account_action.setText(
            f"Sign out of {email}" if email else "Sign out of donkie"
        )

    def sign_in(self):
        from aqt.practice_login import forget_key, save_credentials, sign_in
        from aqt.utils import openLink, showInfo, tooltip

        if not self.active or not self.folder or self.authenticating:
            return
        self.authenticating = True
        folder = self.folder
        old = self.config.copy()
        server = DEFAULT_SERVER

        def launch(url):
            self.mw.taskman.run_on_main(lambda: openLink(url))

        def done(fut):
            self.authenticating = False
            try:
                result = fut.result()
                if self.folder != folder or not self.active:
                    return
                if self.busy:
                    self.authenticating = True
                    self.mw.progress.single_shot(500, lambda: done(fut), False)
                    return
                path = Path(self.mw.col.path).with_suffix(".practice.sqlite")
                with closing(sqlite3.connect(path)) as db, db:
                    bound = meta(db, "account_library") or old.get("library")
                    if bound and bound != result["library"]:
                        raise ValueError(
                            "This profile belongs to another library. Sign in from a different Mac profile."
                        )
                    remote = result.get("revision", "")
                    if (
                        not bound
                        and remote
                        and self.mw.col.db.scalar("select count(*) from notes")
                    ):
                        raise ValueError(
                            "Your cloud library already has cards. Use an empty Mac profile to download it."
                        )
                    put_meta(db, "account_library", result["library"])
                result["server"] = server
                result["existing_owner"] = bool(
                    old.get("existing_owner")
                    or (
                        old.get("library") == result["library"] and not old.get("email")
                    )
                )
                save_credentials(folder / "donkie-sync.json", result)
                self.config = result
                self.update_account_menu()
                if old.get("token") and old.get("server") == server:
                    self.mw.taskman.run_in_background(
                        lambda: request(old, "/v1/auth/logout", {}),
                        uses_collection=False,
                    )
                    forget_key(old)
                self.last_catalog = 0
                if (
                    remote
                    and not self.mw.col.db.scalar("SELECT count(*) FROM notes")
                    and not self.cloud_reader
                ):
                    from aqt.practice_stream import Reader

                    (folder / "donkie-cache").mkdir(exist_ok=True)
                    self.cloud_reader = Reader(self, path)
                    self.cloud_reader.show()
                self.tick()
                tooltip("Signed in as " + result["email"])
            except Exception as exc:
                showInfo(str(exc))

        def exchange_login(body):
            result = request({"server": server, "token": ""}, "/v1/auth/exchange", body)
            result["revision"] = request({**result, "server": server}, "/v1/catalog")[
                "revision"
            ]
            return result

        self.mw.taskman.run_in_background(
            lambda: sign_in(server, launch, exchange_login), done, uses_collection=False
        )

    def sign_out(self):
        from aqt.utils import showInfo, tooltip

        if not self.config.get("email") or not self.folder:
            showInfo("This profile is not signed in with Google.")
            return
        if self.busy or self.authenticating:
            tooltip("Wait for the current sync to finish.")
            return
        folder = self.folder
        config = self.config.copy()
        self.busy = True

        def done(fut):
            self.busy = False
            try:
                fut.result()
                if self.folder != folder or not self.active:
                    return
                (folder / "donkie-sync.json").unlink(missing_ok=True)
                from aqt.practice_login import forget_key

                forget_key(config)
                self.config = {}
                self.update_account_menu()
                tooltip("Signed out. This Mac profile keeps its offline collection.")
            except Exception as exc:
                showInfo(str(exc))

        self.mw.taskman.run_in_background(
            lambda: request(config, "/v1/auth/logout", {}), done, uses_collection=False
        )
