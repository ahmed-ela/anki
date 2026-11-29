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
    if db.execute("PRAGMA user_version").fetchone()[0] >= 2:
        return db
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version >= 2:
                return db
            if version == 0:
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
            db.execute("""CREATE TABLE card_state(card INTEGER PRIMARY KEY, epoch INTEGER NOT NULL,
                stage INTEGER NOT NULL, round INTEGER NOT NULL, dirty INTEGER NOT NULL)""")
            db.execute("""INSERT INTO card_state
                SELECT p.card,0,p.done+1,coalesce(max(q.pass),1),1 FROM progress p
                LEFT JOIN pending q ON q.card=p.card GROUP BY p.card""")
            db.execute("CREATE INDEX dirty_cards ON card_state(card) WHERE dirty=1")
            db.execute(
                "CREATE TABLE sync_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute("PRAGMA user_version=2")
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
        states = dict(db.execute("SELECT card, stage-1 FROM card_state WHERE stage>0"))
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
        states = dict(db.execute("SELECT card, stage-1 FROM card_state WHERE stage>0"))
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
            if restart_if_complete and cards and self.counts().done == len(cards):
                self.db.execute("""UPDATE card_state SET epoch=epoch+1,stage=0,round=1,dirty=1
                    WHERE card IN (SELECT card FROM eligible)""")

    def prune(self, eligible: list[CardId]) -> None:
        self._sync(eligible, restart_if_complete=False)

    def counts(self) -> PracticeCounts:
        return PracticeCounts(
            *self.db.execute("""SELECT count(*) FILTER (WHERE coalesce(s.stage,0)=0),
            count(*) FILTER (WHERE s.stage=1), count(*) FILTER (WHERE s.stage=2)
            FROM eligible e LEFT JOIN card_state s ON s.card=e.card""").fetchone()
        )

    def mark_seen(self, card: CardId) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO card_state VALUES (?,0,1,1,1)
                ON CONFLICT(card) DO UPDATE SET stage=1,dirty=1 WHERE stage=0""",
                (card,),
            )

    def current(self) -> tuple[CardId, int] | None:
        return self.db.execute("""SELECT e.card,coalesce(s.round,1) AS visit FROM eligible e
            LEFT JOIN card_state s ON s.card=e.card WHERE coalesce(s.stage,0)<2
            ORDER BY visit, e.position LIMIT 1""").fetchone()

    def answer(self, card: CardId, pass_number: int, *, right: bool) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO card_state VALUES (?,0,?,?,1)
                ON CONFLICT(card) DO UPDATE SET stage=excluded.stage,round=excluded.round,dirty=1
                WHERE stage<2 AND round=?""",
                (
                    card,
                    2 if right else 1,
                    pass_number if right else pass_number + 1,
                    pass_number,
                ),
            )

    def discard(self, card: CardId) -> None:
        with self.db:
            self.db.execute("DELETE FROM eligible WHERE card=?", (card,))

    def close(self) -> None:
        self.db.close()
