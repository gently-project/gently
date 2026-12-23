"""A reporter that has not switched on is not an empty field.

2026-10-21, four nuclear-marker embryos imaged as role ``test``: the reporter
detector read "no puncta" five rounds running, the orchestrator filed each
reading as ``no_object``, and the role's patience for empty fields stopped
three of the four embryos as "likely hatched / out of FOV". They were there.
"""

from __future__ import annotations

import re
from pathlib import Path

from gently.organisms.celegans.questions import reporter_answer

ORCH = (
    Path(__file__).resolve().parents[1] / "gently" / "app" / "orchestration" / "timelapse.py"
).read_text(encoding="utf-8")


def _answer(level, hatched):
    return reporter_answer({"intensity_level": level, "has_hatched": hatched})


def test_a_dark_reporter_is_no_signal_never_no_object():
    assert _answer("NONE", False) == "no_signal"
    for level in ("NONE", "WEAK", "MEDIUM", "STRONG", "SATURATING", "UNCERTAIN", None, "odd"):
        assert _answer(level, False) != "no_object", level


def test_the_other_readings_keep_their_words():
    assert _answer("SATURATING", False) == "lit_up_saturating"
    assert _answer("MEDIUM", False) == "lit_up"
    assert _answer("STRONG", False) == "lit_up"
    assert _answer("WEAK", False) == "weak_signal"
    assert _answer("UNCERTAIN", False) == "uncertain"
    assert _answer("NONE", True) == "hatched"
    assert _answer(None, False) == "unknown"


def test_only_the_stage_question_counts_empty_fields():
    """The counter lives in one function, and only a stage reading reaches it."""
    assert ORCH.count("consecutive_no_object += 1") == 1
    start = ORCH.index("def _count_empty_fields(")
    assert "consecutive_no_object += 1" in ORCH[start : ORCH.index("    def ", start + 10)]
    assert re.search(
        r"if is_stage:\n(?:.*\n)*?\s*self\._count_empty_fields\(embryo_state, answer, timepoint\)"
        r"\n\s*elif question\.detector:",
        ORCH,
    )
    assert ORCH.count("self._count_empty_fields(") == 1
