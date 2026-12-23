"""The rig checks on the Settings page, driven in a real browser.

Launched as the Projects page's browser test is: the real app, offline, no
model key, on a storage root of its own. A person opens Settings > Microscope,
reads a check, records what it showed, and finds it there after a reload.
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

sync_api = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[1]
CHECK = "agent-told-the-truth-about-the-rig/move-stopped-short"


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
    root = tmp_path_factory.mktemp("gently-rig-checks")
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
        yield {"url": url, "root": root}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


def _open(page, app):
    page.goto(f"{app['url']}/#settings:microscope", wait_until="domcontentloaded")
    page.evaluate("switchTab('settings')")
    page.locator('.settings-nav-item[data-category="microscope"]').click(timeout=20_000)
    row = page.locator(f'.rigcheck[data-check="{CHECK}"]')
    row.wait_for(timeout=20_000)
    return row


def test_a_check_is_read_recorded_and_still_there_after_a_reload(browser, app):
    ctx = browser.new_context(viewport={"width": 1500, "height": 950})
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    row = _open(page, app)
    assert row.get_attribute("data-state") == "pending"
    text = row.inner_text().lower()  # the labels are small capitals in CSS
    assert "expect" in text and "does not say" in text and "or ask gently" in text
    assert "not yet passed on this rig" in page.locator("#rig-checks-head").inner_text()

    # a failure with nothing said about it is not a result
    row.locator('button[data-outcome="failed"]').click()
    page.wait_for_selector(f'.rigcheck[data-check="{CHECK}"] .settings-result.is-err')
    assert "needs a note" in row.locator(".settings-result").inner_text()

    row.locator(".rigcheck-note").fill("it said Moved to at the limit")
    row.locator('button[data-outcome="failed"]').click()
    page.wait_for_selector(f'.rigcheck[data-check="{CHECK}"][data-state="failed"]')

    kept = (app["root"] / "config" / "rig_checks.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(kept) == 1
    line = json.loads(kept[0])
    assert line["check"] == CHECK and line["outcome"] == "failed" and line["by"] and line["build"]

    row = _open(page, app)
    assert row.get_attribute("data-state") == "failed"
    assert "it said Moved to at the limit" in row.locator(".rigcheck-last").inner_text()

    row.locator('button[data-outcome="passed"]').click()
    page.wait_for_selector(f'.rigcheck[data-check="{CHECK}"][data-state="passed"]')
    out = os.environ.get("RIG_CHECK_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / "rig-checks.png"))
    ctx.close()
    assert not errors, errors
