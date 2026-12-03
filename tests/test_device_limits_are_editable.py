"""The bounds the devices hold themselves to can be set for the rig.

Each was a constant in the device layer — the SPIM head's 30 µm floor, the
focus range, 488's 2–6 % — changed only in source. They are now read through
`gently/core/device_limits.py`: the constant, unless the rig has set its own
in `<storage root>/config/device_limits.yaml`.

What is pinned: a device with nothing set behaves exactly as before; a bound
set binds the device's very next move, in both directions; what it replaced
is kept; and the route that sets one refuses the two things that make a bound
dangerous to change — a run going, and a device left outside its own bound.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_dispim_device_safety import make_core, make_fdrive  # tests/ is on the path, not a package

import gently.ui.web.auth as auth
from gently.core import device_limits
from gently.ui.web.routes.data import create_router

# ── the store ────────────────────────────────────────────────────────────


def test_with_nothing_set_a_bound_is_the_one_asked_with():
    assert device_limits.get("spim_head", (30.0, 25000.0)) == (30.0, 25000.0)
    assert device_limits.entry("spim_head") is None and device_limits.history() == []


def test_a_bound_set_is_the_bound_and_what_it_replaced_is_kept():
    device_limits.apply("spim_head", 45, 25000, was=(30.0, 25000.0), by="ryan")
    device_limits.apply("spim_head", 20, 25000, was=(45.0, 25000.0), by="ryan")
    assert device_limits.get("spim_head", (30.0, 25000.0)) == (20.0, 25000.0)
    assert device_limits.entry("spim_head")["by"] == "ryan"
    hist = device_limits.history()
    assert [(h["was_lo"], h["lo"]) for h in hist] == [(30.0, 45.0), (45.0, 20.0)]
    # One bound set leaves the others the code's.
    assert device_limits.get("focus", (-50.0, 250.0)) == (-50.0, 250.0)


@pytest.mark.parametrize("lo,hi", [(5, 5), (10, 2), (float("nan"), 3), (0, float("inf"))])
def test_a_bound_that_is_not_low_then_high_is_refused(lo, hi):
    with pytest.raises(ValueError):
        device_limits.apply("focus", lo, hi, was=(-50.0, 250.0))
    assert device_limits.get("focus", (-50.0, 250.0)) == (-50.0, 250.0)


def test_a_file_that_cannot_be_read_leaves_the_devices_their_own_bounds():
    path = device_limits.limits_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("current: [not, a, mapping\n", encoding="utf-8")
    assert device_limits.get("spim_head", (30.0, 25000.0)) == (30.0, 25000.0)
    path.write_text("current:\n  spim_head: {lo: 90, hi: 10}\n", encoding="utf-8")
    assert device_limits.get("spim_head", (30.0, 25000.0)) == (30.0, 25000.0)


# ── the devices ──────────────────────────────────────────────────────────


def test_the_head_is_held_to_a_floor_the_rig_has_lowered_and_one_it_has_raised():
    fdrive = make_fdrive()
    with pytest.raises(ValueError, match="outside hardware limits"):
        fdrive.set(20.0)
    device_limits.apply("spim_head", 10, 25000, was=fdrive.limits)
    fdrive.set(20.0).wait(timeout=2)
    assert fdrive.core._positions["FDrive"] == 20.0 and fdrive.limits == (10.0, 25000.0)
    device_limits.apply("spim_head", 100, 25000, was=fdrive.limits)
    with pytest.raises(ValueError, match="outside hardware limits"):
        fdrive.set(30.0)


def test_a_laser_line_is_held_to_the_power_the_rig_allows_it():
    from gently.hardware.dispim.devices.optical import DiSPIMLightSource

    assert DiSPIMLightSource.power_limits()[488] == (2.0, 6.0)
    laser = DiSPIMLightSource.__new__(DiSPIMLightSource)
    laser.core = make_core()
    laser.core.setProperty = MagicMock()
    with pytest.raises(ValueError, match="outside hard safety limit"):
        laser.set_power_pct(488, 8.0)
    device_limits.apply("laser_488", 2, 10, was=(2.0, 6.0))
    laser.set_power_pct(488, 8.0)
    assert DiSPIMLightSource.power_limits()[488] == (2.0, 10.0)
    # The other lines are untouched.
    assert DiSPIMLightSource.power_limits()[561] == (0.0, 100.0)


def test_the_focus_piezo_galvo_and_led_ask_for_their_bound_too():
    from gently.hardware.dispim.devices.optical import DiSPIMLED
    from gently.hardware.dispim.devices.piezo import DiSPIMPiezo
    from gently.hardware.dispim.devices.scanner import DiSPIMScanner
    from gently.hardware.dispim.devices.stage import DiSPIMZstage

    core = make_core()
    device_limits.apply("focus", -80, 250, was=(-50.0, 250.0))
    device_limits.apply("piezo", -50, 50, was=(-200.0, 200.0))
    device_limits.apply("galvo", -1, 1, was=(-5.0, 5.0))
    device_limits.apply("led", 1, 20, was=(1.0, 100.0))
    assert DiSPIMZstage("ZStage", core).limits == (-80.0, 250.0)
    assert DiSPIMPiezo("Piezo", core).limits == (-50.0, 50.0)
    assert DiSPIMScanner("Scanner", core).limits == (-1.0, 1.0)
    assert DiSPIMLED.intensity_limits() == (1.0, 20.0)


# ── the route ────────────────────────────────────────────────────────────


def _app(client=None, running=False):
    server = MagicMock()
    server.agent_bridge.agent.client = client
    server.agent_bridge.agent.lightsheet_monitor = None
    server.agent_bridge.agent.timelapse_orchestrator._status.value = (
        "running" if running else "idle"
    )
    app = FastAPI()
    app.include_router(create_router(server))
    app.dependency_overrides[auth.require_control] = lambda: True
    return TestClient(app)


def _rig(head=114.6, p488=3.1):
    client = MagicMock()
    client.is_connected = True
    client.get_fdrive = AsyncMock(return_value={"success": True, "position": head})
    client.get_bottom_z = AsyncMock(return_value={"success": True, "position": 32.0})
    client.get_led_status = AsyncMock(return_value={"success": True, "intensity_pct": 5})
    client.get_laser_power = AsyncMock(return_value={"success": True, "pct": p488})
    return client


def test_the_page_is_told_every_bound_what_it_shipped_as_and_where_the_device_is():
    body = _app(_rig()).get("/api/devices/limits").json()
    rows = {r["key"]: r for r in body["limits"]}
    assert {"spim_head", "spim_head_typed", "focus", "piezo", "galvo", "led"} <= set(rows)
    assert {"laser_405", "laser_488", "laser_561", "laser_637"} <= set(rows)
    head = rows["spim_head"]
    assert (head["lo"], head["hi"], head["shipped_lo"], head["now"]) == (30.0, 25000.0, 30.0, 114.6)
    assert (rows["laser_488"]["lo"], rows["laser_488"]["hi"]) == (2.0, 6.0)
    assert body["running"] is False and body["last"] is None


def test_it_answers_with_the_microscope_not_connected():
    body = _app(None).get("/api/devices/limits").json()
    assert body["success"] and all(r["now"] is None for r in body["limits"])


def test_a_bound_set_from_the_page_binds_the_device_and_says_who():
    app = _app(_rig())
    r = app.post("/api/devices/limits", json={"key": "spim_head", "lo": 45, "hi": 25000})
    assert r.status_code == 200, r.text
    assert make_fdrive().limits == (45.0, 25000.0)
    body = app.get("/api/devices/limits").json()
    assert body["last"]["key"] == "spim_head" and body["last"]["was_lo"] == 30.0
    # The typed-height floor is a bound like the others, and the head's read carries it.
    assert (
        app.post(
            "/api/devices/limits", json={"key": "spim_head_typed", "lo": 500, "hi": 25000}
        ).status_code
        == 200
    )
    assert app.get("/api/devices/spim/fdrive").json()["goto_min"] == 500.0


def test_no_bound_is_changed_while_a_run_is_going():
    r = _app(_rig(), running=True).post(
        "/api/devices/limits", json={"key": "spim_head", "lo": 45, "hi": 25000}
    )
    assert r.status_code == 409 and "run is going" in r.json()["detail"]
    assert make_fdrive().limits == (30.0, 25000.0)


def test_a_bound_that_would_leave_the_device_outside_it_is_refused():
    app = _app(_rig(head=114.6, p488=5.0))
    r = app.post("/api/devices/limits", json={"key": "spim_head", "lo": 200, "hi": 25000})
    assert r.status_code == 409 and "114.6" in r.json()["detail"]
    r = app.post("/api/devices/limits", json={"key": "laser_488", "lo": 2, "hi": 4})
    assert r.status_code == 409 and "bring it inside" in r.json()["detail"]
    assert device_limits.history() == []


@pytest.mark.parametrize(
    "payload",
    [
        {"key": "no_such", "lo": 1, "hi": 2},
        {"key": "focus", "lo": "low", "hi": 2},
        {"key": "focus", "lo": 5, "hi": 5},
    ],
)
def test_what_is_not_a_bound_is_400(payload):
    assert _app(None).post("/api/devices/limits", json=payload).status_code == 400


def test_the_list_is_in_settings_and_each_panel_opens_its_own_bounds():
    """Every bound is listed in Settings. On Scope the bounds are edited from
    the panel they belong to, not from a card of their own in the rail."""
    from pathlib import Path

    from gently.ui.web.settings_registry import SETTINGS

    web = Path(__file__).resolve().parents[1] / "gently" / "ui" / "web"
    html = (web / "templates" / "index.html").read_text(encoding="utf-8")
    js = web / "static" / "js"
    panel = (js / "panels" / "limits.js").read_text(encoding="utf-8")
    light = (js / "panels" / "light.js").read_text(encoding="utf-8")

    block = html[html.index('id="settings-block-limits"') :][:600]
    assert 'id="op-limits-host"' in block
    assert any(s.block == "settings-block-limits" for s in SETTINGS)
    scope = html[html.index('id="op-erail"') : html.index('id="op-pane-acquire"')]
    assert "op-limits-card" not in html
    # Focus is a panel of its own, with its own button; Stage opens the XY region only.
    for keys in ("spim_head,spim_head_typed", "xy_x,xy_y", "focus", "galvo,piezo"):
        assert f'data-limits-open="{keys}"' in scope
    assert 'data-limits-open="led,laser_405,laser_488,laser_561,laser_637"' in light
    # Every key a panel opens is a bound the server lists.
    client = _xy_rig()
    listed = {r["key"] for r in _app(client).get("/api/devices/limits").json()["limits"]}
    import re

    for keys in re.findall(r'data-limits-open="([^"]+)"', html + light):
        assert set(keys.split(",")) <= listed, keys

    assert "panels/limits.js" in html and "/api/devices/limits" in panel
    assert "showModal()" in panel
    assert "is not read: the microscope is not connected" in panel
    focus = scope[scope.index('id="op-focus-panel"') :]
    assert 'id="op-gauge-bz"' in focus and scope.index('id="op-stage-panel"') < scope.index(
        'id="op-focus-panel"'
    )
    for shipped in ("25000", "2.0", "250"):
        assert shipped not in panel


# ── the XY region, among the bounds ──────────────────────────────────────


def _xy_rig():
    client = _rig()
    box = {"x_min": -2252.1, "x_max": 983.0, "y_min": -1677.0, "y_max": 586.6}
    client.get_stage_envelope = AsyncMock(
        return_value={
            "success": True,
            "software": box,
            "position": {"x": -124.0, "y": -355.0},
            "applied_at": "2026-12-03T15:42:10",
        }
    )
    client.set_stage_envelope = AsyncMock(return_value={"success": True})
    return client


def test_the_xy_region_is_two_more_bounds_with_where_the_stage_is():
    rows = {r["key"]: r for r in _app(_xy_rig()).get("/api/devices/limits").json()["limits"]}
    assert (rows["xy_x"]["lo"], rows["xy_x"]["hi"], rows["xy_x"]["now"]) == (-2252.1, 983.0, -124.0)
    assert rows["xy_x"]["set_at"] == "2026-12-03T15:42:10"
    assert (rows["xy_y"]["lo"], rows["xy_y"]["hi"], rows["xy_y"]["now"]) == (-1677.0, 586.6, -355.0)
    # With the stage not read there is no region to show, and the rest still answers.
    assert "xy_x" not in {
        r["key"] for r in _app(_rig()).get("/api/devices/limits").json()["limits"]
    }


def test_one_axis_set_from_the_card_goes_through_the_regions_own_door(monkeypatch):
    from gently.core import settings_history

    monkeypatch.setattr(settings_history, "record_diff", MagicMock())
    client = _xy_rig()
    r = _app(client).post("/api/devices/limits", json={"key": "xy_y", "lo": -1500, "hi": 500})
    assert r.status_code == 200, r.text
    # The other axis is sent as it was: one region, set whole.
    client.set_stage_envelope.assert_awaited_once_with(
        x_min=-2252.1, x_max=983.0, y_min=-1500.0, y_max=500.0
    )
    assert settings_history.record_diff.call_args.kwargs["via"] == "Scope: Limits"
    assert device_limits.history() == []  # the region keeps its own history


def test_the_stages_refusal_is_the_cards_and_a_run_still_holds_the_region():
    client = _xy_rig()
    client.set_stage_envelope = AsyncMock(
        return_value={"success": False, "error": "the stage is outside that region"}
    )
    r = _app(client).post("/api/devices/limits", json={"key": "xy_x", "lo": 0, "hi": 900})
    assert r.status_code == 409 and "outside that region" in r.json()["detail"]
    r = _app(_xy_rig(), running=True).post(
        "/api/devices/limits", json={"key": "xy_x", "lo": -2000, "hi": 900}
    )
    assert r.status_code == 409 and "run is going" in r.json()["detail"]
    assert (
        _app(_xy_rig())
        .post("/api/devices/limits", json={"key": "xy_x", "lo": 5, "hi": 5})
        .status_code
        == 400
    )


def test_acquisition_says_what_a_blank_laser_power_is_and_never_fills_it_in():
    """A power left blank is the line as it is, and the field says what that
    is. As a placeholder: a value would be sent with the plan, and the run
    would put the line back to it after the Light panel had moved it."""
    from pathlib import Path

    js = Path(__file__).resolve().parents[1] / "gently" / "ui" / "web" / "static" / "js"
    operate = (js / "operate.js").read_text(encoding="utf-8")
    fn = operate[operate.index("    function followLasers() {") :][:500]
    assert "inp.placeholder =" in fn and "inp.value" not in fn
    assert "SharedState.on('light', () => followLasers());" in operate
    # The preset in force is read again each time Acquisition opens, by name.
    assert "LightPanel.refresh().catch(() => {}); loadLaserPresets(); }," in operate
    assert "if (_laserPresetsLoaded) { if (sel.options[0])" in operate
