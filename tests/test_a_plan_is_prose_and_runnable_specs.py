"""A plan is prose plus imaging specs the Operate pane runs as written.

Plan mode is driven here by a scripted stand-in for the Anthropic client: the
real conversation loop, the real tool registry and the real file store, with
the model's turns written out by hand.
"""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import gently.harness.plan_mode.tools  # noqa: F401  (registers the plan tools)
from gently.harness.conversation import ConversationManager
from gently.harness.memory.acquisition import (
    STRUCTURE_KEYS,
    effective_acquisition,
    structure_from_payload,
)
from gently.harness.plan_mode.tools.validation import validate_plan
from gently.harness.prompts.manager import MODE_TOOLS, PromptManager
from gently.harness.tools.registry import get_tool_registry

PLAN_JS = Path(__file__).parent.parent / "gently/ui/web/static/js/acquisition-plan.js"

# "image 6 embryos from 2-fold to hatching, 3 min interval, both sides"
SIX_TO_HATCHING = {
    "name": "2-fold to hatching, both views",
    "notes": "Six embryos, every 3 min, mounted at 2-fold.",
    "num_embryos": 6,
    "start_stage": "2fold",
    "cadence_s": 180,
    "stop_condition": "hatching",
    "sides": "AB",
    "num_slices": 50,
    "exposure_ms": 10,
    "laser_config": "488",
    "laser_powers": {"488": 3},
}


@pytest.fixture(autouse=True)
def _organism():
    from gently.organisms import load_organism

    load_organism("celegans")


class ScriptedClient:
    """`messages.stream` answers with the next scripted turn."""

    def __init__(self, turns):
        self._turns = list(turns)
        self.messages = self

    def stream(self, **kwargs):
        content, stop = self._turns.pop(0)
        usage = SimpleNamespace(
            input_tokens=1,
            output_tokens=1,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        final = SimpleNamespace(content=content, stop_reason=stop, usage=usage, model="scripted")

        class _Stream:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(())

            def get_final_message(self):
                return final

        return _Stream()


def _calls(*calls):
    blocks = [
        SimpleNamespace(type="tool_use", id=f"tu_{i}", name=name, input=args)
        for i, (name, args) in enumerate(calls)
    ]
    return (blocks, "tool_use")


def _says(text):
    return ([SimpleNamespace(type="text", text=text)], "end_turn")


def _plan_mode(cs, turns):
    agent = SimpleNamespace(context_store=cs, mode="plan")
    conv = ConversationManager(ScriptedClient(turns), "scripted", get_tool_registry())
    conv._tool_context = {"agent": agent}
    # A mode's tools are enforced when a call is run, as the agent wires it.
    conv.tool_gate = lambda name: PromptManager.tool_refusal("plan", name)
    conv.conversation_history.append({"role": "user", "content": "hello"})

    async def run():
        stream = conv.call_claude_stream("system", [], conv.tool_label, lambda: None)
        return [chunk async for chunk in stream]

    chunks = asyncio.run(run())
    return agent, [c["tool_name"] for c in chunks if c.get("type") == "tool_start"]


def test_one_call_is_a_whole_plan_and_it_validates_clean(file_context_store):
    cs = file_context_store
    agent, ran = _plan_mode(
        cs, [_calls(("write_imaging_spec", SIX_TO_HATCHING)), _says("Written.")]
    )
    assert ran == ["write_imaging_spec"]
    assert {"write_plan", "write_imaging_spec"} <= MODE_TOOLS["plan"]

    # One project, no phase, one item: nothing else was asked of the model.
    (plan,) = cs.get_root_campaigns(status=None)
    assert cs.get_subcampaigns(plan.id) == []
    (item,) = cs.get_plan_items(campaign_id=plan.id, include_children=True)
    assert item.title == SIX_TO_HATCHING["name"] and item.description == SIX_TO_HATCHING["notes"]
    assert item.status.value == "planned"

    acq = item.imaging_spec.acquisition
    assert tuple(sorted(acq)) == tuple(sorted(STRUCTURE_KEYS))
    assert acq["cadence_s"] == acq["interval"] == 180
    assert acq["sides"] == ["A", "B"] and acq["stop_condition"] == "hatching"
    assert acq["laser_powers"] == {"488": 3.0}
    assert acq["laser_config"] == "488 only"  # the controller's name for the preset
    # Nothing was written in the older flat fields.
    assert item.imaging_spec.interval_s is None and item.imaging_spec.stop_condition is None

    # No strain, no control, no hypothesis: nothing to nag about. The plan is
    # named by its id or by its one item.
    for ref in (plan.id, item.id):
        report = asyncio.run(validate_plan(campaign_id=ref, context={"agent": agent}))
        assert "No issues found" in report and "PASS (0 errors, 0 warnings)" in report, report


def test_the_pane_reads_the_spec_and_writes_back_the_same(file_context_store):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    cs = file_context_store
    _plan_mode(cs, [_calls(("write_imaging_spec", SIX_TO_HATCHING)), _says("ok")])
    (plan,) = cs.get_root_campaigns(status=None)
    (item,) = cs.get_plan_items(campaign_id=plan.id)
    written = item.imaging_spec.acquisition

    # What "Set up on Devices" does (fromStructure), what the pane would save
    # (toStructure), and what Start would send (toPayload).
    script = (
        f"const P = require({json.dumps(str(PLAN_JS))});"
        "const plan = P.fromStructure(JSON.parse(process.argv[1]));"
        "console.log(JSON.stringify({structure: P.toStructure(plan),"
        " payload: P.toPayload(plan, ['e01']), problems: P.validate(plan, ['e01'])}));"
    )
    out = subprocess.run(
        [node, "-e", script, json.dumps(written)], capture_output=True, text=True, timeout=30
    )
    assert out.returncode == 0, out.stderr
    pane = json.loads(out.stdout)
    assert pane["problems"] == []
    assert pane["structure"] == written
    # And the run it starts is recorded on the item in the same shape.
    assert structure_from_payload(pane["payload"]) == written


def test_a_spec_the_rig_could_not_run_is_refused_with_the_reason(file_context_store):
    cs = file_context_store
    registry = get_tool_registry()
    ctx = {"agent": SimpleNamespace(context_store=cs, mode="plan")}

    def write(**changes):
        return asyncio.run(
            registry.execute("write_imaging_spec", {**SIX_TO_HATCHING, **changes}, ctx)
        )

    assert "488 nm power 40 % is outside 2 to 6 %" in write(laser_powers={"488": 40})
    assert "not one the Operate pane holds" in write(stop_condition="pretzel")
    assert "does not route it" in write(laser_powers={"561": 10})
    assert "num_slices=900" in write(num_slices=900)
    assert "No laser preset '637'" in write(laser_config="637", laser_powers=None)
    assert cs.get_root_campaigns(status=None) == []  # a refusal leaves nothing behind

    # Said in words, an ending is the pane's spec string.
    assert "after 8 h" in write(stop_condition="8 hours")


def test_two_strains_are_two_specs_in_one_plan_addressed_by_id(file_context_store):
    cs = file_context_store
    agent = SimpleNamespace(context_store=cs, mode="plan")
    registry = get_tool_registry()
    ctx = {"agent": agent}
    run = lambda name, args: asyncio.run(registry.execute(name, args, ctx))  # noqa: E731

    said = run("write_plan", {"title": "Hatching, N2 against the mutant", "prose": "Why."})
    plan_id = said.split("id: ")[1].rstrip(")")
    n2 = {**SIX_TO_HATCHING, "name": "N2", "strain": "N2", "plan": plan_id}
    mut = {**SIX_TO_HATCHING, "name": "mutant", "plan": plan_id, "cadence_s": 120}
    run("write_imaging_spec", n2)
    run("write_imaging_spec", mut)

    a, b = sorted(cs.get_plan_items(campaign_id=plan_id), key=lambda i: i.phase_order)
    assert cs.get_campaign(plan_id).summary == "Why."
    assert (a.imaging_spec.acquisition["cadence_s"], b.imaging_spec.acquisition["cadence_s"]) == (
        180,
        120,
    )
    # With two specs to tell apart, the one with no strain is asked after.
    report = asyncio.run(validate_plan(campaign_id=plan_id, context={"agent": agent}))
    assert (
        "'mutant': missing imaging spec fields: strain" in report
        and "control" not in report.lower()
    )

    # A spec is revised by its id; what the revision does not say is kept.
    run("write_imaging_spec", {**mut, "item": b.id, "strain": "CB1370", "plan": None})
    b2 = cs.get_plan_item(b.id)
    assert b2.imaging_spec.strain == "CB1370" and b2.imaging_spec.num_embryos == 6
    assert len(cs.get_plan_items(campaign_id=plan_id)) == 2
    # Two strains is a comparison, and N2 is in it.
    report = asyncio.run(validate_plan(campaign_id=b.id, context={"agent": agent}))
    assert "No issues found" in report, report


def test_a_flat_plan_from_before_still_loads_and_runs(file_context_store):
    cs = file_context_store
    agent = SimpleNamespace(context_store=cs, mode="plan")
    cid = cs.create_campaign(description="Nerve ring formation study")
    phase = cs.create_campaign(description="Phase 1, pilot", parent_id=cid)
    legacy = {
        "strain": "OH904",
        "num_slices": 80,
        "exposure_ms": 10.0,
        "interval_s": 180,
        "laser_wavelength_nm": 488,
        "laser_power_pct": 3.0,
        "stop_condition": "hatching",
        "num_embryos": 4,
    }
    pid = cs.create_plan_item(campaign_id=phase, type="imaging", title="Pilot", spec=legacy)

    item = cs.resolve_plan_item("1.1", campaign_id=cid)
    assert item.id == pid and item.imaging_spec.acquisition is None
    assert item.imaging_spec.interval_s == 180
    from dataclasses import asdict

    acq = effective_acquisition(asdict(item.imaging_spec))
    assert acq["cadence_s"] == 180 and acq["stop_condition"] == "hatching"
    assert acq["laser_powers"] == {"488": 3.0}

    report = asyncio.run(validate_plan(campaign_id=cid, context={"agent": agent}))
    assert "PASS" in report and "'Pilot':" not in report
    # A plan with phases is a study, and this one has no control: still said.
    assert "control" in report.lower()
