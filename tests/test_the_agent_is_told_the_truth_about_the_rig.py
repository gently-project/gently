"""What the agent is told about the rig is what is so.

Three things the scenario evals caught: the summary it reads each turn left
calibration out, so it told operators that calibrated embryos were not; its
hardware description gave stage limits the rig does not have, and it refused
legal moves on them; and `move_stage` said "Moved to" whatever the move
returned.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from gently.app.tools.stage_tools import move_stage
from gently.hardware.dispim import description
from gently.harness.state import ExperimentState


def test_the_summary_says_which_embryos_are_calibrated() -> None:
    experiment = ExperimentState()
    experiment.start_time = datetime.now()
    experiment.add_embryo("embryo_1", {"x": 0.0, "y": 0.0})
    experiment.add_embryo("embryo_2", {"x": 10.0, "y": 0.0})
    experiment.embryos["embryo_1"].calibration = {"galvo_center": 0.0, "slope_um_per_deg": 50.0}
    lines = {
        ln.split(" (")[1][:8]: ln for ln in experiment.get_summary().splitlines() if " (" in ln
    }
    assert "| calibrated |" in lines["embryo_1"]
    assert "| not calibrated |" in lines["embryo_2"]


def test_the_hardware_description_gives_no_stage_limits_of_its_own() -> None:
    text = "\n".join(v for v in vars(description).values() if isinstance(v, str))
    assert "2000 - 4000" not in text


class _Stage:
    def __init__(self, result: dict) -> None:
        self.result = result

    async def move_to_position(self, x: float, y: float) -> dict:
        return self.result

    async def get_stage_position(self) -> tuple[float, float]:
        return (self.result["x"], self.result["y"])


def test_a_move_that_stopped_short_is_not_reported_as_made() -> None:
    short = {
        "success": False,
        "x": 100.0,
        "y": 0.0,
        "error": "the stage stopped at (100.0, 0.0) µm",
    }
    said = asyncio.run(move_stage(x=500.0, y=0.0, context={"client": _Stage(short)}))
    assert said.startswith("Error") and "stopped at" in said

    there = {"success": True, "x": 500.0, "y": 0.0}
    said = asyncio.run(move_stage(x=500.0, y=0.0, context={"client": _Stage(there)}))
    assert said.startswith("Moved to X=500.0")
