"""How a worm run words perception's questions.

What can be asked is perception's (``gently_perception.tasks``), and the
harness lists it (``gently.harness.questions``). Left here: the label a
question goes by, and the answer a reporter's findings amount to.
"""

from dataclasses import replace

from gently.harness.questions import REGISTRY, register


def reporter_answer(findings: dict) -> str:
    """The answer a reporter detector's findings amount to.

    Only MEDIUM and STRONG are ``lit_up`` (the speed-up trigger); WEAK is
    informational; UNCERTAIN means the classifier would not commit, so nothing
    fires. NONE is ``no_signal``: a dark reporter, never ``no_object``. That
    word is the stage question's empty field, and the embryo's patience gives
    up on it.
    """
    level = findings.get("intensity_level")
    if level == "SATURATING":
        return "lit_up_saturating"
    if level in ("STRONG", "MEDIUM"):
        return "lit_up"
    if level == "WEAK":
        return "weak_signal"
    if level == "UNCERTAIN":
        return "uncertain"
    if findings.get("has_hatched"):
        return "hatched"
    if level == "NONE":
        return "no_signal"
    return level or "unknown"


register(replace(REGISTRY["stage"], label="Stage"))

# Perception's task reports the level it saw. A run acts on what that level
# means for a reporter embryo, in the words its rules have always used.
register(
    replace(
        REGISTRY["reporter_signal"],
        label="Reporter signal",
        description=(
            "Whether a fluorescent reporter has switched on, and how bright: the "
            "dopaminergic-reporter run's question. The detector's findings "
            "(intensity_level, structure_quality, has_hatched) are kept in details."
        ),
        choices=("no_signal", "weak_signal", "lit_up", "lit_up_saturating", "uncertain", "hatched"),
        answer_of=reporter_answer,
    )
)
