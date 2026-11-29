import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import server


class ProgressFixture(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(server, "ROOT", Path(tmp)))
        self.enterContext(patch.object(server, "PAGE", 2))
        server.initialize()
        self.db = self.enterContext(closing(server.db_open()))
        with self.db:
            self.db.executemany("INSERT INTO libraries(id) VALUES(?)", [("A",), ("B",)])

    def exchange(self, rows=(), cursor=0, library="A"):
        with self.db:
            return server.reconcile(
                self.db, library, {"rows": list(rows), "cursor": cursor}
            )


class ProgressTests(ProgressFixture):
    def test_concurrent_grades_and_restarts_converge(self):
        self.exchange([[1, 0, 1, 2]])
        state = self.exchange([[1, 0, 2, 1]])
        self.assertEqual(state["rows"], [(1, 0, 2, 2)])
        self.assertEqual(self.exchange([[1, 0, 1, 2]]), state)
        self.exchange([[1, 1, 0, 1]])
        self.assertEqual(self.exchange([[1, 0, 2, 3]])["rows"], [(1, 1, 0, 1)])
        self.assertEqual(self.exchange(library="B")["rows"], [])

    def test_retries_and_interleaved_updates_can_be_paged_without_loss(self):
        self.exchange([[1, 0, 1, 1], [2, 0, 1, 1]])
        self.exchange([[3, 0, 1, 1]])
        first = self.exchange()
        self.assertTrue(first["more"])
        self.exchange([[1, 0, 2, 1]])
        last = self.exchange(cursor=first["cursor"])
        self.assertEqual(last["rows"], [(3, 0, 1, 1), (1, 0, 2, 1)])
        self.assertFalse(last["more"])

    def test_invalid_page_rolls_back_all_grades(self):
        with self.assertRaises(server.Problem):
            self.exchange([[1, 0, 2, 1], [2, -1, 2, 1]])
        self.assertEqual(self.exchange(), {"rows": [], "cursor": 0, "more": False})


class ReviewHistoryTests(ProgressFixture):
    def history(self, items=(), rows=(), since=0, library="A"):
        with self.db:
            return server.reconcile(
                self.db,
                library,
                dict(
                    rows=list(rows), cursor=0, history=list(items), historyCursor=since
                ),
            )

    def receipt(self, n):
        import uuid

        return dict(
            id=str(uuid.UUID(int=n)).upper(),
            deck=1,
            stamp=n,
            answer=dict(card=n, epoch=0, roundBefore=1, stageAfter=1, roundAfter=2),
        )

    def test_receipts_survive_retries_undo_and_device_changes(self):
        first = self.receipt(1)
        r = self.history([first], [[1, 0, 1, 2]])
        self.assertEqual(self.history()["history"], [first])
        consumed = dict(first, undone=1, undoStamp=3)
        r2 = self.history([consumed], [[1, 1, 1, 1]], since=r["historyCursor"])
        self.assertEqual(r2["history"], [consumed])
        self.assertEqual(
            self.history([first], since=r2["historyCursor"])["history"], []
        )
        self.assertEqual(self.history()["history"], [consumed])
        self.assertEqual(self.history(library="B")["history"], [])
        self.assertEqual(self.exchange()["rows"], [(1, 1, 1, 1)])

    def test_offline_undo_preserves_a_concurrent_grade(self):
        first = self.receipt(1)
        self.history([first], [[1, 0, 1, 2]])
        self.exchange([[1, 0, 2, 2]])
        response = self.history([dict(first, undone=1, undoStamp=2)], [[1, 1, 1, 1]])
        self.assertEqual(response["rows"], [(1, 2, 2, 2)])

    def test_history_pages_dont_omit_edits_and_invalid_receipt_rolls_back(self):
        first, second = (self.receipt(i) for i in (1, 2))
        with patch.object(server.review_history, "PAGE", 1):
            self.history([first])
            self.history([second])
            page = self.history()
            self.assertTrue(page["historyMore"])
            consumed = dict(first, undone=1, undoStamp=3)
            self.history([consumed])
            page = self.history(since=page["historyCursor"])
            self.assertEqual(page["history"], [second])
            self.assertEqual(
                self.history(since=page["historyCursor"])["history"], [consumed]
            )
        with self.assertRaises(server.Problem):
            self.history([dict(second, deck=3)], [[3, 0, 2, 1]])
        self.assertEqual(self.exchange()["rows"], [])
