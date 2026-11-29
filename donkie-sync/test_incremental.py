import gzip
import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import incremental
import server


class IncrementalLibraryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(server, "ROOT", root))
        server.initialize()
        account = self.enterContext(closing(server.db_open()))
        source = root / "legacy.sqlite"
        with closing(sqlite3.connect(source)) as db, db:
            db.executescript("""
            CREATE TABLE deck(name,id); INSERT INTO deck VALUES('donkie','library');
            CREATE TABLE decks(id INTEGER PRIMARY KEY,name); INSERT INTO decks VALUES(5,'Deck');
            CREATE TABLE cards(position INTEGER PRIMARY KEY,ordinal,question,answer);
            INSERT INTO cards VALUES(0,0,'a','A'),(1,0,'b','B');
            CREATE TABLE members(deck,position,card,PRIMARY KEY(deck,position)) WITHOUT ROWID;
            INSERT INTO members VALUES(5,0,100),(5,1,200);
            CREATE TABLE media(name TEXT PRIMARY KEY,data BLOB);
            """)
        packed = gzip.compress(source.read_bytes())
        base = sha256(packed).hexdigest()
        folder = root / "library"
        folder.mkdir()
        (folder / base).write_bytes(packed)
        with account:
            account.execute(
                "INSERT INTO libraries(id,package,size) VALUES(?,?,?)",
                ("library", base, len(packed)),
            )
        self.content = self.enterContext(
            closing(
                incremental.connection(
                    incremental.seed(folder, "library", base, 1024**3)
                )
            )
        )
        self.content.execute("ATTACH ? AS progress", (str(root / "sync.sqlite"),))
        self.account = account

    def test_card_edit_is_visible_in_every_deck_without_changing_other_card_versions(
        self,
    ):
        db = self.content
        with db:
            db.execute("INSERT INTO decks VALUES(6,'Also contains card 100')")
            db.execute("INSERT INTO scopes VALUES(6,0)")
            db.execute("INSERT INTO members VALUES(6,0,100)")
            incremental.apply(
                db,
                dict(
                    dropCards=[],
                    cards=[[100, 0, "updated", "A"]],
                    dropDecks=[],
                    decks=[],
                    media=[],
                ),
                0,
            )
        self.assertEqual(
            incremental.card_rows(db, [100, 200]),
            [(100, 1, 0, "updated", "A"), (200, 0, 0, "b", "B")],
        )
        changed = incremental.index(db, "library", 1, 0, 0, 0)
        self.assertEqual({r[0] for r in changed["decks"]}, {5, 6})

    def test_grade_changes_only_refresh_the_relevant_counters(self):
        with self.account:
            server.reconcile(
                self.account, "library", dict(cursor=0, rows=[[200, 0, 2, 1]])
            )
        page = incremental.index(self.content, "library", 0, 0, 1, 0)
        self.assertEqual(page["decks"], [(5, "Deck", 0, 2, 0, 1)])
        self.assertEqual(
            incremental.index(self.content, "library", 0, 0, 1, 1)["decks"], []
        )

    def test_removed_decks_and_media_invalidate_previous_and_migrated_caches(self):
        with self.content:
            incremental.apply(
                self.content,
                dict(
                    dropCards=[],
                    cards=[],
                    dropDecks=[5],
                    decks=[],
                    media=[["old.png", ""]],
                ),
                0,
            )
        for cursor in [-1, 0]:
            result = incremental.index(self.content, "library", 1, cursor, 0, 0)
            self.assertEqual(result["deleted"], [5])
            self.assertEqual(result["assets"], ["old.png"])

    def test_large_commits_are_atomic_and_retries_reuse_the_revision(self):
        db = self.content
        base = db.execute("SELECT base FROM version").fetchone()[0]
        root = server.ROOT
        blobs = root / "library" / "objects"
        blobs.mkdir()

        def part(cid):
            payload = dict(
                native={},
                cards=[[cid, 0, "Change", "Answer"]],
                dropCards=[],
                decks=[],
                dropDecks=[],
                media=[],
            )
            zipped = gzip.compress(incremental.encode(payload))
            digest = sha256(zipped).hexdigest()
            return digest, zipped

        first, second = part(100), part(200)
        (blobs / first[0]).write_bytes(first[1])
        header = gzip.compress(
            incremental.encode(dict(seq=0, base=base, parts=[first[0], second[0]]))
        )
        with self.assertRaises(incremental.ContentError):
            incremental.commit(db, root, blobs, base, header, 2**30)
        self.assertEqual(incremental.card_rows(db, [100])[0][3], "a")
        (blobs / second[0]).write_bytes(second[1])
        for _ in range(2):
            self.assertEqual(
                incremental.commit(db, root, blobs, base, header, 2**30), 1
            )
        self.assertEqual(
            db.execute("SELECT count(*) FROM history_parts").fetchone(), (2,)
        )
        self.assertEqual(
            [row[1] for row in incremental.card_rows(db, [100, 200])], [1, 1]
        )
