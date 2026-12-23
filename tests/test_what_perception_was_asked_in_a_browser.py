"""What perception was asked about an embryo, read on the session's page.

The agent's questions to perception land in the embryo's investigations.jsonl.
The page draws each record at three depths, knowing nothing of the question:
the answer on the embryo's card, what it rests on behind one click, and what
was looked at behind a second. Launched as the other browser tests are: the
real app, offline, on a storage root of its own.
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

from gently.core.file_store import FileStore

sync_api = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[1]
SID = "asked"

BLANK = {
    "asked_at": "2026-12-23T10:14:05",
    "timepoint": 7,
    "asked": "why is this frame blank?",
    "answer": "drifted_out",
    "confidence": 0.9,
    "reasoning": "The embryo moves steadily toward +x and has left the field by t7.",
    "evidence": ["t4 centroid x=31 um", "t6 centroid x=74 um, touching the edge", "t7: no object"],
    "details": {"action": "re-centre on the embryo before the next timepoint"},
    "looks": [
        {
            "tool": "find_objects",
            "input": {"timepoint": 7},
            "why": "is anything of embryo size here?",
            "saw": "0 objects above background",
        },
        {"tool": "track", "input": {}, "why": "where did it go?", "error": "ValueError: no frames"},
    ],
    "trace": {"model": "claude-opus-5-6", "cost_usd": 0.0503, "latency_s": 7.2, "looks": 2},
}
FREE = {
    "asked_at": "2026-12-23T10:20:41",
    "timepoint": 9,
    "asked": "is the embryo cut off in z? <b>",
    "answer": "No: the signal falls to background four slices before either end of the stack.",
    "confidence": 0.8,
    "evidence": ["z-profile peaks at slice 22 of 50"],
    "looks": [{"tool": "z_profile", "input": {"timepoint": 9}, "saw": "peak 22, fwhm 14"}],
    "trace": {"model": "claude-opus-5-6", "cost_usd": 0.021, "latency_s": 4.0},
}


def test_a_line_cut_short_is_passed_over(tmp_path):
    store = FileStore(tmp_path)
    store.create_session(SID, name="Asked")
    store.register_embryo(SID, "embryo_1")
    assert store.get_investigations(SID, "embryo_1") == []
    store.append_investigation(SID, "embryo_1", BLANK)
    path = store._embryo_dir(SID, "embryo_1") / "investigations.jsonl"
    with path.open("a") as f:
        f.write('{"asked": "cut sh')
    # A record from before readings had a name reads as the agent's, asked once.
    assert store.get_investigations(SID, "embryo_1") == [
        {**BLANK, "by": "agent", "question": "ask"}
    ]


@pytest.fixture(scope="module")
def page(tmp_path_factory):
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"no browser to drive here ({str(exc).splitlines()[0]})")
        root = tmp_path_factory.mktemp("gently-asked")
        store = FileStore(root)
        store.create_session(SID, name="Asked")
        store.register_embryo(SID, "embryo_1", nickname="A")
        store.register_embryo(SID, "embryo_2", nickname="B")
        store.append_investigation(SID, "embryo_1", BLANK)
        store.append_investigation(SID, "embryo_1", FREE)

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        log = (root / "launch.log").open("w")
        proc = subprocess.Popen(
            [
                sys.executable,
                "launch_gently.py",
                "--offline",
                "--no-api",
                "--no-auth",
                "--no-browser",
            ],
            cwd=REPO,
            env={
                **os.environ,
                "GENTLY_STORAGE_PATH": str(root),
                "GENTLY_VIZ_PORT": str(port),
                # Never a device layer that happens to be up on the default port.
                "GENTLY_DEVICE_PORT": str(port + 1 if port < 65535 else port - 1),
                "ANTHROPIC_API_KEY": "",
                "GENTLY_NO_AUTH": "1",
            },
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        url = f"http://localhost:{port}"
        try:
            deadline = time.time() + 90
            while True:
                try:
                    # Past the launch gate by resuming the seeded session, never
                    # by the gate's own button: that writes the repo's choices.
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{url}/api/sessions/{SID}/resume", data=b"", method="POST"
                        ),
                        timeout=30,
                    ).read()
                    break
                except Exception:
                    if proc.poll() is not None or time.time() > deadline:
                        pytest.fail(
                            f"no app on {url}:\n{(root / 'launch.log').read_text()[-3000:]}"
                        )
                    time.sleep(0.5)
            pg = browser.new_page(viewport={"width": 1500, "height": 950})
            errors: list[str] = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.goto(f"{url}/#sessions:{SID}", wait_until="domcontentloaded")
            pg.locator('.session-tabs .tab[data-tab="embryos"]').click(timeout=20_000)
            pg.wait_for_selector(".embryo-card", timeout=20_000)
            yield pg
            assert not errors, errors
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.close()
            browser.close()


def test_the_card_shows_each_answer_and_opens_to_what_it_rests_on(page):
    cards = page.locator(".embryo-card")
    asked = cards.nth(0).locator(".asked-one")
    # The answers, newest first; the embryo nobody asked about shows nothing.
    assert asked.locator("> summary .asked-answer").all_inner_texts() == [
        FREE["answer"],
        "drifted out",
    ]
    assert cards.nth(1).locator(".asked").count() == 0
    # What the model said of its own confidence is on disk and not on the page.
    assert "%" not in asked.locator("> summary").nth(1).inner_text()
    assert "%" not in cards.nth(0).inner_text()

    blank = asked.nth(1)
    assert not blank.locator(".asked-body").is_visible()
    blank.locator("> summary").click()
    body = blank.locator(".asked-body")
    assert "why is this frame blank?" in body.inner_text()
    assert "What follows: re-centre on the embryo" in body.inner_text()
    assert body.locator("li").all_inner_texts() == BLANK["evidence"]

    # Behind the second click: each look, what it was for, what it saw or why it failed.
    looks = blank.locator(".asked-looks")
    assert looks.locator("> summary").inner_text() == "2 looks · $0.050 · 7 s · claude-opus-5-6"
    assert not looks.locator(".asked-look").first.is_visible()
    looks.locator("> summary").click()
    assert "find_objects(timepoint=7)" in looks.locator(".asked-look").nth(0).inner_text()
    assert "ValueError: no frames" in looks.locator(".asked-look.is-error").inner_text()

    # A question is words, never markup.
    asked.nth(0).locator("> summary").click()
    assert "cut off in z? <b>" in asked.nth(0).locator(".asked-q").inner_text()
    if os.environ.get("ASKED_SHOTS"):
        page.screenshot(path=str(Path(os.environ["ASKED_SHOTS"]) / "asked.png"))
