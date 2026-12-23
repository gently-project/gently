"""The standing questions C. elegans brings to a run.

The harness holds the mechanism (``gently.harness.questions``); what there is
to ask about a worm embryo is declared here and registered on import.
"""

from dataclasses import replace

from gently.harness.questions import REGISTRY, Question, register

from .stages import STAGES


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


register(replace(REGISTRY["stage"], choices=(*STAGES, "no_object")))

register(
    Question(
        name="reporter_signal",
        label="Reporter signal",
        description=(
            "Whether a fluorescent reporter has switched on, and how bright: the "
            "dopaminergic-reporter run's question. The detector's findings "
            "(intensity_level, structure_quality, has_hatched) are kept in details."
        ),
        choices=("no_signal", "weak_signal", "lit_up", "lit_up_saturating", "uncertain", "hatched"),
        detector="dopaminergic_signal",
        answer_of=reporter_answer,
    )
)
