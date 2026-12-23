"""What an embryo is read for, on every surface that shows it.

A run answers each embryo's standing questions on every volume. The Sessions
page draws each question's answers as a strip on the embryo's card, marked at
the moment the page's scrubber is on; the live tile says the current answers;
Operate lists what an embryo is read for and changes it through the one route;
a rule that only watches says what it would have done. Launched as the other
browser tests are: the real app, offline, on a storage root of its own, with
the session `just seed` writes.
"""

from __future__ import annotations

import dataclasses
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from gently.core.file_store import FileStore
from gently.harness import questions
from gently.settings import settings

sync_api = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import seed_demo_session  # noqa: E402

WATCHED = seed_demo_session.ASKED
DRIFT = "Where is the embryo in the field?"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _seed(root: Path) -> str:
    """The demo session, and on top of it the two shapes it has no embryo for:
    a question in free words that is no longer asked, and an embryo given
    no role."""
    store = FileStore(root)
    # The seed stages its volumes under the settings' root.
    original = settings.storage
    object.__setattr__(settings, "storage", dataclasses.replace(original, base_path=root))
    try:
        sid = seed_demo_session.seed(store, n_embryos=4, n_timepoints=12, seed_val=7)
    finally:
        object.__setattr__(settings, "storage", original)
    for t, where in enumerate(
        ["centre", "centre", "left of centre", "left", "far left", "at the edge", "half out", "out"]
    ):
        store.append_investigation(
            sid,
            "e03",
            questions.reading(
                questions.slug(DRIFT), asked=DRIFT, answer=where, timepoint=t, by="run"
            ),
        )
    store.register_embryo(sid, "e05", role="unassigned")
    _a_run_with_rules(store, sid)
    return sid


def _a_run_with_rules(store: FileStore, sid: str) -> None:
    """A finished run's checkpoint and timeline, as the orchestrator leaves
    them: one rule that acted, and one that only watched."""
    folder = store._require_session_dir(sid)
    started = datetime.now() - timedelta(hours=1)
    rules = [
        {"name": "comma_speedup", "trigger_stage": "comma", "new_interval_seconds": 60},
        {
            "name": "test_onset_speedup",
            "trigger_stage": "lit_up",
            "trigger_question": "reporter_signal",
            "trigger_answer": "lit_up",
            "new_interval_seconds": 60,
            "watch_only": True,
        },
    ]
    (folder / "timelapse.yaml").write_text(
        yaml.safe_dump(
            {
                "status": "stopped",
                "started_at": started.isoformat(),
                "base_interval_seconds": 120,
                "interval_rules": rules,
                "question_budget": {"spent": True},
                "embryos": {e: {"interval_seconds": 120} for e in ("e01", "e02")},
            }
        ),
        encoding="utf-8",
    )
    fired = [
        ("e01", 600, {"rule_name": "comma_speedup", "watch_only": False, "would_have": None}),
        (
            "e02",
            1200,
            {
                "rule_name": "test_onset_speedup",
                "trigger_question": "reporter_signal",
                "trigger_answer": "lit_up",
                "watch_only": True,
                "would_have": "changed the interval from 120 s to 60 s",
            },
        ),
    ]
    with (folder / "timeline.jsonl").open("a", encoding="utf-8") as f:
        for n, (embryo, after, data) in enumerate(fired):
            line = {
                "event_id": f"fired-{n}",
                "event_type": "timelapse",
                "event_subtype": "trigger_fired",
                "timestamp": (started + timedelta(seconds=after)).isoformat(),
                "session_id": sid,
                "embryo_id": embryo,
                "data": {"embryo_id": embryo, **data},
            }
            f.write(json.dumps(line) + "\n")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    root = tmp_path_factory.mktemp("gently-read-for")
    sid = _seed(root)
    port = _free_port()
    log = (root / "launch.log").open("w")
    proc = subprocess.Popen(
        [sys.executable, "launch_gently.py", "--offline", "--no-api", "--no-auth", "--no-browser"],
        cwd=REPO,
        env={
            **os.environ,
            "GENTLY_STORAGE_PATH": str(root),
            "GENTLY_VIZ_PORT": str(port),
            # A port nothing listens on: never a device layer that happens to be up.
            "GENTLY_DEVICE_PORT": str(_free_port()),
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
                # Past the launch gate by resuming the seeded session, never by
                # the gate's own button: that writes the repo's choices.
                urllib.request.urlopen(
                    urllib.request.Request(
                        f"{url}/api/sessions/{sid}/resume", data=b"", method="POST"
                    ),
                    timeout=30,
                ).read()
                break
            except Exception:
                if proc.poll() is not None or time.time() > deadline:
                    pytest.fail(f"no app on {url}:\n{(root / 'launch.log').read_text()[-3000:]}")
                time.sleep(0.5)
        yield {"url": url, "root": root, "sid": sid}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"no browser to drive here ({str(exc).splitlines()[0]})")
        yield b
        b.close()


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
    out = os.environ.get("READINGS_SHOTS")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(out) / f"{name}.png"))


def _call(app, method, path, body=None):
    req = urllib.request.Request(
        f"{app['url']}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def _cards(page, app):
    page.goto(f"{app['url']}/#sessions:{app['sid']}", wait_until="domcontentloaded")
    page.locator('.session-tabs .tab[data-tab="embryos"]').click(timeout=20_000)
    page.wait_for_selector(".embryo-card", timeout=20_000)
    return page.locator(".embryo-card")


def _strip(card, name):
    return card.locator(f'.q-strip[data-q="{name}"]')


# ---- the Sessions page: a strip per standing question -------------------------


def test_a_card_has_a_strip_for_each_question_the_embryo_is_read_for(page, app):
    cards = _cards(page, app)

    # The stage alone: its answer, how long it has held, its ramp and its term.
    stage = cards.nth(0).locator(".q-strip")
    assert stage.count() == 1
    assert stage.locator(".q-label").inner_text() == "Stage"
    assert stage.locator(".q-answer").inner_text() == "hatching"
    assert stage.locator(".q-stable").inner_text() == "×2"
    assert stage.locator(".stage-bar-key span").all_inner_texts() == ["t0 bean", "hatching t11"]
    assert stage.locator(".stage-bar span").count() == 6
    assert "t0–t1 · bean" in stage.locator(".stage-bar span").first.get_attribute("title")
    # No statement of confidence anywhere on the page.
    assert "%" not in cards.nth(0).locator(".q-strip, .asked").first.inner_text()
    assert page.locator(".embryo-conf").count() == 0

    # A reporter, and no stage: its answers were never stages and draw as none.
    reporter = cards.nth(1).locator(".q-strip")
    assert reporter.count() == 1
    assert reporter.locator(".q-label").inner_text() == "Reporter signal"
    assert reporter.locator(".q-answer").inner_text() == "lit up saturating"
    assert reporter.locator(".q-stable").inner_text() == "×2"
    fills = reporter.locator(".stage-bar span").evaluate_all(
        "els => els.map(e => e.style.background)"
    )
    # Coloured by the order of the question's own answers, from the one palette.
    assert fills == ["var(--q-1)", "var(--q-2)", "var(--q-3)", "var(--q-4)"]
    assert reporter.locator(".stage-ontology").count() == 0

    # The stage and two questions in words: one asked every other timepoint,
    # one no longer asked whose answers were free text.
    both = cards.nth(2)
    assert both.locator(".q-strip .q-label").all_inner_texts() == ["Stage", WATCHED, DRIFT]
    watched = _strip(both, questions.slug(WATCHED))
    assert watched.locator(".q-answer").inner_text() == "yes"
    assert watched.locator(".q-stable").inner_text() == "×2"
    # The run's budget for questions in words is spent: it says so.
    assert watched.locator(".q-note").all_inner_texts() == [
        "every 2 timepoints",
        "paused (budget)",
    ]
    drift = _strip(both, questions.slug(DRIFT))
    assert drift.locator(".q-note").all_inner_texts() == ["no longer asked"]
    # More answers than colours: where it changed, and the latest in words.
    assert drift.locator(".stage-bar.is-changes span").count() == 7
    assert drift.locator(".q-answer").inner_text() == "out"
    assert "6 changes" in drift.locator(".stage-bar-key").inner_text()

    # Marked and given no role: staged, and not read yet. No bar is drawn of nothing.
    unread = cards.nth(4).locator(".q-strip")
    assert unread.locator(".q-label").all_inner_texts() == ["Stage"]
    assert unread.locator(".q-answer.is-none").inner_text() == "no answer yet"
    assert unread.locator(".stage-bar, .q-stable").count() == 0
    _shot(page, "cards")


def test_the_scrubber_marks_each_strip_and_says_what_was_read_then(page, app):
    cards = _cards(page, app)
    stage = cards.nth(0).locator(".q-strip")
    watched = _strip(cards.nth(2), questions.slug(WATCHED))
    # At the newest moment the head already says it.
    assert not stage.locator(".q-at").is_visible()
    assert not stage.locator(".q-mark").is_visible()

    page.locator("#session-scrub-in").fill("5")
    assert stage.locator(".q-at").inner_text() == "t5: 1.5fold"
    assert cards.nth(1).locator(".q-at").inner_text() == "t5: weak signal"
    # Asked every other timepoint: the newest answer at or before the moment.
    assert watched.locator(".q-at").inner_text() == "t4: no"
    # The mark sits on the reading: the sixth of twelve.
    left = stage.locator(".q-mark").evaluate("el => parseFloat(el.style.left)")
    assert left == pytest.approx(100 * 5.5 / 12)
    assert stage.locator(".q-mark").is_visible()
    _shot(page, "scrubbed")

    # A one-off question's timepoint is a way to its moment.
    page.locator("#session-scrub-in").fill("2")
    cards.nth(0).locator("button.asked-t").click()
    assert page.locator("#session-scrub-at").inner_text() == "t 11 of 11"
    assert not cards.nth(0).locator(".asked-one").first.evaluate("el => el.open")


# ---- the live tiles: the current answers --------------------------------------


def _tiles(page, app):
    page.goto(app["url"], wait_until="domcontentloaded")
    page.locator('nav button[data-tab="embryos"]').click()
    # The answers come with the server's replay, the questions' names with the embryo list.
    page.locator('.embryo-tile[data-embryo-id="e02"] .tile-answer').filter(
        has_text="Reporter signal"
    ).wait_for(timeout=20_000)
    return lambda eid: page.locator(f'.embryo-tile[data-embryo-id="{eid}"]')


def _reading(embryo, question, answer, stable, **more):
    return {
        "embryo_id": embryo,
        "timepoint": 12,
        "question": question,
        "answer": answer,
        "by": "run",
        "stable_for": stable,
        **more,
    }


def test_a_tile_says_the_current_answers_and_a_page_opened_later_says_the_same(page, app, browser):
    tile = _tiles(page, app)
    watched = questions.slug(WATCHED)
    label = WATCHED[:57] + "..."

    def said(of):
        return {
            eid: of(eid).locator(".tile-answer").all_inner_texts() for eid in ("e01", "e02", "e03")
        }

    # What the session's files hold, replayed by the server to a page that
    # was not there when the readings were taken.
    opened = said(tile)
    assert opened == {
        "e01": [],
        "e02": ["Reporter signal: lit up saturating ×2"],
        "e03": [f"{label}: yes ×2"],
    }
    # A reporter embryo has no stage, and is not drawn one.
    assert tile("e02").locator(".tile-stage, .stage-bar").count() == 0
    assert tile("e01").locator(".tile-stage").inner_text() == "Hatching"
    assert tile("e01").locator(".stage-bar span").count() == 12
    # The stage bar is the stage's alone: the other question's readings are not cells of it.
    assert tile("e03").locator(".stage-bar span").count() == 12

    # A reporter reading and a custom one arrive, as the run emits them.
    lit = {"stage": "lit_up", "detector_name": "dopaminergic_signal", "custom": False}
    page.evaluate(
        "evs => evs.forEach(e => ClientEventBus.emit('DETECTOR_EVALUATED', e))",
        [
            _reading("e02", "reporter_signal", "lit_up", 3, **lit),
            _reading("e03", watched, "no", 1, custom=True, detector_name="ask_perception"),
            # A question put once is not the embryo's current answer.
            {**_reading("e01", "ask", "It is fine.", None), "by": "agent"},
        ],
    )
    assert said(tile) == {
        "e01": [],
        "e02": ["Reporter signal: lit up ×3"],
        "e03": [f"{label}: no ×1"],
    }
    assert tile("e02").locator(".tile-stage, .stage-bar").count() == 0
    assert tile("e03").locator(".stage-bar span").count() == 12
    _shot(page, "tiles")

    # Another page, opened now with nothing of its own kept: the server's replay.
    ctx = browser.new_context(viewport={"width": 1500, "height": 950})
    try:
        assert said(_tiles(ctx.new_page(), app)) == opened
    finally:
        ctx.close()


# ---- Operate: what an embryo is read for, and changing it ---------------------


def _read_for(page, app, embryo="e01"):
    page.goto(app["url"], wait_until="domcontentloaded")
    page.locator('nav button[data-tab="devices"]').click()
    page.locator('button.view-btn[data-view="acquire"]').click()
    panel = page.locator("#op-readfor")
    panel.locator("#rf-embryo").select_option(embryo)
    return panel


def test_a_question_is_added_refused_and_dropped_through_the_one_door(page, app):
    panel = _read_for(page, app)
    asked = panel.locator(".rf-q .rf-what")
    assert asked.all_inner_texts() == ["Stage"]
    # The embryo with a question of its own lists it by its words.
    panel.locator("#rf-embryo").select_option("e03")
    assert asked.all_inner_texts() == ["Stage", WATCHED]
    assert "every 2 timepoints" in panel.locator(".rf-q .rf-meta").inner_text()
    panel.locator("#rf-embryo").select_option("e01")

    panel.locator(".rf-add > summary").click()
    assert "one model call for every volume" in panel.locator(".rf-note").inner_text()
    # The door refuses a single fixed answer, and its own words are shown.
    panel.get_by_label("The question, in words").fill("Is it twitching?")
    panel.get_by_label("Answers it must choose from").fill("yes")
    panel.get_by_role("button", name="Ask", exact=True).click()
    error = panel.locator("#rf-error")
    error.wait_for(state="visible")
    assert error.inner_text() == "answers must be two or more different words, or left out"
    assert asked.all_inner_texts() == ["Stage"]
    _shot(page, "read-for-refused")

    panel.get_by_label("Answers it must choose from").fill("yes, no")
    panel.get_by_label("Every Nth timepoint").fill("2")
    panel.get_by_role("button", name="Ask", exact=True).click()
    # It comes back as the embryo list, not from the form.
    page.wait_for_function("document.querySelectorAll('#rf-list .rf-q').length === 2")
    assert asked.all_inner_texts() == ["Stage", "Is it twitching?"]
    assert not error.is_visible()
    assert panel.get_by_label("The question, in words").input_value() == ""
    kept = FileStore(app["root"]).get_embryo(app["sid"], "e01")["profile"]["questions"]
    assert kept == [
        {
            "name": "is_it_twitching",
            "every": 2,
            "asked": "Is it twitching?",
            "choices": ["yes", "no"],
        }
    ]
    _shot(page, "read-for")

    # Another client of the same door (the agent's watch_for goes through the
    # same function): the list follows without a reload.
    status, _ = _call(app, "PUT", "/api/embryos/e01/questions", {"watch": "Is it cut off in z?"})
    assert status == 200
    page.wait_for_function("document.querySelectorAll('#rf-list .rf-q').length === 3")
    # And the tile is told what the embryo is now read for.
    page.locator('nav button[data-tab="embryos"]').click()
    tile = page.locator('.embryo-tile[data-embryo-id="e01"] .tile-answer')
    assert tile.all_inner_texts() == [
        "Is it twitching? no answer yet",
        "Is it cut off in z? no answer yet",
    ]

    page.locator('nav button[data-tab="devices"]').click()
    for words in ("Is it cut off in z?", "Is it twitching?"):
        panel.get_by_role("button", name=f"Stop asking: {words}").click()
        panel.locator(".rf-what", has_text=words).wait_for(state="detached")
    assert asked.all_inner_texts() == ["Stage"]
    assert "questions" not in FileStore(app["root"]).get_embryo(app["sid"], "e01").get(
        "profile", {}
    )


# ---- a question put once, and a rule that only watches ------------------------


def test_a_one_off_answer_shows_on_the_open_session_without_reopening_it(page, app):
    cards = _cards(page, app)
    assert cards.nth(1).locator(".asked-one").count() == 0
    # The agent asks once: the record lands, and its event arrives.
    FileStore(app["root"]).append_investigation(
        app["sid"],
        "e02",
        questions.reading("ask", asked="Is it in focus?", answer="Yes.", timepoint=11, by="agent"),
    )
    event = {"embryo_id": "e02", "by": "agent", "detector_name": "ask_perception"}
    # Another session's answer is not this page's.
    page.evaluate("e => ClientEventBus.emit('DETECTOR_EVALUATED', e)", {**event, "session_id": "x"})
    page.evaluate(
        "e => ClientEventBus.emit('DETECTOR_EVALUATED', e)", {**event, "session_id": app["sid"]}
    )
    answer = page.locator(".embryo-card").nth(1).locator(".asked-one .asked-answer")
    answer.wait_for(timeout=10_000)
    assert answer.all_inner_texts() == ["Yes."]


def test_a_rule_that_only_watches_says_what_it_would_have_done(page, app):
    page.goto(app["url"], wait_until="domcontentloaded")
    page.locator('nav button[data-tab="experiment"]').click()
    rules = page.locator("#run-root .run-rule")
    rules.first.wait_for(timeout=20_000)
    # The rule is listed with the question and the answer it triggers on, and as watching.
    watching = page.locator("#run-root .run-rule.is-watch")
    assert watching.count() == 1 and rules.count() == 2
    assert watching.locator(".run-watch").inner_text() == "watch only"
    assert "when reporter_signal = lit_up" in watching.inner_text()
    # What it would have done, where the rule that acted says it fired.
    would = page.locator("#run-root .run-fired.is-watch")
    assert would.all_inner_texts() == [
        "would have changed the interval from 120 s to 60 s on e02 at 20:00: nothing changed"
    ]
    acted = page.locator("#run-root .run-fired:not(.is-watch)")
    assert acted.all_inner_texts() == ["fired on e01 at 10:00"]
    assert "fired" not in would.inner_text()
    _shot(page, "watch-only")

    # The event log: the same firing, as it arrives.
    page.evaluate(
        "d => addEventToTable({event_type: 'TRIGGER_FIRED', source: 'timelapse_orchestrator',"
        " timestamp: new Date().toISOString(), data: d})",
        {
            "embryo_id": "e02",
            "rule_name": "test_onset_speedup",
            "watch_only": True,
            "would_have": "changed the interval from 120 s to 60 s",
        },
    )
    row = page.locator("#events-tbody tr").first
    assert row.locator(".event-type-badge.is-watch").inner_text() == "WOULD_HAVE_FIRED"
    assert row.locator(".event-would-have").inner_text() == (
        "would have changed the interval from 120 s to 60 s · watch only, nothing changed"
    )
