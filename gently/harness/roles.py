"""
Embryo role registry — declarative taxonomy for embryos in a session.

Roles drive multiple behaviors:
- Cadence policy (default interval, fast/burst eligibility)
- Standing questions (what perception is asked of each volume)
- Photodose budget (per-role total exposure ceiling multiplier)
- UI presentation (color, icon on the map view)

Extend ``REGISTRY`` to add new roles. An ``EmbryoState.role`` field stores
the role name as a string key into this registry; validation happens at
assignment time via :func:`get_role`.

Built-in roles:
- ``test``: the biological subject (precious sample). Custom ad-hoc detector.
- ``calibration``: reference embryo used for staging/calibration. Absorbs
  more photodose. Standard perception pipeline.
- ``lineaging``: lineage-tracing reference — tracks nuclei/divisions. Often
  a pan-nuclear strain, but the strain is separate from this use.
- ``unassigned``: explicit "not yet classified" state. Imaged and staged
  like the default until the user resolves the assignment.

The default is ``lineaging``: an embryo nobody has said anything about goes
to the nuclear perception pipeline and is staged. ``test`` is the reporter
run's role, chosen on purpose.

A role is a preset. Each embryo may carry its own changes to it
(``EmbryoState.profile``: standing questions added or dropped, a photodose
multiplier, a patience for empty fields), and :func:`profile_of` is the one
place that resolves the two into what the embryo actually runs with.

Role classes
------------
``role_class`` distinguishes how Operations foregrounds embryos:
- ``"subject"`` — the primary biological subjects of the experiment.
- ``"reference"`` — reference embryos (staging, calibration, lineaging).
"""

from dataclasses import dataclass
from typing import Any

from gently.harness.questions import Question, from_entry


@dataclass(frozen=True)
class EmbryoRole:
    """Declarative role specification.

    Frozen so role definitions are immutable references after registry build.
    """

    name: str
    description: str
    default_cadence_seconds: float = 300.0
    # The standing questions an embryo of this role starts with: names in
    # gently.harness.questions.REGISTRY, answered on every volume.
    questions: tuple[str, ...] = ()
    photodose_budget_multiplier: float = 1.0
    ui_color: str = "#999999"
    ui_icon: str = "circle"
    # After N consecutive "no_object" detections, treat the embryo as
    # gone (likely hatched / drifted out of FOV) and terminate imaging.
    # None means "never terminate on consecutive no_object" — keep the
    # existing recheck-forever behavior. Calibration embryos don't
    # drift back; once they're out of view they stay out, so they get
    # a short threshold. Test embryos can occasionally pop out and
    # back, so they get a longer one.
    no_object_consecutive_terminal: int | None = None
    # 'subject' | 'reference' — used by Operations to foreground subjects
    # vs references in multi-embryo layouts and scheduling decisions.
    role_class: str = "subject"


REGISTRY: dict[str, EmbryoRole] = {
    "unassigned": EmbryoRole(
        name="unassigned",
        description="No role assigned yet — imaged like the default, lineaging.",
        default_cadence_seconds=300.0,
        # Staged, like the default: an embryo marked and never given a role is
        # still read. (It always was: a role with no detector of its own fell
        # through to the stage classifier.)
        questions=("stage",),
        photodose_budget_multiplier=1.0,
        ui_color="#999999",  # Okabe-Ito grey
        ui_icon="circle",
        no_object_consecutive_terminal=None,
        role_class="subject",  # safe default: protect like a subject
    ),
    "test": EmbryoRole(
        name="test",
        description=(
            "Biological subject (precious sample). For experiments like the "
            "dopaminergic-reporter run, these are the embryos carrying the "
            "reporter; they accelerate on signal onset and become burst-mode "
            "candidates."
        ),
        default_cadence_seconds=300.0,
        questions=("reporter_signal",),
        photodose_budget_multiplier=1.0,
        ui_color="#d55e00",  # Okabe-Ito vermilion
        ui_icon="star",
        no_object_consecutive_terminal=5,  # forgiving — they might drift back
        role_class="subject",
    ),
    "calibration": EmbryoRole(
        name="calibration",
        description=(
            "Reference embryo used for staging and two-point + edge "
            "calibration. Absorbs more photodose (decoy budget). Runs the "
            "standard nuclear-marker perception pipeline."
        ),
        default_cadence_seconds=300.0,
        questions=("stage",),
        photodose_budget_multiplier=10.0,
        ui_color="#56b4e9",  # Okabe-Ito sky blue
        ui_icon="diamond",
        no_object_consecutive_terminal=2,  # they don't drift back; gone == gone
        role_class="reference",
    ),
    "lineaging": EmbryoRole(
        name="lineaging",
        description=(
            "Lineage-tracing reference — tracks nuclei/divisions; often a "
            "pan-nuclear strain but the strain is separate from this use."
        ),
        default_cadence_seconds=300.0,
        questions=("stage",),  # nuclear pipeline, same as calibration
        photodose_budget_multiplier=5.0,
        ui_color="#009e73",  # Okabe-Ito bluish green — CVD-safe vs vermilion/sky blue
        ui_icon="triangle",
        # The default role since 2026-10-21, so the patience of the old default:
        # an embryo that is the run's reason can pop out of frame and back.
        no_object_consecutive_terminal=5,
        role_class="reference",
    ),
}

DEFAULT_ROLE: str = "lineaging"


def get_role(name: str) -> EmbryoRole:
    """Look up a role by name. Raises KeyError with helpful message."""
    if name not in REGISTRY:
        raise KeyError(f"Unknown embryo role: {name!r}. Available: {sorted(REGISTRY.keys())}")
    return REGISTRY[name]


def is_valid_role(name: str) -> bool:
    return name in REGISTRY


def list_roles() -> list[str]:
    """All registered role names, sorted."""
    return sorted(REGISTRY.keys())


@dataclass(frozen=True)
class Profile:
    """What one embryo runs with: its role's preset, then its own changes."""

    role: str
    default_cadence_seconds: float
    photodose_budget_multiplier: float
    no_object_consecutive_terminal: int | None
    questions: tuple[Question, ...]


def profile_of(embryo: Any) -> Profile:
    """The effective configuration of an embryo: an ``EmbryoState``, or a row
    read from embryo.yaml (``role`` and ``profile`` keys). An unknown role has
    the settings of ``unassigned``, as it always did: it is staged."""

    def read(key: str, default: Any) -> Any:
        got = embryo.get(key) if isinstance(embryo, dict) else getattr(embryo, key, None)
        return default if got is None else got

    name = read("role", DEFAULT_ROLE)
    preset = REGISTRY.get(name) or REGISTRY["unassigned"]
    own = read("profile", {})
    added = {e.get("name"): e for e in own.get("questions") or [] if isinstance(e, dict)}
    dropped = set(own.get("dropped") or [])
    entries = [added.pop(n, {"name": n}) for n in preset.questions if n not in dropped]
    questions = [q for q in map(from_entry, entries + list(added.values())) if q is not None]
    return Profile(
        role=name,
        default_cadence_seconds=preset.default_cadence_seconds,
        photodose_budget_multiplier=float(
            own.get("photodose_budget_multiplier", preset.photodose_budget_multiplier)
        ),
        no_object_consecutive_terminal=own.get(
            "no_object_consecutive_terminal", preset.no_object_consecutive_terminal
        ),
        questions=tuple(questions),
    )
