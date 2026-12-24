"""The shared view: who did what to the instrument, said once, on the bus.

The operator clicks and the agent calls tools, on one instrument. Each has to
see what the other did. The ledger is the event bus (and so the session's
``events.jsonl``): an action that matters is one ``INSTRUMENT_ACTION`` event,
``{by, text, surface, key, phase}``, published at the door the action goes
through: a route for the operator, the tool executor for the agent,
``set_params`` for an embryo's settings whoever changes them.

Two readers:

- the agent: :class:`ActivityDigest` gathers what happened since its last
  turn into a few attributed lines, sent as one of the turn's state notes;
- the page: ``shared-view.js`` marks the panel a ``surface`` names, live
  while the agent's tool runs and afterwards as the agent's last hand on it.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any

from gently.core.event_bus import Event, EventBus, EventType, get_event_bus
from gently.core.session_summary import NOTABLE

logger = logging.getLogger(__name__)

# Where on the page each of the agent's instrument tools lands. A tool that is
# not here does not touch the instrument, and says nothing on the ledger.
# shortcut: a table beside the tools, upgrade to a `surface=` on @tool when
# more than these few panels carry the mark.
SURFACE_OF_TOOL = {
    "move_to_embryo": "stage",
    "move_stage": "stage",
    "set_laser_power": "light",
    "set_led": "light",
    "set_led_intensity": "light",
    "modify_parameters": "params",
    "set_operation_plan": "plan",
    "apply_tactic": "plan",
    "start_adaptive_timelapse": "plan",
    "start_brightfield_timelapse": "plan",
    "stop_timelapse": "plan",
    "pause_timelapse": "plan",
    "resume_timelapse": "plan",
    "detect_embryos": "embryos",
    "manual_mark_embryos": "embryos",
    "edit_embryos": "embryos",
    "remove_embryo": "embryos",
    "skip_embryo": "embryos",
    "assign_embryo_roles": "embryos",
    "calibrate_embryo": "calibration",
    "calibrate_all_embryos": "calibration",
    "set_temperature": "temperature",
}

# The heading the digest is sent under, as one of the turn's state notes.
HEADING = (
    "## Instrument activity since your last turn"
    " (from the instrument's ledger, not typed by the user: who did what)"
)

# The last finished action on each surface, for a page that loads afterwards.
_last: dict[str, dict[str, Any]] = {}


def act(
    by: str,
    text: str,
    *,
    surface: str | None = None,
    key: str | None = None,
    phase: str = "done",
    ok: bool = True,
) -> None:
    """Say that ``by`` did ``text`` to the instrument. Never raises.

    ``key`` is what repeats coalesce on (ten nudges of the stage are one
    line); ``phase`` is ``"start"`` while a tool is still running.
    """
    data = {
        "by": by,
        "text": text,
        "surface": surface,
        "key": key or surface or text,
        "phase": phase,
        "ok": ok,
        "at": datetime.now().isoformat(timespec="seconds"),
    }
    if surface and phase == "done" and ok:
        _last[surface] = data
    try:
        get_event_bus().publish(EventType.INSTRUMENT_ACTION, data, source=f"shared_view:{by}")
    except Exception:
        logger.exception("could not publish %s's action: %s", by, text)


def last_hands() -> dict[str, dict[str, Any]]:
    """``{surface: the last finished action on it}``."""
    return dict(_last)


def forget() -> None:
    """Another session is the live one: the marks were the last one's."""
    _last.clear()


def _args(tool_input: dict) -> str:
    said = ", ".join(f"{k}={v}" for k, v in (tool_input or {}).items() if k != "context")
    return said if len(said) <= 100 else said[:99] + "…"


def tool_started(name: str, tool_input: dict) -> str | None:
    """The agent began an instrument tool. Returns its surface, or None."""
    surface = SURFACE_OF_TOOL.get(name)
    if surface:
        act("agent", f"{name}({_args(tool_input)})", surface=surface, key=name, phase="start")
    return surface


def tool_finished(name: str, tool_input: dict, surface: str, ok: bool) -> None:
    act("agent", f"{name}({_args(tool_input)})", surface=surface, key=name, ok=ok)


class ActivityDigest:
    """What happened on the instrument since the agent's last turn.

    Subscribes to the bus; :meth:`take` returns the lines and starts again.
    The agent's own actions are left out: they are in its conversation as
    tool calls already.
    """

    MAX_LINES = 12
    MAX_LINE_CHARS = 160

    def __init__(self, bus: EventBus):
        self._lock = threading.Lock()
        # key -> [line, times]; a repeat moves to the end and counts.
        self._lines: dict[Any, list] = {}
        self._dropped = 0
        self._volumes = 0
        self._unsub = bus.subscribe("*", self._on_event)

    def close(self) -> None:
        self._unsub()

    def _add(self, key: Any, line: str) -> None:
        with self._lock:
            times = self._lines.pop(key, [None, 0])[1] + 1
            self._lines[key] = [line[: self.MAX_LINE_CHARS], times]
            while len(self._lines) > self.MAX_LINES:
                self._lines.pop(next(iter(self._lines)))
                self._dropped += 1

    def _on_event(self, event: Event) -> None:
        kind, d = event.event_type.name, event.data or {}
        try:
            if kind == "INSTRUMENT_ACTION":
                if d.get("phase") == "done" and d.get("ok") and d.get("by") != "agent":
                    self._add((d["by"], d["key"]), f"{d['by']} {d['text']}")
            elif kind == "VOLUME_ACQUIRED":
                # One line for the run's volumes, however many: the newest
                # timepoint and how many embryos have reached it.
                with self._lock:
                    self._volumes += 1
                    t, ids = self._lines.get("volumes", [(None, set()), 0])[0]
                    if d.get("timepoint") != t:
                        t, ids = d.get("timepoint"), set()
                    ids.add(d.get("embryo_id"))
                    self._lines.pop("volumes", None)
                    self._lines["volumes"] = [(t, ids), 1]
            elif kind == "OPERATOR_EDITED_EMBRYO":
                what = "restored" if d.get("restored") else "moved the mark of"
                self._add(
                    ("operator", kind, d.get("embryo_id")), f"operator {what} {d.get('embryo_id')}"
                )
            elif kind == "OPERATOR_MARKED_EMBRYOS":
                self._add(("operator", kind), f"operator marked {d.get('count')} embryos")
            elif kind == "OPERATOR_REMOVED_EMBRYO":
                self._add(
                    ("operator", kind, d.get("embryo_id")), f"operator removed {d.get('embryo_id')}"
                )
            elif kind in NOTABLE and kind not in ("SESSION_RESTORED", "WARNING_ISSUED"):
                text = NOTABLE[kind](d)
                self._add(("run", kind, d.get("embryo_id")), f"run: {text[:1].lower()}{text[1:]}")
        except Exception:
            logger.exception("the activity digest could not read %s", kind)

    def take(self) -> str:
        """The digest as lines of text, or ``""`` when nothing happened."""
        with self._lock:
            lines, dropped, volumes = self._lines, self._dropped, self._volumes
            self._lines, self._dropped, self._volumes = {}, 0, 0
        if not lines:
            return ""
        out = []
        if dropped:
            out.append(f"- ({dropped} earlier lines dropped)")
        for key, (line, times) in lines.items():
            if key == "volumes":
                t, ids = line
                stamp = f"t{t:04d}" if isinstance(t, int) else str(t)
                line = f"run acquired {stamp} on {len(ids)} embryo{'s' if len(ids) != 1 else ''}"
                line += f" ({volumes} volumes since your last turn)" if volumes > len(ids) else ""
            elif times > 1:
                line += f" (×{times}, the last is shown)"
            out.append(f"- {line}")
        # The time is in the text: a note is sent only when it differs from
        # the last one under its heading, and the same thing done twice is news.
        return f"As of {datetime.now():%H:%M:%S}:\n" + "\n".join(out)
