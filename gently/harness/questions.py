"""The questions a run puts to perception, and the shape of an answer.

A *reading* is one answer perception gave about an embryo at a timepoint,
whatever was asked: the stage, whether a reporter has switched on, or a
question someone wrote in words. A *standing question* is one the run answers
on every volume of an embryo (or every Nth). The embryo's standing questions
come from its role's preset and its own additions and removals; `profile_of`
in ``roles.py`` resolves them.

This module holds the mechanism: the named questions, the record shape, and
the one door through which an embryo's standing questions change. The named
questions are perception's tasks (``gently_perception.tasks.available()``):
perception says what it can be asked, and its task runner answers. An organism
(``gently/organisms/celegans/questions.py``) adds only what a task is called
here and how its answer is worded.

A reading carries no confidence to act on. A vision model's statement of its
own confidence is not a measurement: it is kept on disk as
``stated_confidence`` for audit, and nothing reads it. What is measured is
``stable_for``, how many readings in a row gave the same answer.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from gently_perception import tasks as perception_tasks

# A custom question is a model call on every volume it is due on.
MAX_CUSTOM_PER_EMBRYO = 4
MAX_WORDS = 400
MAX_CHOICES = 12
MAX_CHOICE_LENGTH = 60


@dataclass(frozen=True)
class Question:
    """A question that can stand on an embryo."""

    name: str
    label: str
    description: str = ""
    # The fixed set of answers; empty means the answer is free text.
    choices: tuple[str, ...] = ()
    # The words put to perception. Set for a custom question only.
    asked: str | None = None
    # Answered on every Nth timepoint.
    every: int = 1
    # The detector that reads a built-in question, where perception reads it
    # with one: the name its events and rules (`trigger_detector`) go by.
    detector: str | None = None
    # How the organism words the answer, from the reading's details. Without
    # it the answer is perception's own.
    answer_of: Callable[[dict], str] | None = None
    # What perception says a reading costs: "low", "medium" or "high". A
    # question in someone's own words is an investigation, which is "high".
    cost: str = "high"
    # The image the question is read from. Every question reads the embryo's
    # volume today; "brightfield" is reserved for staging from the overview.
    source: str = "volume"

    @property
    def custom(self) -> bool:
        return self.asked is not None

    @property
    def metered(self) -> bool:
        """Paid for from the run's budget for questions (an investigation on
        every volume). The stage and the detectors are not."""
        return self.cost == "high"

    def due(self, timepoint: int) -> bool:
        return timepoint % max(1, self.every) == 0

    def entry(self) -> dict[str, Any]:
        """What is kept on the embryo (embryo.yaml) for this question."""
        kept: dict[str, Any] = {"name": self.name, "every": self.every}
        if self.custom:
            kept["asked"] = self.asked
            kept["choices"] = list(self.choices)
        return kept

    def public(self) -> dict[str, Any]:
        """What the UI and the agent are told of it."""
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            # A custom question's words in full; its label is cut to a line.
            "asked": self.asked,
            "choices": list(self.choices),
            "custom": self.custom,
            "every": self.every,
            "source": self.source,
            "cost": self.cost,
        }


# The one place a question's name here differs from the perception task that
# answers it. Rules, checkpoints and embryo.yaml say `reporter_signal`.
TASK_OF = {"reporter_signal": "dopaminergic"}


def task_of(question: Question, embryo_id: str) -> str:
    """The perception task that answers a question. A question in someone's
    own words is a task of its embryo's alone: two embryos may file different
    words under one name."""
    if question.custom:
        return f"{question.name}@{embryo_id}"
    return TASK_OF.get(question.name, question.name)


def _from_perception() -> dict[str, Question]:
    """Perception's tasks, as the questions that can stand on an embryo."""
    named = {task: name for name, task in TASK_OF.items()}
    return {
        named.get(t.name, t.name): Question(
            name=named.get(t.name, t.name),
            label=t.label,
            description=t.description,
            choices=tuple(t.levels or ()),
            detector=perception_tasks.DETECTORS.get(t.name),
            source=t.source,
            cost=t.cost,
        )
        for t in perception_tasks.available()
    }


REGISTRY: dict[str, Question] = _from_perception()


def register(question: Question) -> Question:
    """Replace a named question with the organism's wording of it."""
    REGISTRY[question.name] = question
    return question


def from_entry(entry: dict[str, Any]) -> Question | None:
    """The question an embryo's stored entry stands for; None when it names a
    built-in that is not registered (its organism is not loaded). A registered
    name is always the built-in, whatever else the entry says: words cannot
    stand in for a built-in question."""
    name = str(entry.get("name") or "")
    try:
        every = max(1, int(entry.get("every") or 1))
    except (TypeError, ValueError):
        every = 1
    known = REGISTRY.get(name)
    if known:
        return replace(known, every=every)
    if entry.get("asked"):
        asked = str(entry["asked"])
        return Question(
            name=name,
            label=asked if len(asked) <= 60 else asked[:57] + "...",
            choices=tuple(str(c) for c in entry.get("choices") or ()),
            asked=asked,
            every=every,
        )
    return None


def slug(words: str) -> str:
    """The short name a custom question's readings are filed under."""
    return re.sub(r"[^a-z0-9]+", "_", words.lower()).strip("_")[:48] or "question"


def reading(
    question: str,
    *,
    answer: str | None,
    timepoint: int,
    by: str,
    asked: str | None = None,
    stated_confidence: float | None = None,
    reasoning: str = "",
    evidence: Iterable[str] = (),
    details: dict | None = None,
    looks: Iterable[dict] = (),
    trace: dict | None = None,
    status: str = "ok",
    stable_for: int | None = None,
) -> dict[str, Any]:
    """One answer from perception, in the one shape every answer is kept in.

    ``status`` is ``ok``, or ``failed`` for a question that could not be
    answered (no answer, and no rule acts on it). ``stable_for`` is set only
    by an answerer that counts its own run of equal answers; it is not stored.
    """
    return {
        "question": question,
        "status": status,
        **({"stable_for": stable_for} if stable_for else {}),
        "asked": asked,
        "answer": answer,
        "stated_confidence": stated_confidence,
        "reasoning": reasoning,
        "evidence": list(evidence),
        "details": dict(details or {}),
        "looks": list(looks),
        "trace": dict(trace or {}),
        "timepoint": timepoint,
        "asked_at": datetime.now().isoformat(timespec="seconds"),
        "by": by,
    }


def stable_for(answers: Iterable[Any]) -> int:
    """How many answers in a row, up to the latest, were the same."""
    run = 0
    last: Any = None
    for a in answers:
        run = run + 1 if (run and a == last) else 1
        last = a
    return run


def legacy_question(words: Iterable[str | None], role: str | None = None) -> str:
    """The question an embryo's rows in an old predictions.jsonl answered.
    Before readings, a detector's answers were filed there as pretend stages,
    and an embryo had one question. Any word only a detector says makes them
    all that detector's; words both could say (``hatched``) go by the role."""
    said = {w for w in words if w}
    stages = set(REGISTRY["stage"].choices)
    from gently.harness.roles import REGISTRY as ROLES

    preset = ROLES[role].questions if role in ROLES else ()
    for q in REGISTRY.values():
        if not q.detector:
            continue
        theirs = set(q.choices) | {"unknown"}
        if (said & theirs) - stages or (said and said <= theirs and preset == (q.name,)):
            return q.name
    return "stage"


def set_standing(
    experiment: Any,
    embryo_id: str,
    *,
    by: str,
    watch: Any = None,
    answers: Any = None,
    every: Any = 1,
    drop: Any = None,
    exactly: Iterable[dict[str, Any]] | None = None,
    store: Any = None,
    session_id: str | None = None,
) -> list[Question]:
    """Change an embryo's standing questions: the one door, for the agent and
    the UI, before a run and during one. Exactly one of:

    - ``watch``: a registered question's name, or the words of a custom one
      (with ``answers``, its fixed set of answers, and ``every``).
    - ``drop``: a standing question's name, or a custom one's words.
    - ``exactly``: the whole list, as entries ``{name}`` or
      ``{asked, choices, every}``.

    Raises ValueError with what is wrong. Returns the embryo's standing
    questions afterwards. The change is kept on the embryo (and in its
    embryo.yaml when a store is given), with who made it.
    """
    from gently.harness.roles import DEFAULT_ROLE, profile_of
    from gently.harness.roles import REGISTRY as ROLES

    embryo = experiment.embryos.get(embryo_id)
    if embryo is None:
        raise ValueError(f"unknown embryo {embryo_id}; there are {sorted(experiment.embryos)}")
    if sum(x is not None for x in (watch, drop, exactly)) != 1:
        raise ValueError("give exactly one of watch, drop, exactly")
    role = ROLES.get(getattr(embryo, "role", DEFAULT_ROLE)) or ROLES["unassigned"]
    preset = role.questions
    added = {e["name"]: dict(e) for e in embryo.profile.get("questions") or [] if e.get("name")}
    dropped = set(embryo.profile.get("dropped") or [])

    carried = {q.name: q for q in profile_of(embryo).questions}

    def wanted(words: Any, choices: Any, n: Any) -> dict[str, Any]:
        if not isinstance(words, str) or not words.strip():
            raise ValueError("a question is a name or words, as text")
        words = words.strip()
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError("every must be a whole number, 1 or more")
        if choices is not None and (
            isinstance(choices, (str, bytes, dict)) or not isinstance(choices, Iterable)
        ):
            raise ValueError("answers must be a list of words")
        fixed = [str(c).strip() for c in choices or []]
        # Words that come to a built-in's name are that built-in: a question in
        # words never stands in for the stage or a detector's question.
        name = words if words in REGISTRY else slug(words)
        if name in REGISTRY:
            known = REGISTRY[name]
            if known.source != "volume":
                raise ValueError(
                    f"{name} is read from {known.source} images, and "
                    f"{known.source} reading is not built yet"
                )
            if fixed and fixed != list(known.choices):
                raise ValueError(
                    f"{name} is a built-in question; its answers are fixed: "
                    f"{', '.join(known.choices)}"
                )
            return {"name": name, "every": n}
        if len(words) > MAX_WORDS:
            raise ValueError(f"the question is too long ({MAX_WORDS} characters at most)")
        if any(not c for c in fixed) or len(set(fixed)) != len(fixed) or len(fixed) == 1:
            raise ValueError("answers must be two or more different words, or left out")
        if len(fixed) > MAX_CHOICES or any(len(c) > MAX_CHOICE_LENGTH for c in fixed):
            raise ValueError(
                f"at most {MAX_CHOICES} answers, each {MAX_CHOICE_LENGTH} characters or fewer"
            )
        other = carried.get(name)
        if other is not None and other.asked != words:
            raise ValueError(
                f"too like a question {embryo_id} already carries ({other.asked!r}): "
                f"both would be filed as '{name}'. Stop watching that one, or reword this."
            )
        return {"name": name, "every": n, "asked": words, "choices": fixed}

    if watch is not None:
        entry = wanted(watch, answers, every)
        added[entry["name"]] = entry
        dropped.discard(entry["name"])
    elif drop is not None:
        if not isinstance(drop, str) or not drop.strip():
            raise ValueError("name the question to stop watching, as text")
        drop = drop.strip()
        name = drop if drop in added or drop in preset else slug(drop)
        if name in added:
            del added[name]
        elif name not in preset or name in dropped:
            raise ValueError(
                f"{embryo_id} has no standing question {drop!r}; it has {sorted(carried)}"
            )
        if name in preset:
            dropped.add(name)
    else:
        assert exactly is not None
        entries = []
        for e in exactly:
            if not isinstance(e, dict):
                raise ValueError("each question is an object: {name} or {asked, choices, every}")
            had = carried.get(e.get("name") or "")
            if had is not None and e.get("asked") in (None, had.asked):
                # What the embryo already carries comes back as it is: only its
                # cadence can be changed here. (The list the server returns can
                # be sent straight back.)
                n = e.get("every", had.every)
                if isinstance(n, bool) or not isinstance(n, int) or n < 1:
                    raise ValueError("every must be a whole number, 1 or more")
                entries.append(replace(had, every=n).entry())
            else:
                words = e.get("asked") or e.get("name")
                if not e.get("asked") and isinstance(words, str) and slug(words) not in REGISTRY:
                    raise ValueError(
                        f"{embryo_id} carries no question named {words!r}, and it is not a "
                        "built-in: give the words of a new question as `asked`"
                    )
                entries.append(wanted(words, e.get("choices"), e.get("every", 1)))
        names = [e["name"] for e in entries]
        if len(set(names)) != len(names):
            raise ValueError("the same question is in the list twice")
        dropped = {n for n in preset if n not in names}
        # A preset question at its preset cadence needs no entry of its own.
        added = {
            e["name"]: e
            for e in entries
            if not (e["name"] in preset and e["every"] == 1 and "asked" not in e)
        }

    if sum(1 for e in added.values() if e.get("asked")) > MAX_CUSTOM_PER_EMBRYO:
        raise ValueError(
            f"an embryo carries at most {MAX_CUSTOM_PER_EMBRYO} custom questions: each is a "
            "model call on every volume. Stop watching one first."
        )

    profile = dict(embryo.profile)
    profile["questions"], profile["dropped"] = list(added.values()), sorted(dropped)
    for key in ("questions", "dropped"):
        if not profile[key]:
            del profile[key]
    embryo.profile = profile
    embryo.param_provenance["questions"] = {
        "by": by,
        "reason": f"watch {watch}" if watch else f"stop watching {drop}" if drop else "set",
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    if store is not None and session_id:
        store.register_embryo(session_id, embryo_id, role=embryo.role, profile=profile)
    now = list(profile_of(embryo).questions)
    # A question no longer asked has no latest answer: a stop or a summary
    # must not go on reading the last thing it said.
    embryo.answers = {k: v for k, v in embryo.answers.items() if k in {q.name for q in now}}
    experiment.notify_embryos_changed()
    return now
