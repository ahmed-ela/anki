# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from pathlib import Path

from anki.cards import CardId
from anki.decks import DeckId
from aqt.practice import PracticeSession


def test_wrong_cards_wait_for_a_full_pass_and_resume_after_reopen(
    tmp_path: Path,
) -> None:
    checkpoint = tmp_path / "practice.sqlite"
    cards = [CardId(n) for n in (10, 20, 30)]
    deck = DeckId(1)
    session = PracticeSession(checkpoint, deck, cards)
    assert session.current() == (10, 1)
    session.answer(cards[0], 1, right=False)
    session.close()

    session = PracticeSession(checkpoint, deck, cards)
    assert session.current() == (20, 1)
    for cid, number, right in (
        (cards[1], 1, True),
        (cards[2], 1, False),
        (cards[0], 2, False),
        (cards[2], 2, True),
        (cards[0], 3, True),
    ):
        assert session.current() == (cid, number)
        session.answer(cid, number, right=right)
    assert session.current() is None
    session.close()
    fresh = PracticeSession(checkpoint, deck, cards)
    assert fresh.current() == (10, 1)
    fresh.close()


def test_removed_cards_do_not_survive_in_retry_passes(tmp_path: Path) -> None:
    cards = [CardId(10), CardId(20)]
    session = PracticeSession(tmp_path / "practice.sqlite", DeckId(1), cards)
    session.answer(cards[0], 1, right=False)
    session.prune(cards[1:])
    session.answer(cards[1], 1, right=True)
    assert session.current() is None
    session.close()
