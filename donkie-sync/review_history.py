"""Incremental, account-scoped answer receipts exchanged alongside card progress."""

import json
import uuid

PAGE = 100


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS review_history(
        library TEXT NOT NULL REFERENCES libraries(id), id TEXT NOT NULL, rev INTEGER NOT NULL,
        body TEXT NOT NULL, PRIMARY KEY(library,id))""")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS review_changes ON review_history(library,rev)"
    )


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def change_valid(change, reveal=False):
    if not isinstance(change, dict) or set(change) != {
        "card",
        "epoch",
        "roundBefore",
        "stageAfter",
        "roundAfter",
    }:
        return False
    stage = change["stageAfter"]
    return (
        integer(change["card"], 1, 2**63 - 1)
        and integer(change["epoch"], 0, 2**53 - 1)
        and integer(change["roundBefore"], 1, 2**31 - 1)
        and integer(change["roundAfter"], 1, 2**31 - 1)
        and integer(stage, 1, 1 if reveal else 2)
        and change["roundAfter"]
        == change["roundBefore"] + int(not reveal and stage == 1)
    )


def validate(item):
    required = {"id", "deck", "stamp", "answer"}
    if not isinstance(item, dict) or not required <= item.keys() <= required | {
        "newlySeen",
        "undone",
        "unseen",
        "undoStamp",
    }:
        raise ValueError("Invalid answer receipt")
    uid = item["id"]
    if not isinstance(uid, str) or str(uuid.UUID(uid)).upper() != uid:
        raise ValueError("Invalid answer ID")
    if not (
        integer(item["deck"], 1, 2**63 - 1)
        and integer(item["stamp"], 1, 2**62 - 1)
        and change_valid(item["answer"])
    ):
        raise ValueError("Invalid answer")
    reveal = item.get("newlySeen")
    if reveal is not None and (
        not change_valid(reveal, True) or reveal["card"] == item["answer"]["card"]
    ):
        raise ValueError("Invalid following card")
    for key, source in (("undone", item["answer"]), ("unseen", reveal)):
        if key in item and not (
            source and integer(item[key], source["epoch"] + 1, 2**53 - 1)
        ):
            raise ValueError("Invalid undo version")
    if ("undone" in item) != ("undoStamp" in item) or (
        "undoStamp" in item
        and not integer(item["undoStamp"], item["stamp"] + 1, 2**62 - 1)
    ):
        raise ValueError("Invalid undo timestamp")
    if "unseen" in item and "undone" not in item:
        raise ValueError("Missing undo")


def exchange(db, library, request):
    cursor = request["historyCursor"]
    items = request.get("history", [])
    if (
        not integer(cursor, 0, 2**63 - 1)
        or not isinstance(items, list)
        or len(items) > PAGE
    ):
        raise ValueError("Invalid history page")
    head = db.execute(
        "SELECT coalesce(max(rev),0) FROM review_history WHERE library=?", (library,)
    ).fetchone()[0]
    if cursor > head:
        raise ValueError("History cursor belongs to another library")
    protected = {}

    def protect(change, version):
        current = db.execute(
            "SELECT epoch,stage,round FROM states WHERE library=? AND card=?",
            (library, change["card"]),
        ).fetchone()
        if (
            current
            and current[0] == version - 1
            and (current[1] > change["stageAfter"] or current[2] > change["roundAfter"])
        ):
            protected[change["card"]] = [
                change["card"],
                version + 1,
                current[1],
                current[2],
            ]
            return True
        return False

    for item in items:
        validate(item)
        row = db.execute(
            "SELECT body FROM review_history WHERE library=? AND id=?",
            (library, item["id"]),
        ).fetchone()
        old = json.loads(row[0]) if row else {}
        if row:
            if any(old[k] != item[k] for k in ("id", "deck", "stamp", "answer")):
                raise ValueError("Answer ID already used")
            merged = dict(old)
            if item.get("newlySeen"):
                if old.get("newlySeen", item["newlySeen"]) != item["newlySeen"]:
                    raise ValueError("Following card already recorded")
                merged["newlySeen"] = item["newlySeen"]
            for key in ("undone", "unseen", "undoStamp"):
                if key in item:
                    merged[key] = max(old.get(key, 0), item[key])
            if merged == old:
                continue
            item = merged
        if item.get("undone", 0) > old.get("undone", 0):
            protect(item["answer"], item["undone"])
        if item.get("unseen", 0) > old.get("unseen", 0):
            protect(item["newlySeen"], item["unseen"])
        head += 1
        db.execute(
            "INSERT OR REPLACE INTO review_history VALUES(?,?,?,?)",
            (library, item["id"], head, json.dumps(item, separators=(",", ":"))),
        )
    rows = db.execute(
        "SELECT rev,body FROM review_history WHERE library=? AND rev>? ORDER BY rev LIMIT ?",
        (library, cursor, PAGE),
    ).fetchall()
    cursor = rows[-1][0] if rows else head
    return {
        "history": [json.loads(row[1]) for row in rows],
        "historyCursor": cursor,
        "historyMore": cursor < head,
    }, protected
