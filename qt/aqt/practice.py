# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from __future__ import annotations

import sqlite3
from pathlib import Path

from anki.cards import CardId
from anki.collection import Collection
from anki.decks import DeckId
from anki.utils import ids2str


def practice_cards(col: Collection, deck_id: DeckId) -> list[CardId]:
    decks = ids2str(col.decks.deck_and_child_ids(deck_id))
    # Include cards temporarily moved to a filtered deck in their home deck too.
    return col.db.list(f"""
        SELECT id FROM cards WHERE queue >= 0 AND (did IN {decks} OR odid IN {decks})
        ORDER BY (type = 0) DESC, CASE WHEN type = 0 THEN due END, id
    """)


class PracticeSession:
    """A local checkpoint, independent of the collection's scheduling data."""

    def __init__(self, path: Path, deck_id: DeckId, cards: list[CardId]) -> None:
        self.db = sqlite3.connect(path)
        self.deck_id = deck_id
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS pending (
                deck INTEGER, card INTEGER, pass INTEGER, position INTEGER,
                PRIMARY KEY (deck, card))""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS practice_order
                ON pending (deck, pass, position)""")
            if self.current():
                self.prune(cards)
            else:
                self.db.executemany(
                    "INSERT INTO pending VALUES (?, ?, 1, ?)",
                    ((deck_id, card, index) for index, card in enumerate(cards)),
                )

    def prune(self, eligible: list[CardId]) -> None:
        remaining = self.db.execute(
            "SELECT card FROM pending WHERE deck=?", (self.deck_id,)
        )
        removed = {row[0] for row in remaining}.difference(eligible)
        with self.db:
            self.db.executemany(
                "DELETE FROM pending WHERE deck=? AND card=?",
                ((self.deck_id, card) for card in removed),
            )

    def current(self) -> tuple[CardId, int] | None:
        return self.db.execute(
            "SELECT card, pass FROM pending WHERE deck=? ORDER BY pass, position LIMIT 1",
            (self.deck_id,),
        ).fetchone()

    def answer(self, card: CardId, pass_number: int, *, right: bool) -> None:
        update = "DELETE FROM pending" if right else "UPDATE pending SET pass=pass+1"
        with self.db:
            self.db.execute(
                f"{update} WHERE deck=? AND card=? AND pass=?",
                (self.deck_id, card, pass_number),
            )

    def close(self) -> None:
        self.db.close()
