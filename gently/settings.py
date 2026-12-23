"""
Centralized settings for the Gently system.

All configurable values live here. Override via environment variables
prefixed with GENTLY_ (e.g., GENTLY_VIZ_PORT=9090).
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar


def _env(key: str, default):
    """Read from GENTLY_<KEY> env var, falling back to default."""
    val = os.environ.get(f"GENTLY_{key}")
    if val is None:
        return default
    # Coerce to the type of default
    if isinstance(default, bool):
        return val.lower() in ("1", "true", "yes")
    if isinstance(default, int):
        return int(val)
    if isinstance(default, float):
        return float(val)
    if isinstance(default, Path):
        return Path(val)
    return val


def _load_local_overrides():
    """Merge config/settings.local.yml (a flat map of GENTLY_* keys) into the
    environment BEFORE settings are resolved. setdefault so a real env var still
    wins over the file. This is how the Settings panel's restart-required editors
    persist overrides — every entry point (viz, device layer, agent) picks them
    up at import."""
    try:
        import yaml

        path = Path(__file__).resolve().parents[1] / "config" / "settings.local.yml"
        if not path.exists():
            return
        data = yaml.safe_load(path.read_text()) or {}
        if isinstance(data, dict):
            for k, v in data.items():
                if v is not None:
                    os.environ.setdefault(str(k), str(v))
    except Exception:
        pass


_load_local_overrides()


@dataclass(frozen=True)
class NetworkSettings:
    """Ports, hosts, and bind addresses."""

    viz_port: int = field(default_factory=lambda: _env("VIZ_PORT", 8080))
    # "localhost" binds both loopback addresses (127.0.0.1 and ::1) and nothing
    # else: the UI answers on this machine and is not offered to the network.
    # It was 0.0.0.0, which served it to the whole lab network, and only on
    # IPv4 — so a client that tries ::1 first for "localhost" (curl does) waited
    # ~200 ms on every new connection before falling back. To serve other
    # machines on purpose, set GENTLY_VIZ_HOST=0.0.0.0.
    viz_host: str = field(default_factory=lambda: _env("VIZ_HOST", "localhost"))
    device_port: int = field(default_factory=lambda: _env("DEVICE_PORT", 60610))
    device_host: str = field(default_factory=lambda: _env("DEVICE_HOST", "127.0.0.1"))


@dataclass(frozen=True)
class ModelSettings:
    """Claude model identifiers — the single source of truth for every tier.

      - main:       Opus 5.6. The conversation: reasoning and tool use on every
                    user turn, the notebook's answers, a plan item's draft.
      - perception: Opus 5.6. Looking at images (per timepoint), and chat.
      - medium:     Opus 5.6. Onboarding and wizard summaries.
      - fast:       Haiku 5.5. The blank-image and hatching checks, the
                    context summary, a session's name.
      - refusal_fallback: Opus 5.5. What the conversation runs on when this
                    organisation cannot use the main model (see below).

    Opus 5.6 needs 30-day data retention on the organisation; under zero data
    retention it answers 400. Opus 5.5 does not, so the conversation falls back
    to it on that one error. A turn the main model declines is retried by the
    API itself (server-side ``fallbacks``) while refusal_fallback is not empty.

    What these models reject, so no request sends it: a thinking budget or
    ``thinking: disabled``, sampling parameters, an assistant prefill, and (the
    Opus and Sonnet ones) a forced ``tool_choice``. Thinking is always on and
    counts toward ``max_tokens``; depth is ``output_config.effort``, set on
    every request. The conversation also sends mid-conversation ``system``
    messages, which Sonnet 5 and the 4.x Sonnet and Haiku models do not accept.

    KNOWN is what Settings offers; any other id can still be typed there or set
    in the environment.
    """

    KNOWN: ClassVar[tuple[str, ...]] = (
        "claude-opus-5-6",
        "claude-opus-5-5",
        "claude-sonnet-5-6",
        "claude-haiku-5-5",
        "claude-fable-5-2",
    )

    main: str = field(default_factory=lambda: _env("MODEL_MAIN", "claude-opus-5-6"))
    perception: str = field(default_factory=lambda: _env("MODEL_PERCEPTION", "claude-opus-5-6"))
    fast: str = field(default_factory=lambda: _env("MODEL_FAST", "claude-haiku-5-5"))
    medium: str = field(default_factory=lambda: _env("MODEL_MEDIUM", "claude-opus-5-6"))
    refusal_fallback: str = field(
        default_factory=lambda: _env("MODEL_REFUSAL_FALLBACK", "claude-opus-5-5")
    )


@dataclass(frozen=True)
class StorageSettings:
    """File paths for data storage."""

    # D: is the data drive of the microscope computers. Anywhere else "D:/Gently3"
    # is not an absolute path: it resolved against the cwd and left a folder
    # literally named `D:` wherever the app was started, so there the default is
    # under the home folder.
    base_path: Path = field(
        default_factory=lambda: _env(
            "STORAGE_PATH", Path("D:/Gently3") if os.name == "nt" else Path.home() / "Gently3"
        )
    )
    # What a calibration keeps of what it looked at: "all" (every exposure and
    # every plot), "plots" (the curves, the montage and the summary), or
    # "none". A run is sixty to eighty exposures, so "all" costs disk.
    calibration_images: str = field(default_factory=lambda: _env("CALIBRATION_IMAGES", "all"))

    @property
    def sessions_dir(self) -> Path:
        return self.base_path / "sessions"

    @property
    def traces_dir(self) -> Path:
        return self.base_path / "traces"


@dataclass(frozen=True)
class TimeoutSettings:
    """Timeout values in seconds."""

    plan_execution: int = field(default_factory=lambda: _env("TIMEOUT_PLAN", 300))
    volume_acquisition: int = field(default_factory=lambda: _env("TIMEOUT_VOLUME", 15))
    api_call: int = field(default_factory=lambda: _env("TIMEOUT_API", 10))


@dataclass(frozen=True)
class ApiSettings:
    """External API configuration."""

    ncbi_tool: str = field(default_factory=lambda: _env("NCBI_TOOL", "gently"))
    ncbi_email: str = field(default_factory=lambda: _env("NCBI_EMAIL", "pskeshu@gmail.com"))
    # What one run may spend, in US dollars, on standing questions someone
    # wrote in words: each is a model call on every volume it is due on. When
    # it is spent they stop being asked and the run says so. The stage and the
    # built-in questions are not counted. GENTLY_QUESTION_BUDGET_USD changes
    # the default; the agent changes a run's with watch_for(run_budget_usd=).
    question_budget_usd: float = field(default_factory=lambda: _env("QUESTION_BUDGET_USD", 25.0))


@dataclass(frozen=True)
class MlSettings:
    """Machine learning training parameters."""

    model_cache_dir: Path = field(default_factory=lambda: _env("ML_MODEL_CACHE", Path("models")))
    default_batch_size: int = field(default_factory=lambda: _env("ML_BATCH_SIZE", 32))
    default_epochs: int = field(default_factory=lambda: _env("ML_EPOCHS", 50))
    default_lr: float = field(default_factory=lambda: _env("ML_LR", 1e-4))


@dataclass(frozen=True)
class UISettings:
    """Web UI feature flags."""

    # New agent-first UX paradigm (welcome→shell unfold, dual-rendered agent
    # asks, inference-first plan mode, shared-visibility surface). Now ON by
    # default; the v1 dashboard remains available as a fallback via
    # GENTLY_UX_V2=0 until the v1 markup is removed in a later cleanup step.
    ux_v2: bool = field(default_factory=lambda: _env("UX_V2", True))

    # Always-on session replay (rrweb capture + semantic action log) feeding
    # post-hoc human replay and agent postmortems. GENTLY_REPLAY=0 is the kill
    # switch: it drops the recorder include and 403s the ingest endpoint; the
    # player stays available for existing recordings.
    replay: bool = field(default_factory=lambda: _env("REPLAY", True))
    # Default recording fidelity — one size does not fit all. High-fidelity DOM
    # churn (the live map re-rendering at poll rate) is invaluable for a specific
    # visual debug but wasteful always-on. Levels (overridable per-load with
    # ?replay=<level>):
    #   full     — record every DOM mutation (highest churn; deep visual debug)
    #   balanced — block the machine-driven high-churn regions (map, 3D, temp
    #              graph); keeps clicks + panels. The sane always-on default.
    #   actions  — semantic action log only (clicks/nav), no rrweb DOM stream
    replay_fidelity: str = field(default_factory=lambda: _env("REPLAY_FIDELITY", "balanced"))
    # Cap one tab's rrweb stream. A dashboard tab left open re-renders the live
    # map / telemetry at poll rate, so a single long-lived tab can balloon its
    # recording to gigabytes. Past the cap, rrweb frames are dropped (a one-time
    # marker is logged); the small semantic action log keeps recording.
    replay_max_tab_mb: float = field(default_factory=lambda: _env("REPLAY_MAX_TAB_MB", 120.0))
    # Total on-disk budget for all rrweb recordings. Oldest recordings are pruned
    # (once, lazily) to keep the footprint under this.
    replay_total_budget_mb: float = field(
        default_factory=lambda: _env("REPLAY_TOTAL_BUDGET_MB", 1024.0)
    )

    # Diagnostics, chosen at the launch gate for one start of Gently: the
    # recording is kept in full, and these larger limits replace the two
    # above. A run that is being worked out needs what an ordinary night
    # does not: "replay: rrweb cap (120 MB) hit ... dropping further frames"
    # was the recording stopping partway through the run it was wanted for.
    replay_diagnostic_tab_mb: float = field(
        default_factory=lambda: _env("REPLAY_DIAGNOSTIC_TAB_MB", 1024.0)
    )
    replay_diagnostic_budget_mb: float = field(
        default_factory=lambda: _env("REPLAY_DIAGNOSTIC_BUDGET_MB", 8192.0)
    )

    # What a projection shows of a SPIM frame. The camera's chip carries two
    # channels side by side, and a frame read out at the chip's full width
    # holds both: the left one bright, the right one a dim copy beside it.
    # "left" or "right" shows that channel; "both" shows the frame as it came.
    # A frame narrower than `spim_full_width` is one channel already and is
    # never divided. This is about what is DRAWN. The volume on disk is the
    # whole frame whatever is chosen here.
    projection_view: str = field(default_factory=lambda: _env("PROJECTION_VIEW", "left"))
    spim_full_width: int = field(default_factory=lambda: _env("SPIM_FULL_WIDTH", 2048))

    # Where Fiji is, for "Open in Fiji". Empty means look in the places it is
    # usually unpacked (gently/core/reveal.py). Never Micro-Manager's ImageJ:
    # starting that starts Micro-Manager, which takes the microscope's ports.
    fiji_path: str = field(default_factory=lambda: _env("FIJI_PATH", ""))
    # Where this microscope is, as an IANA zone ("Europe/Copenhagen"). Gently
    # keeps its times in UTC and every page shows them in this zone; empty is
    # the zone of the computer Gently runs on (tzlocal), found by itself.
    time_zone: str = field(default_factory=lambda: _env("TIME_ZONE", ""))


@dataclass(frozen=True)
class Settings:
    """Top-level settings container."""

    network: NetworkSettings = field(default_factory=NetworkSettings)
    models: ModelSettings = field(default_factory=ModelSettings)
    storage: StorageSettings = field(default_factory=StorageSettings)
    timeouts: TimeoutSettings = field(default_factory=TimeoutSettings)
    api: ApiSettings = field(default_factory=ApiSettings)
    ml: MlSettings = field(default_factory=MlSettings)
    ui: UISettings = field(default_factory=UISettings)


# Singleton — import this everywhere
settings = Settings()


# What the water may be set to with a sample in it, in degrees C. The
# controller takes 0 to 99.9; a sample does not. One number for the page's
# route and the device layer, which each checked a range of their own.
WATER_SETPOINT_C = (4.0, 40.0)
