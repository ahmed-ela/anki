# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Study a cloud deck during the first editable restore on a fresh Mac."""

from __future__ import annotations

import hashlib
import html
import mimetypes
import secrets
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urlsplit

from aqt import colors
from aqt import practice_history as history
from aqt.practice_delta import api
from aqt.practice_sync import exchange
from aqt.practice_taps import STUDY_TAPS
from aqt.qt import (
    QApplication,
    QDialog,
    QFile,
    QHBoxLayout,
    QHeaderView,
    QIODevice,
    QLabel,
    QLineEdit,
    QObject,
    QPushButton,
    QSettings,
    Qt,
    QTreeWidget,
    QTreeWidgetItem,
    QUrl,
    QVBoxLayout,
    QWebChannel,
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineScript,
    QWebEngineView,
    pyqtSlot,
)
from aqt.theme import theme_manager


class DeckTree(QTreeWidget):
    """Display Anki paths as folders. The arrow expands, the title opens the deck."""

    def __init__(self, library):
        super().__init__()
        self.setHeaderLabels(["Deck", "New", "Learning", "Done"])
        self.header().setStretchLastSection(False)
        self.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, 4):
            self.header().setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents
            )
        self.setExpandsOnDoubleClick(False)
        self.settings = QSettings("donkie", "Practice")
        self.setting = f"cloudDecks/{library}/expanded"
        self.expanded_paths = set(self.settings.value(self.setting, [], type=list))
        self.searching = False
        self.itemExpanded.connect(lambda item: self.remember(item, True))
        self.itemCollapsed.connect(lambda item: self.remember(item, False))

    def remember(self, item, expanded):
        if self.searching:
            return
        path = item.toolTip(0)
        if expanded:
            self.expanded_paths.add(path)
        else:
            self.expanded_paths.discard(path)
        self.settings.setValue(self.setting, sorted(self.expanded_paths))

    def populate(self, decks, query):
        self.setUpdatesEnabled(False)
        blocked = self.blockSignals(True)
        try:
            self.clear()
            query = query.casefold()
            self.searching = bool(query)
            branches: dict[str, QTreeWidgetItem] = {}
            for did, name, _, total, learning, done in decks:
                if query:
                    if query not in name.casefold():
                        continue
                    item = QTreeWidgetItem(self, [name])
                else:
                    parent = self.invisibleRootItem()
                    components = name.split("::")
                    for level, component in enumerate(components, start=1):
                        path = "::".join(components[:level])
                        if path not in branches:
                            item = QTreeWidgetItem(parent, [component])
                            item.setToolTip(0, path)
                            branches[path] = item
                        item = branches[path]
                        parent = item
                item.setData(0, Qt.ItemDataRole.UserRole, did)
                for column, count in enumerate(
                    (total - learning - done, learning, done), start=1
                ):
                    item.setText(column, str(count))
                    item.setTextAlignment(
                        column,
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    )
            for path in self.expanded_paths:
                if path in branches:
                    branches[path].setExpanded(True)
        finally:
            self.blockSignals(blocked)
            self.setUpdatesEnabled(True)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and (
            item := self.currentItem()
        ):
            self.itemClicked.emit(item, 0)
        else:
            super().keyPressEvent(event)


class StudyTapBridge(QObject):
    """Expose only the current card tap to the isolated WebEngine script."""

    def __init__(self, reader):
        super().__init__(reader)
        self.reader = reader

    @pyqtSlot(str, bool)
    def tap(self, face, right):
        self.reader.study_tap(face, right)


class Reader(QDialog):
    def __init__(self, manager, path):
        super().__init__(manager.mw)
        self.manager = manager
        self.config = manager.config.copy()
        self.dbpath = path
        with closing(sqlite3.connect(path)) as db:
            history.initialize(db)
        self.alive = True
        self.serial = 0
        self.did = None
        self.current = None
        self.tap_face = None
        self.tap_start = None
        self.rows = {}
        self.members = []
        self.member_ids: set[int] = set()
        self.checkpoint = {}
        self.last_grade = None
        self.following = None
        self.setWindowTitle("donkie — Cloud decks")
        self.resize(720, 620)
        self.layout_ = QVBoxLayout(self)
        self.label = QLabel("Opening cloud decks…")
        self.layout_.addWidget(self.label)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Find a deck")
        self.layout_.addWidget(self.search)
        self.listing = DeckTree(self.config["library"])
        self.layout_.addWidget(self.listing)
        self.profile = QWebEngineProfile(self)
        self.web = QWebEngineView(self)
        self.web.setPage(QWebEnginePage(self.profile, self.web))
        self.install_taps()
        self.layout_.addWidget(self.web)
        row = QHBoxLayout()
        row.setSpacing(self.layout_.spacing())
        bottom = QVBoxLayout()
        bottom.setSpacing(0)
        self.layout_.addLayout(bottom)
        bottom.addLayout(row)
        self.controls = {}
        for name, fn in (
            ("Decks", self.index),
            ("Undo last answer", self.undo),
            ("Show answer", self.reveal),
            ("Wrong", lambda: self.grade(False)),
            ("Right", lambda: self.grade(True)),
        ):
            button = QPushButton(name)
            row.addWidget(button)
            button.clicked.connect(fn)
            self.controls[name] = button
        # Use the dialog's existing bottom margin for progress.
        margins = self.layout_.contentsMargins()
        self.layout_.setContentsMargins(
            margins.left(), margins.top(), margins.right(), 0
        )
        self.footer = QLabel()
        self.footer.setAlignment(Qt.AlignmentFlag.AlignCenter)
        font = self.footer.font()
        font.setPixelSize(min(12, max(9, margins.bottom() - 2)))
        self.footer.setFont(font)
        self.footer.setFixedHeight(
            max(margins.bottom(), self.footer.fontMetrics().height())
        )
        bottom.addWidget(self.footer)
        self.search.textChanged.connect(self.filter)
        self.listing.itemClicked.connect(self.select)
        self.finished.connect(self.stop)
        self.start_media()
        self.index()

    def install_taps(self):
        channel = QWebChannel(self.web)
        self.tap_bridge = StudyTapBridge(self)
        channel.registerObject("study", self.tap_bridge)
        world = QWebEngineScript.ScriptWorldId.ApplicationWorld
        self.web.page().setWebChannel(channel, world.value)
        source = QFile(":/qtwebchannel/qwebchannel.js")
        if not source.open(QIODevice.OpenModeFlag.ReadOnly):
            raise RuntimeError("Could not load the Qt web channel.")
        client = source.readAll().data().decode("utf-8")
        source.close()
        script = QWebEngineScript()
        script.setWorldId(world)
        script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentReady)
        script.setRunsOnSubFrames(False)
        script.setSourceCode(
            client
            + "\n"
            + STUDY_TAPS
            + "\nnew QWebChannel(qt.webChannelTransport, channel => installStudyTaps((face, right) => channel.objects.study.tap(face, right)));"
        )
        self.web.page().scripts().insert(script)

    def study_tap(self, face, right):
        if not face or face != self.tap_face or not self.alive or self.current is None:
            return
        if self.controls["Show answer"].isVisible():
            self.reveal()
        elif self.controls["Right"].isVisible():
            self.grade(right)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.tap_start = (event.position(), self.tap_face)
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        start, self.tap_start = self.tap_start, None
        if (
            start
            and event.button() == Qt.MouseButton.LeftButton
            and not event.modifiers()
        ):
            point, face = start
            if (
                event.position() - point
            ).manhattanLength() < QApplication.startDragDistance():
                self.study_tap(face, event.position().x() >= self.width() / 2)
        super().mouseReleaseEvent(event)

    def start_media(self):
        # The web view receives only this ephemeral read-only resource origin.
        token = secrets.token_urlsafe(32)
        cfg = self.config
        import tempfile

        self.asset_cache = tempfile.TemporaryDirectory(
            dir=self.dbpath.parent / "donkie-cache"
        )
        cache = Path(self.asset_cache.name)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(handler):
                path = unquote(urlsplit(handler.path).path)
                prefix = "/" + token + "/"
                if not path.startswith(prefix):
                    handler.send_error(404)
                    return
                name = path[len(prefix) :]
                if not name or ".." in name.split("/") or name.startswith("/"):
                    handler.send_error(404)
                    return
                file = (
                    cache
                    / hashlib.sha256(
                        (str(cfg["library"]) + token + name).encode()
                    ).hexdigest()
                )
                try:
                    if file.exists():
                        data = file.read_bytes()
                    else:
                        data = api(cfg, "/v2/media", {"name": name}, binary=True)
                        file.write_bytes(data)
                    handler.send_response(200)
                    handler.send_header(
                        "Content-Type",
                        mimetypes.guess_type(name)[0] or "application/octet-stream",
                    )
                    handler.send_header("Content-Length", str(len(data)))
                    handler.end_headers()
                    handler.wfile.write(data)
                except (OSError, ValueError):
                    handler.send_error(404)

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.http.server_port}/{token}/"
        Thread(target=self.http.serve_forever, daemon=True).start()

    def stop(self, *args):
        self.alive = False

        def close_resources():
            self.http.shutdown()
            self.http.server_close()
            self.asset_cache.cleanup()

        Thread(target=close_resources, daemon=True).start()

    def later(self, work, done):
        seq = self.serial

        def finished(f):
            if (
                not self.alive
                or self.serial != seq
                or self.manager.config.get("library") != self.config.get("library")
            ):
                return
            try:
                done(f.result())
            except Exception as exc:
                self.label.setText(str(exc))
                self.label.show()

        self.manager.mw.taskman.run_in_background(work, finished, uses_collection=False)

    def buttons(self, *visible):
        for name, b in self.controls.items():
            b.setVisible(
                name in visible
                or (
                    name == "Undo last answer"
                    and self.did is not None
                    and self.last_grade is not None
                )
            )

    def index(self):
        self.serial += 1
        self.did = None
        self.current = None
        self.tap_face = None
        self.label.setText("Choose a deck")
        self.label.show()
        self.footer.clear()
        self.web.hide()
        self.search.show()
        self.listing.show()
        self.buttons()

        def ready(result):
            self.decks = sorted(result["decks"], key=lambda d: d[1].casefold())
            self.filter(self.search.text())

        self.later(lambda: api(self.config, "/v2/index"), ready)

    def filter(self, text):
        self.listing.populate(getattr(self, "decks", []), text)

    def select(self, item, column=0):
        did = item.data(0, Qt.ItemDataRole.UserRole)
        if did is None:
            item.setExpanded(not item.isExpanded())
            return
        self.serial += 1
        self.did = did
        self.tap_face = None
        self.following = self.last_grade = None
        self.members = []
        self.member_ids.clear()
        self.listing.hide()
        self.search.hide()
        self.web.show()
        self.buttons("Decks")
        self.label.setText("Opening deck…")
        self.label.show()
        self.footer.clear()
        did = self.did

        def ready(result):
            self.members = [m[0] for m in result["members"]]
            self.member_ids = set(self.members)
            self.rows = {r[0]: r for r in result["cards"]}
            with closing(sqlite3.connect(self.dbpath, timeout=20)) as db, db:
                for cid, epoch, stage, rnd in result.get("states", []):
                    db.execute(
                        """INSERT INTO card_state VALUES(?,?,?,?,0) ON CONFLICT(card) DO UPDATE SET
                        epoch=excluded.epoch,stage=CASE WHEN excluded.epoch>epoch THEN excluded.stage ELSE max(stage,excluded.stage) END,
                        round=CASE WHEN excluded.epoch>epoch THEN excluded.round ELSE max(round,excluded.round) END
                        WHERE excluded.epoch>=epoch""",
                        (cid, epoch, stage, rnd),
                    )
            self.refresh_progress(force=True)
            self.later(
                lambda: exchange(self.dbpath, self.config),
                lambda changed: self.refresh_progress() if changed else None,
            )

        self.later(lambda: api(self.config, "/v2/open", {"deck": did}), ready)

    def refresh_progress(self, force=False):
        if not self.alive or self.did is None or (not self.members and not force):
            return
        with closing(sqlite3.connect(self.dbpath)) as db:
            states = {
                cid: (stage, rnd)
                for cid, stage, rnd in db.execute(
                    "SELECT card,stage,round FROM card_state"
                )
                if cid in self.member_ids
            }
            entry = history.head(db, self.did, self.member_ids.__contains__)
        if (
            force
            or states != self.checkpoint
            or self.last_grade != (entry["id"] if entry else None)
        ):
            self.checkpoint = states
            self.advance()

    def advance(self):
        self.tap_face = None
        pending = [
            (self.checkpoint.get(cid, (0, 1))[1], rank, cid)
            for rank, cid in enumerate(self.members)
            if self.checkpoint.get(cid, (0, 1))[0] != 2
        ]
        with closing(sqlite3.connect(self.dbpath)) as db:
            preferred = history.restored_card(db, self.did)
            entry = history.head(db, self.did, self.member_ids.__contains__)
            self.last_grade = entry["id"] if entry else None
        if not pending:
            self.current = None
            self.web.setHtml("")
            self.label.setText("Deck complete")
            self.label.show()
            self.footer.clear()
            self.buttons("Decks")
            return
        rnd, _, cid = min(pending, key=lambda item: (item[2] != preferred, item))
        self.current = cid
        self.buttons("Decks")
        if cid not in self.rows:

            def fetched(response):
                self.rows.update({r[0]: r for r in response["cards"]})
                if cid not in self.rows:
                    raise ValueError("Card changed. Reopen this deck.")
                self.advance()

            self.later(lambda: api(self.config, "/v2/cards", {"ids": [cid]}), fetched)
            return
        if self.checkpoint.get(cid, (0, 1))[0] == 0:
            with closing(sqlite3.connect(self.dbpath, timeout=20)) as db, db:
                history.seen(db, cid, self.following)
            self.checkpoint[cid] = (1, rnd)
        self.following = None
        counts = [0, 0, 0]
        for card in self.members:
            counts[self.checkpoint.get(card, (0, 1))[0]] += 1
        self.label.hide()
        self.footer.setText(
            f'<span style="color:{theme_manager.var(colors.STATE_NEW)}">New {counts[0]}</span> &nbsp; '
            f'<span style="color:{theme_manager.var(colors.STATE_LEARN)}">Learning {counts[1]}</span> &nbsp; '
            f'<span style="color:{theme_manager.var(colors.STATE_REVIEW)}">Done {counts[2]}</span> &nbsp; Pass {rnd}'
        )
        self.display(False)
        self.buttons("Decks", "Show answer")

    def display(self, answer):
        _, _, ordinal, q, a = self.rows[self.current]
        self.tap_face = f"{self.did}:{self.current}:{self.checkpoint[self.current][1]}:{int(answer)}"
        markup = a if answer else q
        scripts = ""
        if r"\(" in markup or r"\[" in markup:
            scripts = '<script src="_anki/js/mathjax.js"></script><script src="_anki/js/vendor/mathjax/tex-chtml-full.js"></script>'
        if "anki.imageOcclusion" in markup or "anki.setupImageCloze" in markup:
            scripts += '<script src="_anki/js/reviewer.js"></script>'
        policy = "default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; media-src 'self' data:; font-src 'self' data:; connect-src 'none'; frame-src 'none'; form-action 'none'; base-uri 'none'"
        self.web.setHtml(
            f'<meta http-equiv="Content-Security-Policy" content="{html.escape(policy, quote=True)}">{scripts}<body data-donkie-face="{self.tap_face}" class="card card{ordinal + 1}"><main id="qa">{markup}</main></body>',
            QUrl(self.origin),
        )

    def reveal(self):
        if self.current is not None:
            self.display(True)
            self.buttons("Decks", "Wrong", "Right")

    def grade(self, right):
        if self.current is None:
            return
        cid = self.current
        _, rnd = self.checkpoint[cid]
        with closing(sqlite3.connect(self.dbpath, timeout=20)) as db, db:
            self.following = history.grade(db, self.did, cid, rnd, right)
            actual = db.execute(
                "SELECT stage,round FROM card_state WHERE card=?", (cid,)
            ).fetchone()
        self.checkpoint[cid] = actual
        self.advance()
        self.later(lambda: exchange(self.dbpath, self.config), lambda _: None)

    def undo(self):
        if self.last_grade is None:
            return
        self.serial += 1
        self.following = None
        with closing(sqlite3.connect(self.dbpath, timeout=20)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            history.undo(db, self.did, self.last_grade, self.member_ids.__contains__)
        self.refresh_progress(force=True)
        self.later(lambda: exchange(self.dbpath, self.config), lambda _: None)
