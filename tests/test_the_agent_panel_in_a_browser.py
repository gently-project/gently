"""The agent panel with no agent behind it, driven in a real browser.

Three things an operator could not see. Started with `--no-api` the panel
said "Connected". A slash command answered with a tick and nothing else. And
`/reset-context` deleted every project, plan and learning the moment it was
sent.

Skips where there is no Chromium (`playwright install chromium`), as the
hardware timeline's browser test beside it does. The socket's own protocol is
in test_the_agent_socket.py.
"""

from __future__ import annotations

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
# The suite runs on every core, and the app under test is one process among them.
sync_api.expect.set_options(timeout=20_000)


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
    root = tmp_path_factory.mktemp("gently-agent-panel")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = (root / "launch.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "launch_gently.py", "--offline", "--no-api", "--no-auth", "--no-browser"],
        cwd=REPO,
        env={
            **os.environ,
            "GENTLY_STORAGE_PATH": str(root),
            "GENTLY_VIZ_PORT": str(port),
            "ANTHROPIC_API_KEY": "",
            "GENTLY_NO_AUTH": "1",
        },
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    url = f"http://localhost:{port}"
    try:
        # A new session is the way past the launch gate that writes nothing to
        # the repo's own config/launch.local.json. Until the agent is up: 503.
        deadline = time.time() + 90
        while True:
            try:
                req = urllib.request.Request(f"{url}/api/sessions/new", data=b"", method="POST")
                urllib.request.urlopen(req, timeout=30).read()
                break
            except Exception:
                if proc.poll() is not None or time.time() > deadline:
                    tail = (root / "launch.log").read_text()[-3000:]
                    pytest.fail(f"the app on {url} never opened a session:\n{tail}")
                time.sleep(0.5)
        yield {"url": url, "root": root}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


@pytest.fixture
def panel(browser, app):
    ctx = browser.new_context(viewport={"width": 1500, "height": 950})
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.goto(app["url"], wait_until="domcontentloaded")
    pg.wait_for_function("typeof AgentChat !== 'undefined'")
    pg.evaluate("AgentChat.togglePanel(true)")
    # Connected: a message sent before the socket opens is dropped.
    sync_api.expect(pg.locator("#agent-chat-conn")).to_have_text("Agent off")
    yield pg
    assert errors == []
    ctx.close()


def _say(page, text):
    page.fill("#agent-chat-text", text)
    page.click("#agent-chat-send")


def _shot(page, name):
    out = os.environ.get("AGENT_PANEL_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.locator("#agent-chat").screenshot(path=str(Path(out) / f"{name}.png"))


def test_with_no_api_the_panel_says_the_agent_is_off_and_why(panel):
    sync_api.expect(panel.locator("#agent-chat-conn")).to_have_text("Agent off")
    banner = panel.locator("#agent-off-banner")
    sync_api.expect(banner).to_be_visible()
    sync_api.expect(banner).to_contain_text("--no-api")
    assert "slash commands" in (panel.get_attribute("#agent-chat-text", "placeholder") or "")
    _shot(panel, "agent-off")


def test_a_slash_command_shows_what_it_answered(panel):
    _say(panel, "/help")
    sync_api.expect(panel.locator(".ac-turn-command").last).to_contain_text("/reset-context")
    # A command that answers with fields rather than text: a table of them.
    _say(panel, "/status")
    result = panel.locator(".ac-command-result").last
    sync_api.expect(result).to_contain_text("embryo count")
    _say(panel, "/nonsense")
    sync_api.expect(panel.locator(".ac-system.ac-level-error").last).to_contain_text(
        "Unknown command"
    )
    _shot(panel, "command-output")


def test_reset_context_asks_first(panel, app):
    learning = app["root"] / "agent" / "learnings" / "one.yaml"
    learning.parent.mkdir(parents=True, exist_ok=True)
    learning.write_text("id: one\ncontent: embryos hatch at 800 min\n")

    _say(panel, "/reset-context")
    card = panel.locator(".ac-pending .ac-choice")
    sync_api.expect(card).to_contain_text("cannot be undone")
    _shot(panel, "reset-asks")
    assert learning.exists()
    card.locator(".ac-choice-opt", has_text="Cancel").click()
    sync_api.expect(panel.locator(".ac-turn-command").last).to_have_text("Nothing was cleared.")
    assert learning.exists()

    _say(panel, "/reset-context")
    panel.locator(".ac-pending .ac-choice-opt", has_text="Clear everything").click()
    sync_api.expect(panel.locator(".ac-turn-command").last).to_contain_text("Context cleared")
    assert not learning.exists()
