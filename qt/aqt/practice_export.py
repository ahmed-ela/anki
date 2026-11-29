# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import html
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

from bs4 import BeautifulSoup

from anki.cards import Card
from anki.collection import Collection
from anki.decks import DeckId
from anki.sound import AV_REF_RE, SoundOrVideoTag, TTSTag
from aqt.practice import practice_cards
from aqt.utils import aqt_data_path

CSS_URL = re.compile(r"""url\(\s*['"]?([^)'"]+)['"]?\s*\)""", re.IGNORECASE)


def portable_side(card: Card, front: bool) -> str:
    def player(match: re.Match) -> str:
        tags = card.question_av_tags() if match[2] == "q" else card.answer_av_tags()
        tag = tags[int(match[3])]
        if isinstance(tag, TTSTag):
            return html.escape(tag.field_text)
        assert isinstance(tag, SoundOrVideoTag)
        src = html.escape(quote(tag.filename, safe=""))
        kind = (
            "video"
            if Path(tag.filename).suffix.lower() in {".mp4", ".m4v", ".webm", ".mov"}
            else "audio"
        )
        return f'<{kind} controls src="{src}"></{kind}>'

    def typed(match: re.Match) -> str:
        if front:
            return '<input type="text" aria-label="Your answer" autocomplete="off">'
        filters = match[1].split(":")
        field = filters[-1]
        if field not in card.note():
            return ""
        value = card.note()[field]
        if "cloze" in filters[:-1]:
            return card.col.extract_cloze_for_typing(value, card.ord + 1)
        return value

    markup = AV_REF_RE.sub(player, card.question() if front else card.answer())
    return re.sub(r"\[\[type:(.+?)\]\]", typed, markup)


def _parents(name: str) -> list[str]:
    parts = name.split("::")
    return ["::".join(parts[: i + 1]) for i in range(len(parts))]


def media_names(markup: str) -> set[str]:
    if not re.search(r"(?:src|href|poster|data)\s*=|url\s*\(", markup, re.IGNORECASE):
        return set()
    soup = BeautifulSoup(markup, "html.parser")
    urls = set(CSS_URL.findall(markup))
    for element in soup.find_all(True):
        for attr in ("src", "poster", "href", "data"):
            value = element.get(attr)
            if isinstance(value, str):
                urls.add(value)
    return {
        name
        for url in urls
        if not urlsplit(url).scheme
        and (name := unquote(urlsplit(url).path))
        and Path(name).name == name
    }


def export_practice_deck(
    col: Collection,
    deck: DeckId | None,
    destination: Path,
    *,
    library: UUID | None = None,
) -> None:
    media = Path(col.media.dir())
    with TemporaryDirectory(dir=destination.parent) as staging:
        path = Path(staging) / "deck.sqlite"
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                PRAGMA application_id = 1095782987;
                PRAGMA user_version = 1;
                CREATE TABLE deck (name TEXT NOT NULL, id TEXT NOT NULL);
                CREATE TABLE cards (position INTEGER PRIMARY KEY, ordinal INTEGER NOT NULL,
                                    question TEXT NOT NULL, answer TEXT NOT NULL);
                CREATE TABLE media (name TEXT PRIMARY KEY, data BLOB NOT NULL);
            """)
            if deck is None:
                assert library is not None
                db.execute("INSERT INTO deck VALUES (?,?)", ("donkie", str(library)))
                db.executescript("""CREATE TABLE decks(id INTEGER PRIMARY KEY, name TEXT NOT NULL);
                    CREATE TABLE members(deck INTEGER, position INTEGER, card INTEGER,
                        PRIMARY KEY(deck,position)) WITHOUT ROWID;
                    CREATE INDEX member_card ON members(deck,card);""")
                names = {d.name: d.id for d in col.decks.all_names_and_ids()}
                db.executemany(
                    "INSERT INTO decks VALUES (?,?)",
                    ((did, name) for name, did in names.items()),
                )
                scopes = {
                    did: {names[prefix] for prefix in _parents(name) if prefix in names}
                    for name, did in names.items()
                }
                rows = col.db.all("""SELECT id,did,odid FROM cards WHERE queue>=0
                    ORDER BY (type=0) DESC, CASE WHEN type=0 THEN due END, id""")
            else:
                db.execute(
                    "INSERT INTO deck VALUES (?, ?)",
                    (col.decks.name(deck), str(uuid4())),
                )
                rows = [(cid, 0, 0) for cid in practice_cards(col, deck)]
            has_math = False
            has_occlusions = False
            resources = set()
            for pos, (cid, did, odid) in enumerate(rows):
                if deck is None:
                    db.executemany(
                        "INSERT INTO members VALUES (?,?,?)",
                        (
                            (scope, pos, cid)
                            for scope in scopes[did] | scopes.get(odid, set())
                        ),
                    )
                card = col.get_card(cid)
                question, answer = portable_side(card, True), portable_side(card, False)
                db.execute(
                    "INSERT INTO cards VALUES (?, ?, ?, ?)",
                    (pos, card.ord, question, answer),
                )
                markup = question + answer
                has_math |= r"\(" in markup or r"\[" in markup
                has_occlusions |= (
                    "anki.imageOcclusion" in markup or "anki.setupImageCloze" in markup
                )
                resources.update(media_names(question))
                resources.update(media_names(answer))
            seen = set()
            while resources:
                name = resources.pop()
                if name in seen:
                    continue
                seen.add(name)
                asset = media / name
                if asset.is_symlink() or not asset.is_file():
                    continue
                data = asset.read_bytes()
                db.execute("INSERT INTO media VALUES (?, ?)", (name, data))
                if asset.suffix.lower() == ".css":
                    resources.update(
                        media_names(data.decode("utf-8", errors="replace"))
                    )
            web = aqt_data_path() / "web"
            runtime = []
            if has_math:
                runtime.append(web / "js/mathjax.js")
                runtime.extend(
                    p for p in (web / "js/vendor/mathjax").rglob("*") if p.is_file()
                )
            if has_occlusions:
                runtime.append(web / "js/reviewer.js")
            db.executemany(
                "INSERT INTO media VALUES (?, ?)",
                (
                    ("_anki/" + asset.relative_to(web).as_posix(), asset.read_bytes())
                    for asset in runtime
                ),
            )
        path.replace(destination)
