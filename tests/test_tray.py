"""The menu-bar app: a client of the dashboard, with the network and OS faked."""

import argparse
import builtins
import json

import httpx
import pytest

from sellbird import dashboard_instance
from sellbird.desktop import tray
from sellbird.desktop_cli import cmd_tray


class FakeDashboard:
    def __init__(self, instance="abc", token="user-token"):
        self.instance = instance
        self.token = token
        self.running = False
        self.paused = ""
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/instance":
            return httpx.Response(200, json={"instance": self.instance})
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(401, json={"error": "unauthorized"})
        if path == "/api/system/status":
            return httpx.Response(200, json={
                "sending": {"reason": self.paused},
                "pause_all": {"paused": False},
            })
        if path == "/api/sending/pause":
            self.paused = "paused from dashboard"
            return httpx.Response(200, json={"success": True})
        if path == "/api/sending/resume":
            self.paused = ""
            return httpx.Response(200, json={"success": True})
        return httpx.Response(404, json={})


@pytest.fixture
def setup(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    from sellbird.dashboard_auth import load_or_create_token
    fake = FakeDashboard(token=load_or_create_token(data / "dashboard-token"))
    opened, launched = [], []
    controller = tray.TrayController(
        data, port=5600, transport=httpx.MockTransport(fake.handler),
        launcher=lambda argv, log: launched.append((argv, log)),
        opener=opened.append, sleep=lambda s: None)
    return data, fake, controller, opened, launched


def _publish(data, instance="abc"):
    dashboard_instance.write(data, host="127.0.0.1", port=5600, instance=instance)


def test_no_dashboard_means_stopped_and_nothing_is_sent(setup):
    _data, fake, c, opened, _ = setup
    assert c.status().dashboard == "stopped"
    assert fake.requests == []
    assert c.open_dashboard() is False and opened == []


def test_another_program_on_the_port_never_gets_the_token(setup):
    data, fake, c, _, _ = setup
    _publish(data, instance="someone-else")
    assert c.status().dashboard == "stopped"
    assert all("authorization" not in r.headers for r in fake.requests)


def test_it_starts_the_dashboard_and_waits_for_it(setup, monkeypatch):
    data, _fake, c, _, launched = setup
    clock = iter(range(1000))
    monkeypatch.setattr(c, "_clock", lambda: next(clock))
    c._launcher = lambda argv, log: (launched.append((argv, log)), _publish(data))
    assert c.start_dashboard() == "The dashboard started."
    argv, log = launched[0]
    assert argv[-4:] == ["sellbird", "dashboard", "--port", "5600"] and "-P" in argv
    assert log == data / tray.START_LOG
    assert c.start_dashboard() == "The dashboard is running."
    assert len(launched) == 1


def test_it_says_so_when_the_dashboard_never_answers(setup, monkeypatch):
    _data, _fake, c, _, _launched = setup
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(c, "_clock", lambda: next(clock))
    assert "didn't answer" in c.start_dashboard()


def test_the_menu_reports_r_flow_and_sending_without_agent_controls(setup):
    data, fake, c, _, _ = setup
    _publish(data)
    status = c.status()
    assert status.dashboard == "running"
    labels = [r.label for r in tray.menu_items(status, False)]
    assert "Open dashboard" in labels and "Pause sending" in labels
    assert labels[0].startswith("R Flow:")
    assert not any(label in ("Start Sellbird", "Stop Sellbird") for label in labels)

    assert c.pause_sending() == "Sending is paused."
    status = c.status()
    assert tray.state_label(status) == "running, sending paused"
    assert tray.icon_state(status) == "paused"
    labels = [r.label for r in tray.menu_items(status, True)]
    assert "Resume sending" in labels
    assert c.resume_sending() == "Sending resumed."
    posts = [r for r in fake.requests if r.method == "POST"]
    assert all(r.headers["authorization"] == f"Bearer {fake.token}" for r in posts)


def test_a_rejected_token_reads_as_signed_out(setup):
    data, fake, c, _, _ = setup
    _publish(data)
    fake.token = "a-new-one"
    status = c.status()
    assert status.error == tray.SIGNED_OUT and tray.state_label(status) == "signed out"
    rows = {r.action: r for r in tray.menu_items(status, False)}
    assert rows["open"].enabled


def test_open_hands_the_link_to_the_browser_only(setup, capsys):
    data, fake, c, opened, _ = setup
    _publish(data)
    assert c.open_dashboard() is True
    assert opened == [f"http://127.0.0.1:5600/#token={fake.token}"]
    assert fake.token not in capsys.readouterr().out


def test_the_port_is_remembered(tmp_path):
    assert tray.resolve_port(tmp_path, None) == tray.DEFAULT_PORT
    tray.remember_port(tmp_path, 5601)
    assert tray.resolve_port(tmp_path, None) == 5601
    assert tray.resolve_port(tmp_path, 5602) == 5602
    (tmp_path / tray.TRAY_JSON).write_text(json.dumps({"port": "x"}))
    assert tray.resolve_port(tmp_path, None) == tray.DEFAULT_PORT


def test_sending_action_runs_off_the_menu_thread_and_refreshes(setup):
    data, fake, c, _, _ = setup
    _publish(data)
    ran = []

    class Py:
        class MenuItem:
            def __init__(self, label, action, checked=None, enabled=True):
                self.label, self.action, self.enabled = label, action, enabled

    app = tray.TrayApp(c, Py, autostart=lambda: False, spawn=lambda fn: (ran.append(fn), fn()),
                       ui=lambda fn: None)
    app.refresh()
    items = app.menu_items()
    pause = next(i for i in items if i.label == "Pause sending")
    pause.action(None, pause)
    assert fake.paused and ran
    assert any(i.label == "Resume sending" for i in app.menu_items())


def test_no_tray_without_pystray(tmp_path, monkeypatch):
    real = builtins.__import__

    def blocked(name, *a, **k):
        if name == "pystray":
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(tray.TrayUnavailable):
        tray.run_tray(tmp_path)


def test_status_prints_no_link_or_token(setup, capsys):
    data, fake, _c, _, _ = setup
    _publish(data)
    cmd_tray(argparse.Namespace(status=True, port=5600), data_dir=data,
             transport=httpx.MockTransport(fake.handler))
    out = capsys.readouterr().out
    assert "R Flow: running" in out and fake.token not in out and "http" not in out


def test_tray_process_lock_prevents_duplicate_instances(tmp_path):
    from sellbird.pidfile import hold_process_lock, release_process_lock

    path = tmp_path / "tray.lock"
    first = hold_process_lock(path)
    assert first is not None
    try:
        assert hold_process_lock(path) is None
    finally:
        release_process_lock(first)
    second = hold_process_lock(path)
    assert second is not None
    release_process_lock(second)


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="POSIX modes")
def test_the_start_log_is_owner_only(tmp_path, monkeypatch):
    import os
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: None)
    log = tmp_path / "data" / tray.START_LOG
    tray.default_launcher(["true"], log)
    assert os.stat(log).st_mode & 0o777 == 0o600


def test_icon_is_the_bird_with_a_state_dot():
    pytest.importorskip("PIL")
    from sellbird.desktop.tray import COLORS, make_icon

    for dark, bird in ((True, (255, 255, 255)), (False, (29, 29, 31))):
        image = make_icon("running", dark)
        assert image.size == (64, 64)
        pixels = [image.getpixel((x, y)) for x in range(64) for y in range(64)]
        # the swallow is drawn in the bar's contrasting color, not one flat circle
        assert sum(1 for p in pixels if p[3] > 200 and p[:3] == bird) > 200
        assert image.getpixel((0, 0))[3] == 0
    for state, hex_ in COLORS.items():
        dot = make_icon(state, True).getpixel((47, 47))
        want = tuple(int(hex_[i:i + 2], 16) for i in (1, 3, 5))
        assert all(abs(a - b) < 12 for a, b in zip(dot[:3], want)), state


def test_menubar_icon_is_drawn_at_retina_size():
    pytest.importorskip("PIL")
    import io

    from PIL import Image

    from sellbird.desktop.tray import MENUBAR_PT, menubar_png

    image = Image.open(io.BytesIO(menubar_png("running", True)))
    # twice the point size, and wider than tall like the bird, not a 22px square
    assert image.size == (MENUBAR_PT[0] * 2, MENUBAR_PT[1] * 2)
    assert image.size[0] > image.size[1]
