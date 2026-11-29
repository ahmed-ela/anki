# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

from anki.cards import CardId
from anki.collection import Collection
from anki.decks import DeckId
from aqt.practice import PracticeSession, deck_counts, overview_counts, practice_cards


@pytest.fixture
def collection(tmp_path: Path) -> Iterator[Collection]:
    col = Collection(str(tmp_path / "test.anki2"))
    yield col
    col.close()


def add_cards(col: Collection, deck: DeckId, number: int) -> list[CardId]:
    cards = []
    for i in range(number):
        note = col.new_note(col.models.current())
        note.fields[0] = str(i)
        col.add_note(note, deck)
        cards.append(note.cards()[0].id)
    return cards


def test_counts_follow_display_grades_and_full_passes(collection: Collection) -> None:
    col = collection
    deck = col.decks.get_current_id()
    a, b, c = add_cards(col, deck, 3)
    assert overview_counts(col) == (3, 0, 0)
    with closing(PracticeSession(col, deck)) as session:
        assert session.current() == (a, 1)
        session.mark_seen(a)
        assert session.counts() == (2, 1, 0)
    with closing(PracticeSession(col, deck)) as session:
        session.mark_seen(a)
        session.answer(a, 1, right=False)
        assert session.counts() == (2, 1, 0)
        for cid, number, right, after in (
            (b, 1, True, (1, 1, 1)),
            (c, 1, False, (0, 2, 1)),
            (a, 2, False, (0, 2, 1)),
            (c, 2, True, (0, 1, 2)),
            (a, 3, True, (0, 0, 3)),
        ):
            assert session.current() == (cid, number)
            session.mark_seen(cid)
            session.answer(cid, number, right=right)
            assert session.counts() == after
            assert overview_counts(col) == after
    assert deck_counts(col, col.sched.deck_due_tree())[deck] == (0, 0, 3)
    with closing(PracticeSession(col, deck)) as fresh:
        assert fresh.current() == (a, 1)
        assert fresh.counts() == (3, 0, 0)


def test_child_progress_rolls_up_and_inactive_cards_are_excluded(
    collection: Collection,
) -> None:
    col = collection
    parent = col.decks.id("Parent")
    child = col.decks.id("Parent::Child")
    assert parent is not None and child is not None
    a, b = add_cards(col, child, 2)
    add_cards(col, parent, 1)
    with closing(PracticeSession(col, parent)) as session:
        session.mark_seen(a)
        session.answer(a, 1, right=True)
    with closing(PracticeSession(col, child)) as session:
        assert session.current() == (b, 1)
        session.mark_seen(b)
        session.answer(b, 1, right=False)
        col.sched.suspend_cards([b])
        session.prune(practice_cards(col, child))
        assert session.current() is None
        assert session.counts() == (0, 0, 1)
    counts = deck_counts(col, col.sched.deck_due_tree())
    assert counts[parent] == (1, 0, 1)
    assert counts[child] == (0, 0, 1)


def test_old_checkpoint_recovers_misses_and_correct_answers(
    collection: Collection,
) -> None:
    col = collection
    deck = col.decks.get_current_id()
    a, _, c = add_cards(col, deck, 3)
    with (
        closing(sqlite3.connect(Path(col.path).with_suffix(".practice.sqlite"))) as old,
        old,
    ):
        old.execute(
            "CREATE TABLE pending (deck INTEGER, card INTEGER, pass INTEGER, position INTEGER, PRIMARY KEY(deck, card))"
        )
        old.executemany(
            "INSERT INTO pending VALUES (?, ?, ?, ?)",
            [(deck, a, 2, 0), (deck, c, 1, 2)],
        )
    assert overview_counts(col) == (1, 1, 1)
    with closing(PracticeSession(col, deck)) as session:
        assert session.current() == (c, 1)


def test_sync_callback_refreshes_browser_after_remote_progress(
    collection: Collection, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import Future
    from types import SimpleNamespace
    from unittest.mock import Mock

    from aqt import practice_sync

    def run(task, callback, **kwargs):
        result = Future()
        result.set_result(task())
        callback(result)

    browser = Mock()
    window = SimpleNamespace(
        col=collection,
        state="deckBrowser",
        deckBrowser=browser,
        taskman=SimpleNamespace(run_in_background=run),
    )
    manager = practice_sync.PracticeSync.__new__(practice_sync.PracticeSync)
    manager.mw = window
    manager.folder = Path(collection.path).parent
    manager.active = True
    manager.busy = False
    manager.config = {"library": "test"}
    manager.edit_generation = 0
    manager.last_catalog = 0
    monkeypatch.setattr(practice_sync, "exchange", lambda *args: True)
    monkeypatch.setattr(practice_sync, "prepare", lambda *args: None)
    manager.tick()
    browser.refresh.assert_called_once_with()
    assert not manager.busy
    assert manager.message == "Up to date"


def test_persistent_undo_is_scoped_to_the_studied_deck(collection: Collection) -> None:
    col = collection
    parent = col.decks.id("Undo parent")
    child = col.decks.id("Undo parent::Child")
    assert parent and child
    a, b = add_cards(col, child, 2)
    with closing(PracticeSession(col, parent)) as study:
        study.mark_seen(a)
        study.answer(a, 1, right=False)
        study.mark_seen(b)
        first = study.last_answer()
        assert first
        study.answer(b, 1, right=True)
        study.mark_seen(a)
        study.answer(a, 2, right=True)
    with closing(PracticeSession(col, child, restart_if_complete=False)) as other:
        assert other.last_answer() is None
    with closing(PracticeSession(col, parent, restart_if_complete=False)) as study:
        latest = study.last_answer()
        assert latest and not study.undo(first) and study.undo(latest)
        assert study.current() == (a, 2)
        second = study.last_answer()
        assert second and study.undo(second)
        assert study.current() == (b, 1)
        assert study.undo(first)
        assert study.current() == (a, 1)
        assert study.counts() == (1, 1, 0)
        assert study.last_answer() is None
