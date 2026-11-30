# Copyright: Ankitects Pty Ltd and contributors
# License: GNU AGPL, version 3 or later; http://www.gnu.org/licenses/agpl.html

from pathlib import Path

STUDY_TAPS = Path(__file__).with_name("study-tap.js").read_text(encoding="utf-8")
