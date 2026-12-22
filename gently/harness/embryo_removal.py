"""Taking an embryo off the list: one door, for the operator and the agent.

The x in the roster set the embryo's folder aside, restorable, and refused an
embryo the run was still imaging. The agent's ``remove_embryo`` tool, and the
removals in ``manual_mark_embryos``, did neither: they dropped the embryo from
the list and left its folder in the session, so it came back on the next
resume, and a run went on writing timepoints for an embryo nobody could see.

Both now come through here, and the record says who.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class RemovalRefused(Exception):
    """The embryo stays in the list. The message says why, for whoever asked."""


def the_run_is_imaging(agent: Any, embryo_id: str) -> bool:
    """Is a run that is going still taking this embryo's timepoints?"""
    orch = getattr(agent, "timelapse_orchestrator", None)
    if orch is None:
        return False
    status = getattr(getattr(orch, "_status", None), "value", None)
    if status not in ("running", "paused"):
        return False
    row = (getattr(orch, "_embryo_states", None) or {}).get(embryo_id)
    return row is not None and not getattr(row, "is_complete", False)


def session_store(agent: Any) -> tuple[Any, Any]:
    """The store and session an embryo's folder is in, or (None, None)."""
    store = getattr(agent, "store", None)
    sid = getattr(agent, "session_id", None)
    if store is None or not sid or not hasattr(store, "set_aside_embryo"):
        return None, None
    return store, sid


async def remove_embryo(agent: Any, embryo_id: str, by: Any) -> dict[str, Any] | None:
    """Take an embryo off the list and set its folder aside. Nothing is deleted.

    Returns the record of what was kept (None if the embryo had no folder);
    ``FileStore.restore_embryo`` puts it back. Raises ``KeyError`` for an
    embryo that is not in the list, and ``RemovalRefused`` for one the run is
    imaging or whose folder cannot be moved.
    """
    if embryo_id not in agent.experiment.embryos:
        raise KeyError(embryo_id)
    if the_run_is_imaging(agent, embryo_id):
        raise RemovalRefused(
            f"The run is imaging {embryo_id}. Stop it in the run first "
            "(Acquisition, its row, Stop), then remove it."
        )

    # The folder first. If it cannot be moved the embryo stays in the
    # list, so the list and the disk never disagree about it. Left in
    # place it would come back on the next restart: embryos are reloaded
    # from disk on resume.
    kept = None
    store, sid = session_store(agent)
    if store is not None:
        try:
            kept = await asyncio.to_thread(store.set_aside_embryo, sid, embryo_id, by)
        except OSError as e:
            logger.warning("Could not set %s aside: %s", embryo_id, e)
            raise RemovalRefused(
                f"{embryo_id} was not removed: its folder could not be moved "
                f"({e.strerror or e}). One of its files may be open in another program."
            ) from None

    if not agent.experiment.remove_embryo(embryo_id):
        raise KeyError(embryo_id)
    return kept
