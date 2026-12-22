"""The Projects page, driven in a real browser on a seeded store.

Beside the hardware timeline's browser test and launched the same way: the
real app, offline, no model key, on a storage root of its own. The store holds
one active project whose plan is items in no phase (one written by hand whose
draft found no model, one that only inherits from it) and one paused project.
A person opens the plan, works an item from its menu, sets one up on Devices,
and reads the matrix.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from gently.harness.memory.file_store import FileContextStore

sync_api = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[1]
SENTENCE = "Watch four embryos every 2 minutes"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _json(url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else (b"" if method != "GET" else None)
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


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
    root = tmp_path_factory.mktemp("gently-projects")
    cs = FileContextStore(root / "agent")
    project = cs.create_campaign(description="Does position predict the lag?", shorthand="timing")
    # As the + item form leaves it with no key: the sentence read, no draft.
    typed = cs.create_plan_item(
        campaign_id=project,
        type="imaging",
        title=SENTENCE,
        origin="manual",
        spec={
            "num_embryos": 4,
            "interval_s": 120,
            "draft": {"status": "unavailable", "assumptions": ["no model to ask"]},
        },
    )
    heir = cs.create_plan_item(
        campaign_id=project, type="imaging", title="The same, a second dish", inherit_from=typed
    )
    paused = cs.create_campaign(description="An older question", shorthand="shelved")
    cs.update_campaign(paused, status="paused")

    port = _free_port()
    log = (root / "launch.log").open("w")
    env = {
        **os.environ,
        "GENTLY_STORAGE_PATH": str(root),
        "GENTLY_VIZ_PORT": str(port),
        "ANTHROPIC_API_KEY": "",
        "GENTLY_NO_AUTH": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "launch_gently.py", "--offline", "--no-api", "--no-auth", "--no-browser"],
        cwd=REPO,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    url = f"http://localhost:{port}"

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
        wait_for("answered", lambda: _json(f"{url}/api/sessions"))
        # Past the launch gate with a new session, never by the gate's own
        # button: that writes the repo's remembered choices.
        wait_for("let a session start", lambda: _json(f"{url}/api/sessions/new", "POST", {}))
        yield {"url": url, "project": project, "typed": typed, "heir": heir, "paused": paused}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


@pytest.fixture
def page(browser, app):
    ctx = browser.new_context(viewport={"width": 1500, "height": 950})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    yield pg
    ctx.close()
    assert not errors, errors


def _shot(page, name):
    out = os.environ.get("PROJECT_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"{name}.png"), full_page=False)


def _plan(page, app):
    page.goto(f"{app['url']}/", wait_until="domcontentloaded")
    page.evaluate("switchTab('plans')")
    page.locator(".nav-campaign-item", has_text="timing").click(timeout=20_000)
    page.locator('[data-action="section"][data-section="plan"]').click(timeout=20_000)
    page.wait_for_selector(f"#item-{app['typed']}", timeout=20_000)
    return page


def _item(app, item_id):
    return _json(f"{app['url']}/api/campaigns/{app['project']}/items/{item_id}")["item"]


def test_a_paused_project_is_listed_and_says_so(page, app):
    _plan(page, app)
    rows = page.locator(".nav-campaign-item")
    assert rows.count() == 2
    assert "timing" in rows.nth(0).inner_text()
    assert "shelved" in rows.nth(1).inner_text() and "paused" in rows.nth(1).inner_text()
    _shot(page, "plan")


def test_an_item_is_marked_done_skipped_and_put_back_from_its_menu(page, app):
    _plan(page, app)
    row = page.locator(f"#item-{app['heir']}")
    row.locator('[data-action="item-menu"]').click()
    menu = row.locator(".pj-menu")
    menu.locator('[data-field="outcome"]').fill("hatched at 13 h")
    _shot(page, "item-menu")
    menu.locator('[data-action="item-complete"]').click()
    page.wait_for_selector(f"#item-{app['heir']} .dot-completed")
    done = _item(app, app["heir"])
    assert done["status"] == "completed" and done["outcome"] == "hatched at 13 h"
    # the menu did not open the side panel, and closed behind itself
    assert row.locator(".pj-menu").count() == 0
    assert not page.locator("#workspace.inspector-open").count()

    row.locator('[data-action="item-menu"]').click()
    row.locator('[data-action="item-accept"]').click()
    page.wait_for_selector(f"#item-{app['heir']} .dot-planned")
    row.locator('[data-action="item-menu"]').click()
    row.locator('[data-action="item-skip"]').click()
    page.wait_for_selector(f"#item-{app['heir']} .dot-skipped")
    row.locator('[data-action="item-menu"]').click()
    row.locator('[data-action="item-accept"]').click()
    page.wait_for_selector(f"#item-{app['heir']} .dot-planned")
    assert _item(app, app["heir"])["status"] == "planned"


@pytest.mark.parametrize("which", ["typed", "heir"])
def test_an_item_with_no_draft_is_set_up_on_devices(page, app, which):
    """No model key, so no draft to accept; and an item that only inherits has
    no spec of its own. Either still goes to Operate, with the cadence the
    sentence gave."""
    _plan(page, app)
    assert _item(app, app["heir"])["effective_acquisition"]["cadence_s"] == 120
    page.locator(f"#item-{app[which]}").click()
    setup = page.locator('#inspector-body [data-action="item-setup"]')
    setup.wait_for(timeout=20_000)
    _shot(page, f"inspector-{which}")
    # Devices was left on its map: the handoff brings Operate back up.
    page.evaluate("DevicesManager.switchView('map')")
    setup.click()
    banner = page.locator("#op-setup-banner")
    banner.wait_for(timeout=20_000)
    title = SENTENCE if which == "typed" else "The same, a second dish"
    assert title in banner.inner_text() and "timing" in banner.inner_text()
    assert page.locator("#devices-content.active").count() == 1
    assert page.locator("#devices-view-operate").is_visible()
    assert not page.locator("#devices-view-map").is_visible()
    assert page.locator("#op-tl-interval").input_value() == "2"
    assert page.locator("#op-plan-unit").input_value() == "min"
    _shot(page, f"operate-{which}")


def test_items_in_no_phase_are_counted_and_not_called_a_phase(page, app):
    _plan(page, app)
    page.locator('#plan-view-switcher [data-view="matrix"]').click()
    table = page.locator(".matrix-table")
    table.wait_for()
    assert table.locator("thead th").all_inner_texts()[0].strip().lower() == "phase"
    assert table.locator("thead th").count() == 7  # phase, five kinds, one total
    first = table.locator("tbody tr").nth(0)
    assert first.locator("td").nth(0).inner_text() == "Unassigned"
    assert first.locator(".matrix-total").inner_text() == "2"
    assert table.locator(".matrix-totals-row .matrix-total").last.inner_text() == "2"
    _shot(page, "matrix")

    for view in ("board", "graph", "timeline"):
        page.locator(f'#plan-view-switcher [data-view="{view}"]').click()
        page.wait_for_selector(f'[data-action="select-item"][data-id="{app["typed"]}"]')
        text = page.locator("#canvas-content").inner_text()
        assert "P0" not in text and "Phase 0" not in text, view
    _shot(page, "timeline")
