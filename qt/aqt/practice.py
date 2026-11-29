# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from anki.cards import CardId
from anki.collection import Collection
from anki.decks import DeckId, DeckTreeNode
from anki.utils import ids2str


def practice_cards(col: Collection, deck_id: DeckId) -> list[CardId]:
    decks = ids2str(col.decks.deck_and_child_ids(deck_id))
    # Include cards temporarily moved to a filtered deck in their home deck too.
    return col.db.list(f"""
        SELECT id FROM cards WHERE queue >= 0 AND (did IN {decks} OR odid IN {decks})
        ORDER BY (type = 0) DESC, CASE WHEN type = 0 THEN due END, id
    """)


class PracticeCounts(NamedTuple):
    new: int
    learning: int
    done: int


def open_practice_db(col: Collection) -> sqlite3.Connection:
    db = sqlite3.connect(Path(col.path).with_suffix(".practice.sqlite"))
    if db.execute("PRAGMA user_version").fetchone()[0]:
        return db
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0]:
                return db
            db.execute("""CREATE TABLE IF NOT EXISTS pending (
                deck INTEGER, card INTEGER, pass INTEGER, position INTEGER,
                PRIMARY KEY (deck, card))""")
            db.execute("""CREATE INDEX IF NOT EXISTS practice_order
                ON pending (deck, pass, position)""")
            db.execute("CREATE INDEX IF NOT EXISTS pending_card ON pending(card)")
            db.execute(
                "CREATE TABLE progress (card INTEGER PRIMARY KEY, done INTEGER NOT NULL)"
            )
            # Old sessions removed correct cards from the queue. Recover those
            # completions where a deck still has a checkpoint. A pending card
            # in any overlapping deck takes precedence over an inferred result.
            for (deck,) in db.execute("SELECT DISTINCT deck FROM pending"):
                if col.decks.get(deck, default=False):
                    db.executemany(
                        """INSERT OR IGNORE INTO progress
                        SELECT ?, 1 WHERE NOT EXISTS (SELECT 1 FROM pending WHERE card=?)""",
                        ((cid, cid) for cid in practice_cards(col, deck)),
                    )
            db.execute(
                "INSERT OR IGNORE INTO progress SELECT card, 0 FROM pending WHERE pass>1"
            )
            db.execute("PRAGMA user_version=1")
        return db
    except BaseException:
        db.close()
        raise


def deck_counts(col: Collection, tree: DeckTreeNode) -> dict[int, PracticeCounts]:
    # A filtered card belongs to both its temporary deck and its home deck.
    # Count it only once in each common ancestor.
    ancestors: dict[int, set[int]] = {}

    def visit(node: DeckTreeNode, parents: set[int]) -> None:
        for child in node.children:
            lineage = parents | {child.deck_id}
            ancestors[child.deck_id] = lineage
            visit(child, lineage)

    visit(tree, set())
    counts = {did: [0, 0, 0] for did in ancestors}
    with closing(open_practice_db(col)) as db:
        states = dict(db.execute("SELECT card, done FROM progress"))
    # Group by the membership pair before rolling up to each ancestor.
    groups: dict[tuple[int, int], list[int]] = {}
    for card, did, odid in col.db.all(
        "SELECT id, did, odid FROM cards WHERE queue >= 0"
    ):
        group = groups.get((did, odid))
        if group is None:
            group = groups[did, odid] = [0, 0, 0]
        group[states.get(card, -1) + 1] += 1
    for (did, odid), group in groups.items():
        for parent in ancestors.get(did, set()) | ancestors.get(odid, set()):
            for index, value in enumerate(group):
                counts[parent][index] += value
    return {did: PracticeCounts(*values) for did, values in counts.items()}


def overview_counts(col: Collection) -> PracticeCounts:
    cards = practice_cards(col, col.decks.get_current_id())
    with closing(open_practice_db(col)) as db:
        states = dict(db.execute("SELECT card, done FROM progress"))
    counts = [0, 0, 0]
    for cid in cards:
        counts[states.get(cid, -1) + 1] += 1
    return PracticeCounts(*counts)


class PracticeSession:
    """A local checkpoint, independent of the collection's scheduling data."""

    def __init__(self, col: Collection, deck_id: DeckId) -> None:
        self.db = open_practice_db(col)
        self.deck_id = deck_id
        self.db.execute(
            "CREATE TEMP TABLE eligible (card INTEGER PRIMARY KEY, position INTEGER)"
        )
        self._sync(practice_cards(col, deck_id), restart_if_complete=True)

    def _sync(self, cards: list[CardId], *, restart_if_complete: bool) -> None:
        with self.db:
            self.db.execute("DELETE FROM eligible")
            self.db.executemany(
                "INSERT INTO eligible VALUES (?, ?)",
                ((cid, position) for position, cid in enumerate(cards)),
            )
            self.db.execute(
                "DELETE FROM pending WHERE deck=? AND card NOT IN (SELECT card FROM eligible)",
                (self.deck_id,),
            )
            if restart_if_complete and self.counts().done == len(cards):
                self.db.execute(
                    "DELETE FROM progress WHERE card IN (SELECT card FROM eligible)"
                )
            self.db.execute(
                """INSERT OR IGNORE INTO pending (deck, card, pass, position)
                SELECT ?, e.card, 1, e.position FROM eligible e
                LEFT JOIN progress p ON p.card=e.card WHERE p.done IS NOT 1""",
                (self.deck_id,),
            )

    def prune(self, eligible: list[CardId]) -> None:
        self._sync(eligible, restart_if_complete=False)

    def counts(self) -> PracticeCounts:
        return PracticeCounts(
            *self.db.execute("""SELECT count(*) FILTER (WHERE p.done IS NULL),
            count(*) FILTER (WHERE p.done=0), count(*) FILTER (WHERE p.done=1)
            FROM eligible e LEFT JOIN progress p ON p.card=e.card""").fetchone()
        )

    def mark_seen(self, card: CardId) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO progress VALUES (?, 0)", (card,))

    def current(self) -> tuple[CardId, int] | None:
        return self.db.execute(
            "SELECT card, pass FROM pending WHERE deck=? ORDER BY pass, position, card LIMIT 1",
            (self.deck_id,),
        ).fetchone()

    def answer(self, card: CardId, pass_number: int, *, right: bool) -> None:
        with self.db:
            if right:
                answered = self.db.execute(
                    "DELETE FROM pending WHERE deck=? AND card=? AND pass=?",
                    (self.deck_id, card, pass_number),
                )
                if answered.rowcount:
                    self.db.execute(
                        "INSERT OR REPLACE INTO progress VALUES (?, 1)", (card,)
                    )
                    self.db.execute("DELETE FROM pending WHERE card=?", (card,))
            else:
                advanced = self.db.execute(
                    "UPDATE pending SET pass=pass+1 WHERE deck=? AND card=? AND pass=?",
                    (self.deck_id, card, pass_number),
                )
                if advanced.rowcount:
                    self.db.execute(
                        "INSERT OR IGNORE INTO progress VALUES (?, 0)", (card,)
                    )

    def discard(self, card: CardId) -> None:
        with self.db:
            self.db.execute("DELETE FROM pending WHERE card=?", (card,))
            self.db.execute("DELETE FROM eligible WHERE card=?", (card,))
            self.db.execute("DELETE FROM progress WHERE card=?", (card,))

    def close(self) -> None:
        self.db.close()
