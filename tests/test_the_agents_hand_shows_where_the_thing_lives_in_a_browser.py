"""The agent's hand, shown on the panel where the thing lives, in a real browser.

"When the agent changes something it must show up in the GUI where that thing
lives, marked as the agent's doing." The app runs offline on a storage root of
its own, and the test acts as the agent through the agent's own tool executor
(a door the launcher below adds for it): the Stage panel is outlined with the
tool's name while the tool runs and keeps an "agent" chip after; the
Acquisition pane's fields the agent set are labelled; the tactic the agent put
on the plan carries its name. None of it needs a reload, and the operator's
own hand on a panel takes the chip away.

Skips where there is no Chromium (`python -m playwright install chromium`).
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from gently.core.file_store import FileStore

sync_api = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[1]

# launch_gently, with two routes a test needs and the app must not have:
# run a tool as the agent does, and give the offline client a stage that moves.
LAUNCHER = """
import asyncio
import launch_gently
from gently.ui.web import server as S

_init = S.VisualizationServer.__init__


def init(self, *a, **k):
    _init(self, *a, **k)
    pos = [0.0, 0.0]

    @self.app.post("/_test/fake-stage")
    async def fake_stage():
        client = self.agent_bridge.agent.client

        async def move(x, y, **_):
            await asyncio.sleep(1.5)
            pos[:] = [float(x), float(y)]
            return {"success": True}

        async def where():
            return tuple(pos)

        async def envelope():
            return None

        client.move_to_position, client.get_stage_position = move, where
        client.get_stage_envelope = envelope
        return {"ok": True}

    @self.app.post("/_test/agent-tool")
    async def agent_tool(body: dict):
        run = self.agent_bridge.agent.conversation._execute_single_tool
        return {"result": await run(body["name"], body["input"])}


S.VisualizationServer.__init__ = init
launch_gently.cli_main()
"""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"no browser to drive here ({str(exc).splitlines()[0]})")
        yield b
        b.close()


@pytest.fixture(scope="module")
def app(tmp_path_factory, browser):
    root = tmp_path_factory.mktemp("gently-shared-view")
    store = FileStore(root=root)
    store.create_session("shared", name="Shared view")
    for n in (1, 2, 3):
        store.register_embryo(
            "shared", f"embryo_{n}", position_coarse={"x": 1000.0 * n, "y": 500.0}
        )
    port = _free_port()
    log = (root / "launch.log").open("w")
    env = {
        **os.environ,
        "GENTLY_STORAGE_PATH": str(root),
        "GENTLY_VIZ_PORT": str(port),
        # A port nothing listens on: a device layer already running on this
        # machine (a rig, or somebody's simulated one) is not this test's.
        "GENTLY_DEVICE_PORT": str(_free_port()),
        "ANTHROPIC_API_KEY": "",
        "GENTLY_NO_AUTH": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", LAUNCHER, "--offline", "--no-api", "--no-auth", "--no-browser"],
        cwd=REPO,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    url = f"http://localhost:{port}"

    def post(path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            url + path,
            data=json.dumps(body or {}).encode(),
            method="POST",
            headers={"content-type": "application/json"},
        )
        return json.loads(urllib.request.urlopen(req, timeout=30).read())

    def wait_for(what, call):
        deadline = time.time() + 90
        while True:
            try:
                return call()
            except Exception:
                if proc.poll() is not None or time.time() > deadline:
                    tail = (root / "launch.log").read_text()[-3000:]
                    pytest.fail(f"the app on {url} never {what}:\n{tail}")
                time.sleep(0.5)

    try:
        wait_for(
            "answered", lambda: urllib.request.urlopen(f"{url}/api/sessions", timeout=2).read()
        )
        # Past the launch gate the way "Make live" goes (see the hardware
        # timeline's browser test): the gate's remembered choices are not written.
        wait_for("let a session open", lambda: post("/api/sessions/shared/resume"))
        post("/_test/fake-stage")
        yield {
            "url": url,
            "post": post,
            "tool": lambda name, **inp: post("/_test/agent-tool", {"name": name, "input": inp}),
        }
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def _chip(page, selector: str) -> str:
    return page.evaluate(
        "s => getComputedStyle(document.querySelector(s), '::after').content", selector
    )


def test_the_agents_hand_is_on_the_panel_it_touched(app, browser):
    page = browser.new_page(viewport={"width": 1500, "height": 950})
    page.goto(f"{app['url']}/#devices", wait_until="domcontentloaded")
    stage = "#op-stage-panel"
    page.wait_for_selector(stage, state="visible", timeout=20_000)
    page.wait_for_function("typeof SharedView !== 'undefined'")
    assert page.locator(f"{stage}[data-sv-by]").count() == 0

    # While the agent's tool runs, the panel says which tool.
    moving = threading.Thread(target=lambda: app["tool"]("move_stage", x=2000, y=500))
    moving.start()
    page.wait_for_selector(f"{stage}[data-sv-live]", timeout=10_000)
    assert "agent · move_stage" in _chip(page, stage)
    moving.join()
    # Afterwards it keeps the agent's mark, and what the agent did.
    page.wait_for_selector(f'{stage}[data-sv-by="agent"]:not([data-sv-live])', timeout=10_000)
    assert "move_stage" in _chip(page, stage)
    assert page.locator(stage).get_attribute("data-sv-what") == "move_stage(x=2000, y=500)"

    # The operator's own move makes the stage theirs again.
    app["post"]("/api/devices/stage/move", {"x": 1000, "y": 500})
    page.wait_for_selector(f"{stage}:not([data-sv-by])", timeout=10_000)

    # An embryo's settings: the fields the agent set carry its name.
    page.locator('.view-btn[data-view="acquire"]').click()
    page.wait_for_selector("#op-plan-slices", state="visible", timeout=10_000)
    assert page.locator("label[data-sv-agent]").count() == 0
    app["tool"](
        "modify_parameters",
        embryo_id="embryo_1",
        changes={"num_slices": 30, "laser_power_488_pct": 3.0},
        reason="less light",
    )
    page.wait_for_selector('label[for="op-plan-slices"][data-sv-agent]', timeout=10_000)
    page.wait_for_selector('label[for="op-plan-power-488"][data-sv-agent]', timeout=10_000)
    assert page.locator('label[for="op-plan-exposure"][data-sv-agent]').count() == 0
    assert "agent" in _chip(page, 'label[for="op-plan-slices"]')
    page.wait_for_selector('[data-sv="params"][data-sv-by="agent"]', timeout=10_000)

    # A tactic the agent puts on the plan is the agent's, on its card.
    app["post"](
        "/api/tactic_library",
        {"name": "Baseline", "kind": "standing_timelapse", "structure": {"cadence_s": 120}},
    )
    app["tool"]("apply_tactic", id_or_name="Baseline")
    page.locator("#op-acq-show-run").click(timeout=10_000)
    card = page.locator("#op-run-tactics .op-tcard", has_text="Baseline")
    card.locator(".sv-chip").wait_for(state="visible", timeout=10_000)
    assert card.locator(".sv-chip").inner_text() == "agent"

    # A page that loads afterwards is told the same: the marks are the
    # backend's, not this page's memory.
    page.close()
    late = browser.new_page(viewport={"width": 1500, "height": 950})
    late.goto(f"{app['url']}/#devices", wait_until="domcontentloaded")
    late.locator('.view-btn[data-view="acquire"]').click(timeout=20_000)
    late.wait_for_selector('label[for="op-plan-slices"][data-sv-agent]', timeout=20_000)
    late.wait_for_selector('[data-sv="params"][data-sv-by="agent"]', state="attached")
    late.close()
