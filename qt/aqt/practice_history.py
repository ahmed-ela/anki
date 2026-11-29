# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html
"""Durable per-deck answer receipts. Callers commit changes with card progress."""

import json
import sqlite3
import time
from uuid import uuid4


def initialize(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS review_history(id TEXT PRIMARY KEY,
        deck INTEGER NOT NULL,stamp INTEGER NOT NULL,body TEXT NOT NULL,dirty INTEGER NOT NULL)""")
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_stack ON review_history(deck,stamp DESC,id DESC) WHERE json_extract(body,'$.undone') IS NULL"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_clock ON review_history(coalesce(json_extract(body,'$.undoStamp'),stamp))"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_latest ON review_history(deck,coalesce(json_extract(body,'$.undoStamp'),stamp) DESC,id DESC)"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_dirty ON review_history(dirty) WHERE dirty=1"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_reverted ON review_history(json_extract(body,'$.answer.card'),json_extract(body,'$.undone'))"
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS review_unseen ON review_history(json_extract(body,'$.newlySeen.card'),json_extract(body,'$.unseen'))"
    )


def save(db, entry, dirty=True):
    db.execute(
        "INSERT OR REPLACE INTO review_history VALUES(?,?,?,?,?)",
        (
            entry["id"],
            entry["deck"],
            entry["stamp"],
            json.dumps(entry, separators=(",", ":"), sort_keys=True),
            int(dirty),
        ),
    )


def valid_epoch(db, change, epoch):
    base = change["epoch"]
    if epoch == base:
        return True
    if epoch < base:
        return False
    # A later undo can restore an older grade. A restart or unrelated reset
    # leaves a gap in this chain and must invalidate the old receipt.
    count = db.execute(
        """SELECT count(*) FROM (
        SELECT json_extract(body,'$.undone') FROM review_history WHERE json_extract(body,'$.answer.card')=?
        AND json_extract(body,'$.undone') BETWEEN ? AND ? UNION
        SELECT json_extract(body,'$.unseen') FROM review_history WHERE json_extract(body,'$.newlySeen.card')=?
        AND json_extract(body,'$.unseen') BETWEEN ? AND ?)""",
        (change["card"], base + 1, epoch) * 2,
    ).fetchone()[0]
    return count == epoch - base


def head(db, deck, eligible=None):
    for body, epoch in db.execute(
        """SELECT h.body,s.epoch FROM review_history h JOIN card_state s
        ON s.card=json_extract(h.body,'$.answer.card') WHERE h.deck=? AND json_extract(h.body,'$.undone') IS NULL
        AND s.stage=json_extract(h.body,'$.answer.stageAfter') AND s.round=json_extract(h.body,'$.answer.roundAfter')
        ORDER BY h.stamp DESC,h.id DESC""",
        (deck,),
    ):
        entry = json.loads(body)
        if (eligible is None or eligible(entry["answer"]["card"])) and valid_epoch(
            db, entry["answer"], epoch
        ):
            return entry
    return None


def next_stamp(db):
    clock = db.execute(
        "SELECT coalesce(max(coalesce(json_extract(body,'$.undoStamp'),stamp)),0) FROM review_history"
    ).fetchone()[0]
    return max(time.time_ns() // 1000, clock + 1)


def restored_card(db, deck):
    latest = db.execute(
        """SELECT body FROM review_history WHERE deck=? ORDER BY coalesce(json_extract(body,'$.undoStamp'),stamp) DESC,id DESC LIMIT 1""",
        (deck,),
    ).fetchone()
    if latest:
        entry = json.loads(latest[0])
        if epoch := entry.get("undone"):
            card = entry["answer"]["card"]
            if db.execute(
                "SELECT 1 FROM card_state WHERE card=? AND epoch=? AND stage=1 AND round=?",
                (card, epoch, entry["answer"]["roundBefore"]),
            ).fetchone():
                return card
    return 0


def grade(db, deck, card, rnd, right):
    stage, after = (2, rnd) if right else (1, rnd + 1)
    row = db.execute(
        """UPDATE card_state SET stage=?,round=?,dirty=1
        WHERE card=? AND stage=1 AND round=? RETURNING epoch""",
        (stage, after, card, rnd),
    ).fetchone()
    if not row:
        return None
    stamp = next_stamp(db)
    entry = dict(
        id=str(uuid4()).upper(),
        deck=deck,
        stamp=stamp,
        answer=dict(
            card=card, epoch=row[0], roundBefore=rnd, stageAfter=stage, roundAfter=after
        ),
    )
    save(db, entry)
    return entry["id"]


def seen(db, card, following=None):
    row = db.execute(
        """INSERT INTO card_state VALUES(?,0,1,1,1) ON CONFLICT(card) DO UPDATE SET stage=1,dirty=1 WHERE stage=0
        RETURNING epoch,round""",
        (card,),
    ).fetchone()
    if row and following:
        receipt = db.execute(
            "SELECT body FROM review_history WHERE id=?", (following,)
        ).fetchone()
        if receipt:
            entry = json.loads(receipt[0])
            if (
                "undone" not in entry
                and "newlySeen" not in entry
                and entry["answer"]["card"] != card
            ):
                entry["newlySeen"] = dict(
                    card=card,
                    epoch=row[0],
                    roundBefore=row[1],
                    stageAfter=1,
                    roundAfter=row[1],
                )
                save(db, entry)


def undo(db, deck, expected, eligible=None):
    entry = head(db, deck, eligible)
    if not entry or entry["id"] != expected:
        return False

    def restore(change, stage):
        row = db.execute(
            "SELECT epoch FROM card_state WHERE card=? AND stage=? AND round=?",
            (change["card"], change["stageAfter"], change["roundAfter"]),
        ).fetchone()
        if not row or not valid_epoch(db, change, row[0]):
            return None
        db.execute(
            "UPDATE card_state SET epoch=epoch+1,stage=?,round=?,dirty=1 WHERE card=?",
            (stage, change["roundBefore"], change["card"]),
        )
        return row[0] + 1

    entry["undone"] = restore(entry["answer"], 1)
    if entry["undone"] is None:
        return False
    entry["undoStamp"] = next_stamp(db)
    if reveal := entry.get("newlySeen"):
        if epoch := restore(reveal, 0):
            entry["unseen"] = epoch
    save(db, entry)
    return True


def outgoing(db):
    return [
        json.loads(body)
        for (body,) in db.execute(
            "SELECT body FROM review_history WHERE dirty=1 ORDER BY stamp,id LIMIT 100"
        )
    ]


def merge(db, incoming, sent):
    for item in sent:
        db.execute(
            "UPDATE review_history SET dirty=0 WHERE id=? AND body=?",
            (item["id"], json.dumps(item, separators=(",", ":"), sort_keys=True)),
        )
    changed = False
    for item in incoming:
        row = db.execute(
            "SELECT body,dirty FROM review_history WHERE id=?", (item["id"],)
        ).fetchone()
        if row:
            old = json.loads(row[0])
            merged = {**old, **item}
            for key in ("undone", "unseen", "undoStamp"):
                if key in old:
                    merged[key] = max(old[key], merged[key])
            if merged == old:
                continue
            item = merged
        save(db, item, bool(row and row[1]))
        changed = True
    return changed
