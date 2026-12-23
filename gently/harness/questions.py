"""The questions a run puts to perception, and the shape of an answer.

A *reading* is one answer perception gave about an embryo at a timepoint,
whatever was asked: the stage, whether a reporter has switched on, or a
question someone wrote in words. A *standing question* is one the run answers
on every volume of an embryo (or every Nth). The embryo's standing questions
come from its role's preset and its own additions and removals; `profile_of`
in ``roles.py`` resolves them.

This module holds the mechanism: the registry of named questions, the record
shape, and the one door through which an embryo's standing questions change.
What a question means for an organism is declared by the organism
(``gently/organisms/celegans/questions.py``) and registered here.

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

# A custom question is a model call on every volume it is due on.
MAX_CUSTOM_PER_EMBRYO = 4
MAX_WORDS = 400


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
    # Built-in questions answered by a gently_perception detector name it here,
    # with how its findings become the answer.
    detector: str | None = None
    answer_of: Callable[[dict], str] | None = None
    # The image the question is read from. Every question reads the embryo's
    # volume today; "brightfield" is reserved for staging from the overview.
    source: str = "volume"

    @property
    def custom(self) -> bool:
        return self.asked is not None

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
        }


REGISTRY: dict[str, Question] = {
    "stage": Question(
        name="stage",
        label="Stage",
        description="The developmental stage, read by the stage classifier.",
    ),
}


def register(question: Question) -> Question:
    """Add (or replace) a named standing question. Organisms call this."""
    REGISTRY[question.name] = question
    return question


def from_entry(entry: dict[str, Any]) -> Question | None:
    """The question an embryo's stored entry stands for; None when it names a
    built-in that is not registered (its organism is not loaded)."""
    name = str(entry.get("name") or "")
    try:
        every = max(1, int(entry.get("every") or 1))
    except (TypeError, ValueError):
        every = 1
    if entry.get("asked"):
        asked = str(entry["asked"])
        return Question(
            name=name,
            label=asked if len(asked) <= 60 else asked[:57] + "...",
            choices=tuple(str(c) for c in entry.get("choices") or ()),
            asked=asked,
            every=every,
        )
    known = REGISTRY.get(name)
    return replace(known, every=every) if known else None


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


def legacy_question(word: str | None) -> str:
    """The question a word in an old predictions.jsonl answered. Before
    readings, a detector's answer was filed there as a pretend stage."""
    stages = REGISTRY["stage"].choices
    for q in REGISTRY.values():
        if q.detector and word in q.choices and word not in stages:
            return q.name
    return "stage"


def set_standing(
    experiment: Any,
    embryo_id: str,
    *,
    by: str,
    watch: str | None = None,
    answers: Iterable[str] | None = None,
    every: int = 1,
    drop: str | None = None,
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
    role = ROLES.get(getattr(embryo, "role", DEFAULT_ROLE))
    preset = role.questions if role else ()
    added = {e["name"]: dict(e) for e in embryo.profile.get("questions") or [] if e.get("name")}
    dropped = set(embryo.profile.get("dropped") or [])

    def wanted(words: str, choices: Iterable[str] | None, n: Any) -> dict[str, Any]:
        words = str(words or "").strip()
        if not words:
            raise ValueError("a question needs a name or words")
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError("every must be a whole number, 1 or more")
        if words in REGISTRY:
            if REGISTRY[words].source != "volume":
                raise ValueError(
                    f"{words} is read from {REGISTRY[words].source} images, and "
                    f"{REGISTRY[words].source} reading is not built yet"
                )
            if choices:
                raise ValueError(f"{words} is a built-in question; its answers are fixed")
            return {"name": words, "every": n}
        if len(words) > MAX_WORDS:
            raise ValueError(f"the question is too long ({MAX_WORDS} characters at most)")
        fixed = [str(c).strip() for c in choices or []]
        if any(not c for c in fixed) or len(set(fixed)) != len(fixed) or len(fixed) == 1:
            raise ValueError("answers must be two or more different words, or left out")
        return {"name": slug(words), "every": n, "asked": words, "choices": fixed}

    if watch is not None:
        entry = wanted(watch, answers, every)
        added[entry["name"]] = entry
        dropped.discard(entry["name"])
    elif drop is not None:
        name = drop if drop in added or drop in preset else slug(drop)
        if name in added:
            del added[name]
        elif name not in preset or name in dropped:
            standing = [q.name for q in profile_of(embryo).questions]
            raise ValueError(f"{embryo_id} has no standing question {drop!r}; it has {standing}")
        if name in preset:
            dropped.add(name)
    else:
        assert exactly is not None
        entries = [
            wanted(e.get("asked") or e.get("name") or "", e.get("choices"), e.get("every", 1))
            for e in exactly
        ]
        names = {e["name"] for e in entries}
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
    experiment.notify_embryos_changed()
    return list(profile_of(embryo).questions)
