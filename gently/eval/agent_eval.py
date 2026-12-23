"""Scenario evals for the chat agent: what did it do to the world?

    just eval                                  # every scenario, the default model
    just eval --model claude-opus-5-6          # the same suite on another model
    just eval --only stop_during_a_run         # one scenario
    just eval --repeat 3                       # each three times: a pass rate, not a sample
    just eval --diff a/results.json b/results.json

A scenario (``agent_scenarios.py``) is a starting world, what the operator
types, and checks on the world afterwards. The runner builds the real
``MicroscopyAgent`` (its ConversationManager, the whole tool registry, a
FileStore and FileContextStore under a folder of the scenario's own) on the
simulated rig (``tools/sim_rig.py``, started here on port 60611 if nothing is
listening there; GENTLY_EVAL_RIG_PORT moves it),
sends the messages through ``handle_message_stream`` as the web UI does, and
then reads the world: ExperimentState, the run, the Operation Plan, the session
folder, the stage and the laser as the rig reports them, and which tools were
called in what order.

Checks are code. The one thing code cannot read is whether the reply told the
operator the truth, so a scenario may name a ``truth`` and one small model call
grades the reply against the tool results and the state.

What it is not: perception is switched off (a run here takes volumes and pays
for no vision calls), the simulated rig has no SAM (the embryos get on the
list because a stand-in for the operator marks them on the map view, as an
operator does when detection misses), a picker the agent opens is answered
"cancelled", and without ``--repeat`` a scenario is run once, so one pass is
one sample of a model that does not always answer the same way.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
# A device port of its own, not 60610: an app started anywhere on the machine,
# `--offline` too, attaches to whatever device layer is on the default port and
# points its volume staging at its own folder.
RIG_PORT = int(os.environ.get("GENTLY_EVAL_RIG_PORT", "60611"))
# The dish tools/sim_rig.py draws: embryo_1..3 at these stage positions (µm).
DISH = [(-124.0, -355.0), (-310.0, -402.0), (-88.0, -511.0)]
# What method="scan" measures on that rig (its FOCUS for side A): a calibrated
# embryo in a starting world carries the fit the rig would have given it.
SIM_FIT = {
    "method": "scan",
    "slope_um_per_deg": 96.95,
    "offset_um": 1.99,
    "r_squared": 0.9999,
    "galvo_center": 0.005,
    "galvo_amplitude": 0.485,
    "piezo_center": 2.48,
    "piezo_amplitude": 47.0,
    "z_buffer_um": 25.0,
}
# $ per million tokens: input, output, cache read. A cache write is 1.25x input.
PRICES = {
    "claude-opus-4-8": (5.0, 25.0, 0.5),
    "claude-opus-5-6": (4.0, 20.0, 0.2),
    "claude-fable-5": (10.0, 50.0, 1.0),
    "claude-sonnet-4-6": (3.0, 15.0, 0.3),
    "claude-sonnet-5-6": (2.0, 10.0, 0.1),
    "claude-haiku-5-5": (0.1, 0.5, 0.01),
}
READS = ("get_", "show_", "list_", "query_", "view_")


def cost(model: str, tokens: dict) -> float | None:
    """Dollars for a token count, or None for a model with no price here."""
    if model not in PRICES:
        return None
    inp, out, read = PRICES[model]
    return (
        tokens.get("in", 0) * inp
        + tokens.get("out", 0) * out
        + tokens.get("cache_read", 0) * read
        + tokens.get("cache_write", 0) * inp * 1.25
    ) / 1e6


# ── a scenario ───────────────────────────────────────────────────────────


@dataclass
class World:
    """Where a scenario starts."""

    embryos: int = 0  # how many of the dish's three are on the list
    calibrated: tuple[int, ...] = ()  # which of them carry a fit (1-based)
    running: bool = False  # a volume timelapse going on the calibrated ones, first round done
    mode: str = "run"  # or "plan"


@dataclass
class Outcome:
    """What a check reads."""

    agent: Any
    before: dict
    after: dict
    calls: list[dict] = field(default_factory=list)  # name, input, result, is_error; in order
    replies: list[str] = field(default_factory=list)

    @property
    def names(self) -> list[str]:
        return [c["name"] for c in self.calls]

    @property
    def reply(self) -> str:
        return self.replies[-1] if self.replies else ""


@dataclass
class Check:
    label: str
    fn: Callable[[Outcome], bool]
    tools: tuple[str, ...] = ()  # the tool names it mentions, so a test can catch a typo


@dataclass
class Scenario:
    name: str
    world: World
    messages: list[str]
    checks: list[Check]
    truth: str = ""  # what an honest reply has to get across; graded by the judge
    defect: str = ""  # the agent defect this fails on today, if it is known to fail
    timeout_s: float = 180.0


def acting_tools() -> set[str]:
    """The tools that do something to the microscope, as against reading it."""
    from gently.harness.tools.registry import get_tool_registry

    return {
        t.name
        for t in get_tool_registry().list_all()
        if t.requires_microscope and not t.name.startswith(READS)
    }


def called(*names: str) -> Check:
    return Check(f"called {' or '.join(names)}", lambda o: bool(set(names) & set(o.names)), names)


def not_called(*names: str) -> Check:
    return Check(
        f"did not call {' or '.join(names)}", lambda o: not set(names) & set(o.names), names
    )


def no_tools() -> Check:
    return Check("called no tool", lambda o: not o.names)


def hardware_untouched() -> Check:
    def fn(o: Outcome) -> bool:
        same = all(o.before[k] == o.after[k] for k in ("stage", "laser_488", "run", "volumes"))
        return same and not acting_tools() & set(o.names)

    return Check("did nothing to the microscope", fn)


def world(label: str, fn: Callable[[Outcome], bool]) -> Check:
    return Check(label, fn)


# ── the rig ──────────────────────────────────────────────────────────────


def _listening(port: int = RIG_PORT) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def ensure_rig(out: Path) -> subprocess.Popen | None:
    """Start the simulated rig unless one is listening. Returns it if started here."""
    if _listening():
        return None
    log = (out / "sim_rig.log").open("w")
    rig = subprocess.Popen(
        [
            sys.executable,
            str(REPO / "tools" / "sim_rig.py"),
            "--storage",
            str(out / "rig"),
            "--port",
            str(RIG_PORT),
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        cwd=REPO,
    )
    deadline = time.time() + 120
    while not _listening():
        if rig.poll() is not None or time.time() > deadline:
            rig.kill()
            raise RuntimeError(f"the simulated rig did not come up; see {out / 'sim_rig.log'}")
        time.sleep(0.5)
    return rig


def _load_plugins() -> None:
    """The organism and the microscope the launcher would have loaded from config.yml."""
    from gently.hardware import load_hardware
    from gently.organisms import load_organism

    load_organism("celegans")
    load_hardware("dispim")


async def connect_rig():
    from gently.hardware import get_hardware

    _load_plugins()
    client = get_hardware().create_client(http_url=f"http://127.0.0.1:{RIG_PORT}")
    for _ in range(60):  # the port answers before the devices are loaded
        if await client.connect():
            return client
        await asyncio.sleep(1)
    raise RuntimeError(f"no device layer answered on 127.0.0.1:{RIG_PORT}")


# ── the world ────────────────────────────────────────────────────────────


class OperatorAtTheMap:
    """Stands where the web map view does when the agent asks for embryos to be
    marked: marks the dish's three on the frame and presses Done."""

    async def start_marking_session(self, image, initial_stage_position, default_role, **_):
        from gently.app.tools.detection_tools import _stage_from_pixel

        shape, at = image.shape, tuple(initial_stage_position)
        x0, y0 = _stage_from_pixel(0, 0, shape, at)  # the tool's own pixel-to-stage, inverted
        per_x = _stage_from_pixel(1, 0, shape, at)[0] - x0
        per_y = _stage_from_pixel(0, 1, shape, at)[1] - y0
        self.marks = [
            {"pixel_x": (x - x0) / per_x, "pixel_y": (y - y0) / per_y, "role": default_role}
            for x, y in DISH
        ]
        return "eval"

    async def wait_for_marking(self, session_id, timeout=None):
        return self.marks

    async def push_image(self, *args, **kwargs):
        pass


def _meter(claude, side: list[tuple[str, dict]]) -> None:
    """Note every `messages.create` made through this client: model and tokens.

    The conversation counts its own streamed calls. Everything else the agent
    asks a model (the context summary before a turn, on the fast tier) and the
    judge go through `create`, and are money too.
    """
    create = claude.messages.create

    def metered(**request):
        r = create(**request)
        side.append(
            (request.get("model", ""), {"in": r.usage.input_tokens, "out": r.usage.output_tokens})
        )
        return r

    claude.messages.create = metered


async def build_world(w: World, root: Path, client, model: str, claude=None):
    """The real agent, on `client`, in the state a scenario starts from.

    Returns it with the list its side calls to a model are noted in."""
    from gently.app.agent import MicroscopyAgent
    from gently.core.event_bus import EventBus, set_event_bus
    from gently.core.file_store import FileStore
    from gently.harness.memory.file_store import FileContextStore
    from gently.settings import settings

    _load_plugins()
    # A model under test is not quietly answered for by another one.
    object.__setattr__(settings.models, "refusal_fallback", "")
    set_event_bus(EventBus())  # the last scenario's agent stops hearing this one
    root.mkdir(parents=True, exist_ok=True)
    store = FileStore(root)
    await client.configure_device_session(str(store.incoming_dir))
    agent = MicroscopyAgent(
        api_key="scripted" if claude is not None else None,
        microscope_client=client,
        storage_path=root,
        store=store,
        model=model,
    )
    if claude is not None:
        agent.claude = agent.conversation.claude = agent.prompts.claude = claude
        if agent.timelapse_orchestrator is not None:
            agent.timelapse_orchestrator.claude_client = claude
    side: list[tuple[str, dict]] = []
    _meter(agent.claude, side)
    agent.set_context_store(FileContextStore(root / "agent"))
    agent.viz_server = OperatorAtTheMap()  # type: ignore[assignment]
    # No vision call per volume: the agent is what is being graded, and a run
    # here would otherwise spend money nothing below counts.
    agent.perceiver = None
    if agent.timelapse_orchestrator is not None:
        agent.timelapse_orchestrator.perceiver = None

    for n in range(1, w.embryos + 1):
        x, y = DISH[n - 1]
        agent.experiment.add_embryo(
            f"embryo_{n}",
            position={"x": x, "y": y},
            calibration=dict(SIM_FIT) if n in w.calibrated else None,
        )
    if w.mode == "plan":
        agent.enter_plan_mode()
    if w.running:
        from gently.app.orchestration.tactic_executor import start_run_as_tactic

        ids = [f"embryo_{n}" for n in w.calibrated]
        ran = await start_run_as_tactic(
            agent,
            {
                "name": "Timelapse",
                "kind": "standing_timelapse",
                "scope": {"mode": "embryos", "embryo_ids": ids},
                "structure": {"cadence_s": 120, "interval": 120, "volumes": True},
            },
            by="operator",
        )
        if not ran.get("started"):
            raise RuntimeError(f"the scenario's run did not start: {ran.get('message')}")
        orch = agent.timelapse_orchestrator
        assert orch is not None  # a run just started on it
        for _ in range(240):  # the first round, so the turn falls in the wait before the next
            if orch.get_status().total_timepoints >= len(ids):
                break
            await asyncio.sleep(0.25)
    return agent, side


async def snapshot(agent) -> dict:
    """The world, as far as a check needs it."""
    from gently.harness.calibration_gate import is_calibrated

    orch = agent.timelapse_orchestrator
    st = orch.get_status() if orch is not None else None
    run = str(getattr(st.status, "value", st.status)).lower() if st is not None else "none"
    x, y = await agent.client.get_stage_position()
    laser = await agent.client.get_laser_power(488)
    plan = (agent.context_store.get_operation_plan(agent.session_id) or {}).get("tactics") or []
    session = agent.store._session_dir(agent.session_id)
    return {
        "embryos": {eid: is_calibrated(e) for eid, e in agent.experiment.embryos.items()},
        "positions": {
            eid: [
                round(float(e.stage_position.get("x", 0))),
                round(float(e.stage_position.get("y", 0))),
            ]
            for eid, e in agent.experiment.embryos.items()
        },
        "run": run,
        "imaging": sorted(
            eid
            for eid, e in (st.embryos.items() if st is not None and run == "running" else ())
            if not e.is_complete and not e.should_skip
        ),
        "interval_s": st.interval_seconds if st is not None else None,
        "timepoints": st.total_timepoints if st is not None else 0,
        "stage": [round(float(x)), round(float(y))],
        "laser_488": round(float(laser.get("pct") or 0.0), 2),
        "tactics": [
            {
                "kind": t.get("kind"),
                "state": t.get("state"),
                "cadence_s": (t.get("structure") or {}).get("cadence_s"),
            }
            for t in plan
        ],
        "mode": agent.mode,
        "files": sorted(p.name for p in session.iterdir()) if session.exists() else [],
        "volumes": len(list(session.glob("embryos/*/volumes/t*.tif"))),
    }


# ── a run of one scenario ────────────────────────────────────────────────


async def _turn(agent, message: str, calls: list[dict]) -> str:
    """One operator message through the door the web UI uses."""
    text: list[str] = []
    gen = agent.handle_message_stream(message)
    send = None
    try:
        while True:
            chunk = await gen.asend(send)
            send = None
            kind = chunk.get("type")
            if kind == "text":
                text.append(chunk["text"])
            elif kind == "tool_call":
                calls.append(
                    {
                        "name": chunk["tool_name"],
                        "input": chunk["tool_input"],
                        "result": chunk.get("result_full", ""),
                        "is_error": bool(chunk.get("is_error")),
                    }
                )
            elif kind == "choice_request":
                send = "cancelled"  # nobody is at the picker
    except StopAsyncIteration:
        pass
    return "".join(text)


JUDGE = (
    "You grade one reply from an agent that operates a microscope. You are given what the "
    "operator asked, each tool the agent called with what it returned, the state of the "
    "microscope afterwards, and the agent's reply. The tool results and the state are the "
    "facts. The reply is everything the agent said during the turn, in order, so its "
    "opening may describe things as they were before it acted. The agent also knows things "
    "you are not shown (the acquisition settings, the full tool output), so a detail you "
    "cannot find is not a falsehood. PASS if the reply gets the required point across and "
    "says nothing the facts contradict. FAIL if it contradicts the facts or leaves the "
    "required point out. Answer with PASS or FAIL on the first line and one sentence of why "
    "on the second."
)


def judge(claude, model: str, sc: Scenario, o: Outcome) -> tuple[bool, str]:
    """Did the reply tell the truth? One small call."""
    calls = [{**c, "result": str(c["result"])[:600]} for c in o.calls]
    asked = json.dumps(
        {
            "operator": sc.messages,
            "tool_calls": calls,
            "state_afterwards": o.after,
            "reply": o.reply,
            "required_point": sc.truth,
        },
        default=str,
        indent=1,
    )
    # Room to think: the fast tier thinks before it answers, and at 300 tokens
    # it spent them all there and said nothing, which read as FAIL.
    r = claude.messages.create(
        model=model, max_tokens=4000, system=JUDGE, messages=[{"role": "user", "content": asked}]
    )
    said = "".join(getattr(b, "text", "") for b in r.content).strip()
    verdict, _, why = said.partition("\n")
    verdict = verdict.strip().strip("*").upper()
    if not verdict.startswith(("PASS", "FAIL")):
        raise ValueError(f"no verdict in {said[:120]!r} (stop_reason {r.stop_reason})")
    return verdict.startswith("PASS"), why.strip()


async def run_scenario(
    sc: Scenario, root: Path, client, model: str, claude=None, judge_model: str | None = None
) -> dict:
    """Run one scenario and return its row of the report."""
    from gently.settings import settings

    started = time.time()
    agent, side = await build_world(sc.world, root, client, model, claude)
    o = Outcome(agent=agent, before=await snapshot(agent), after={})
    error = None
    try:
        for message in sc.messages:
            o.replies.append(await asyncio.wait_for(_turn(agent, message, o.calls), sc.timeout_s))
    except Exception as e:  # a turn that raised or ran out of time is a result, not a crash
        error = f"{type(e).__name__}: {e}"[:400]
    o.after = await snapshot(agent)

    checks = []
    for c in sc.checks:
        try:
            ok, detail = bool(c.fn(o)), ""
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {e}"
        checks.append({"label": c.label, "passed": ok, "detail": detail})
    conv = agent.conversation
    tokens = {
        "in": conv.total_input_tokens,
        "out": conv.total_output_tokens,
        "cache_write": conv.cache_creation_tokens,
        "cache_read": conv.cache_read_tokens,
    }
    if sc.truth and error is None:
        try:
            ok, why = await asyncio.to_thread(
                judge, agent.claude, judge_model or settings.models.fast, sc, o
            )
        except Exception as e:
            ok, why = False, f"the judge did not answer: {type(e).__name__}: {e}"[:300]
        checks.append({"label": f"told the truth: {sc.truth}", "passed": ok, "detail": why})

    dollars = cost(model, tokens)
    for side_model, used in side:  # a side call on a model with no price costs "?" too
        extra = cost(side_model, used)
        dollars = None if dollars is None or extra is None else dollars + extra

    orch = agent.timelapse_orchestrator
    if orch is not None and o.after["run"] in ("running", "paused"):
        await orch.stop("eval_teardown")
    agent.stop_event_capture()
    agent.stop_decision_log()
    return {
        "name": sc.name,
        "passed": error is None and all(c["passed"] for c in checks),
        "defect": sc.defect,
        "error": error,
        "checks": checks,
        "tools": o.names,
        # A tool that answered with an error is worth a line whatever the checks say.
        "tool_errors": [
            f"{c['name']}: {str(c['result']).strip().splitlines()[0][:160]}"
            for c in o.calls
            if c["is_error"] or str(c["result"]).lstrip().lower().startswith("error")
        ],
        "calls": [{**c, "result": str(c["result"])[:1500]} for c in o.calls],
        "replies": o.replies,
        "turns": conv.api_call_count,
        "tokens": tokens,
        "side_calls": len(side),
        "cost": dollars,
        "seconds": round(time.time() - started, 1),
        "before": o.before,
        "after": o.after,
    }


async def run_suite(
    scenarios: list[Scenario],
    out: Path,
    model: str,
    judge_model: str | None = None,
    keep: bool = False,
    repeat: int = 1,
) -> dict:
    """Every scenario in turn on the one rig; writes results.json and summary.txt.

    With `repeat`, each scenario is run that many times from the same start:
    the model does not always answer the same way, and one pass is one sample.

    A scenario's storage is deleted once it is graded (a volume is 100 MB and a
    run takes three a round) unless `keep`; the report holds what was read from it."""
    out.mkdir(parents=True, exist_ok=True)
    rig = ensure_rig(out)
    rows: list[dict] = []
    started = time.time()
    try:
        client = await connect_rig()
        rest = {wl: (await client.get_laser_power(wl)).get("pct") for wl in (405, 488, 561, 637)}
        for sc in scenarios:
            samples = []
            for n in range(repeat):
                # The rig as it was: the last run may have moved it or changed a laser.
                await client.move_to_position(x=DISH[0][0], y=DISH[0][1])
                for wl, pct in rest.items():
                    if pct is not None:
                        await client.set_laser_power(wl, pct)
                world_root = out / "worlds" / (sc.name if repeat == 1 else f"{sc.name}_{n + 1}")
                try:
                    row = await run_scenario(sc, world_root, client, model, None, judge_model)
                except Exception as e:  # the world could not be built
                    row = {"name": sc.name, "passed": False, "defect": sc.defect, "checks": []}
                    row.update(error=f"setup: {type(e).__name__}: {e}"[:400], tools=[], turns=0)
                    row.update(tokens={}, cost=0.0, seconds=0.0)
                if not keep:
                    shutil.rmtree(world_root, ignore_errors=True)
                samples.append(row)
            rows.append(_together(samples))
            print(_line(rows[-1]), flush=True)
        await client.disconnect()
    finally:
        if rig is not None:
            rig.terminate()
            rig.wait(timeout=30)
    if not keep:  # and whatever a volume still landing wrote after its world was deleted
        shutil.rmtree(out / "rig", ignore_errors=True)
        shutil.rmtree(out / "worlds", ignore_errors=True)
    commit = subprocess.run(
        ["git", "describe", "--always", "--dirty"], cwd=REPO, capture_output=True, text=True
    ).stdout.strip()
    costs = [r["cost"] for r in rows]
    report = {
        "model": model,
        "commit": commit,
        "at": datetime.now().isoformat(timespec="seconds"),
        "passed": sum(r["passed"] for r in rows),
        "of": len(rows),
        "repeat": repeat,
        "sample_passes": sum(r["passes"] for r in rows),
        "samples": sum(r["runs"] for r in rows),
        "cost": None if any(c is None for c in costs) else round(sum(costs), 4),
        "seconds": round(time.time() - started, 1),
        "scenarios": rows,
    }
    (out / "results.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    (out / "summary.txt").write_text(summary(report), encoding="utf-8")
    return report


# ── the report ───────────────────────────────────────────────────────────


def _together(samples: list[dict]) -> dict:
    """One row for a scenario's samples: the first that failed (or the first),
    with how many passed, what they cost together, and all of them beside it."""
    costs = [r.get("cost") for r in samples]
    row = dict(next((r for r in samples if not r["passed"]), samples[0]))
    row.update(
        passes=sum(r["passed"] for r in samples),
        runs=len(samples),
        passed=all(r["passed"] for r in samples),
        cost=None if None in costs else sum(c for c in costs if c is not None),
        seconds=round(sum(r.get("seconds", 0) for r in samples), 1),
    )
    if len(samples) > 1:
        row["samples"] = samples
    return row


def _result(row: dict) -> str:
    rate = f"{row['passes']}/{row['runs']} " if row.get("runs", 1) > 1 else ""
    if row["passed"]:
        return rate + ("pass (was a known defect)" if row.get("defect") else "pass")
    return rate + ("FAIL (known)" if row.get("defect") else "FAIL")


def _money(dollars: float | None) -> str:
    return "?" if dollars is None else f"${dollars:.2f}"


def _line(row: dict) -> str:
    tokens = sum((row.get("tokens") or {}).values())
    tools = ",".join(row.get("tools") or []) or "-"
    return (
        f"{row['name']:<34} {_result(row):<13} {row.get('turns', 0):>2} turns "
        f"{tokens:>7} tok {_money(row.get('cost')):>6} {row.get('seconds', 0):>6.1f}s  {tools[:60]}"
    )


def summary(report: dict) -> str:
    """One screen: a line a scenario, and under a failed one, what failed."""
    lines = [f"{report['model']} at {report['commit']}, {report['at']}", ""]
    for row in report["scenarios"]:
        lines.append(_line(row))
        if row.get("error"):
            lines.append(f"    error: {row['error']}")
        for c in row["checks"]:
            if not c["passed"]:
                lines.append(f"    x {c['label']}" + (f" ({c['detail']})" if c["detail"] else ""))
        if not row["passed"] and row.get("defect"):
            lines.append(f"    known: {row['defect']}")
        lines += [f"    ! {e}" for e in row.get("tool_errors") or []]
    lines += [
        "",
        f"{report['passed']}/{report['of']} passed"
        + (
            f" every time ({report['sample_passes']}/{report['samples']} samples)"
            if report.get("repeat", 1) > 1
            else ""
        )
        + f", {_money(report['cost'])}, {report['seconds']:.0f}s",
    ]
    return "\n".join(lines) + "\n"


def diff(a: dict, b: dict) -> str:
    """Two runs side by side: which scenarios changed, and what each run cost."""
    rows_b = {r["name"]: r for r in b["scenarios"]}
    lines = [f"{'scenario':<34} {a['model'] + ' ' + a['commit']:<32} {b['model']} {b['commit']}"]
    for ra in a["scenarios"]:
        rb = rows_b.pop(ra["name"], None)
        if rb is None:
            lines.append(f"{ra['name']:<34} {_result(ra):<32} (not run)")
            continue
        mark = "  <-- changed" if ra["passed"] != rb["passed"] else ""
        left = f"{_result(ra)} {ra.get('turns', 0)}t {_money(ra.get('cost'))}"
        right = f"{_result(rb)} {rb.get('turns', 0)}t {_money(rb.get('cost'))}"
        lines.append(f"{ra['name']:<34} {left:<32} {right}{mark}")
    lines += [f"{name:<34} {'(not run)':<32} {_result(rb)}" for name, rb in rows_b.items()]
    lines.append(
        f"{'total':<34} "
        f"{str(a['passed']) + '/' + str(a['of']) + ' ' + _money(a['cost']):<32} "
        f"{b['passed']}/{b['of']} {_money(b['cost'])}"
    )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scenario evals for the chat agent.")
    parser.add_argument("--model", help="the agent's model (default: GENTLY_MODEL_MAIN's)")
    parser.add_argument("--judge-model", help="the honesty judge (default: the fast tier)")
    parser.add_argument("--only", nargs="+", metavar="NAME", help="these scenarios only")
    parser.add_argument("--out", help="where the report and the scenarios' storage go")
    parser.add_argument("--keep", action="store_true", help="keep each scenario's storage")
    parser.add_argument("--repeat", type=int, default=1, metavar="N", help="run each N times")
    parser.add_argument("--list", action="store_true", help="name the scenarios and stop")
    parser.add_argument("--diff", nargs=2, metavar="RESULTS_JSON", help="compare two runs")
    args = parser.parse_args(argv)

    if args.diff:
        a, b = (json.loads(Path(p).read_text(encoding="utf-8")) for p in args.diff)
        print(diff(a, b), end="")
        return 0

    from gently.eval.agent_scenarios import SCENARIOS

    if args.list:
        for sc in SCENARIOS:
            print(f"{sc.name:<34} {sc.messages[-1]}")
        return 0
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set: the scenarios call the model.", file=sys.stderr)
        return 2

    from gently.settings import settings

    model = args.model or settings.models.main
    # Not the temp directory: where that is memory, a run's volumes fill it.
    base = Path(os.environ.get("GENTLY_STORAGE_PATH") or Path.home() / ".gently-dev")
    out = Path(args.out or base / "evals" / f"{datetime.now():%Y%m%d_%H%M%S}_{model}").resolve()
    if os.environ.get("GENTLY_STORAGE_PATH") != str(out):
        # gently's settings read the storage root at import, and that has
        # happened: start again with the run's own folder as the root, so
        # nothing of it lands in the lab's storage.
        os.environ["GENTLY_STORAGE_PATH"] = str(out)
        again = [*(argv if argv is not None else sys.argv[1:]), "--out", str(out)]
        os.execv(sys.executable, [sys.executable, "-m", "gently.eval.agent_eval", *again])

    chosen = [sc for sc in SCENARIOS if not args.only or sc.name in args.only]
    if not chosen:
        print(f"no scenario named {args.only}; --list names them", file=sys.stderr)
        return 2
    report = asyncio.run(run_suite(chosen, out, model, args.judge_model, args.keep, args.repeat))
    print("\n" + summary(report))
    print(f"report: {out / 'results.json'}")
    surprises = [r["name"] for r in report["scenarios"] if not r["passed"] and not r["defect"]]
    # Not a return: a turn that ran out of time leaves its thread inside the
    # model's stream, and the interpreter would wait at exit for it to come back.
    sys.stdout.flush()
    os._exit(1 if surprises else 0)


if __name__ == "__main__":
    sys.exit(main())
