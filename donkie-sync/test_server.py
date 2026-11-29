import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import server


class ProgressTests(unittest.TestCase):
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
