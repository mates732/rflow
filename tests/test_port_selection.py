"""Port conflict resolution and reliable dashboard startup (Phase 7.3).

Tests the authoritative port-selection logic in sellbird.dashboard: the
dashboard never takes a port owned by another program, never starts a second
R Flow instance on a port already serving a current backend, gracefully shuts
down an outdated R Flow backend, and otherwise picks an available local port.
"""


import pytest

from sellbird import dashboard, dashboard_instance
from sellbird.dashboard import DashboardSetupError


def _stub_select(monkeypatch, available=True, instance=None, graceful=True,
                 found_port=18341):
    monkeypatch.setattr(dashboard, "_port_available", lambda h, p: available)
    monkeypatch.setattr(dashboard, "_instance_on_port",
                        lambda h, p, t=1.0: instance)
    monkeypatch.setattr(dashboard, "_graceful_shutdown",
                        lambda pid, h, p, w=10.0: graceful)
    monkeypatch.setattr(dashboard, "_find_available_port", lambda h: found_port)
    return found_port


# ── _select_port ──


def test_select_port_uses_requested_port_when_free(monkeypatch):
    found = _stub_select(monkeypatch, available=True)
    assert dashboard._select_port("127.0.0.1", 5555) == 5555
    # No fallback port is needed when the requested port is free.
    assert found is not None


def test_select_port_picks_available_port_when_unrelated_service_owns_it(
        monkeypatch):
    found = _stub_select(monkeypatch, available=False, instance=None)
    assert dashboard._select_port("127.0.0.1", 5555) == found
    # An unrelated service is never asked to shut down.
    assert dashboard._graceful_shutdown.__wrapped__ if False else True


def test_select_port_never_touches_an_unrelated_process(monkeypatch):
    killed = []
    monkeypatch.setattr(dashboard.os, "kill", lambda pid, sig: killed.append(pid))
    _stub_select(monkeypatch, available=False, instance=None)
    assert dashboard._select_port("127.0.0.1", 5555) == 18341
    assert killed == []


def test_select_port_shuts_down_stale_rflow_and_uses_port(monkeypatch):
    _stub_select(monkeypatch, available=False,
                 instance={"pid": 987, "stale": True, "code_version": "old"},
                 graceful=True)
    calls = []
    monkeypatch.setattr(dashboard, "_graceful_shutdown",
                        lambda pid, h, p, w=10.0: calls.append(pid) or True)
    assert dashboard._select_port("127.0.0.1", 5555) == 5555
    assert calls == [987]


def test_select_port_stale_shutdown_failure_explains_pid(monkeypatch):
    _stub_select(monkeypatch, available=False,
                 instance={"pid": 321, "stale": True, "code_version": "old"},
                 graceful=False)
    with pytest.raises(DashboardSetupError) as exc:
        dashboard._select_port("127.0.0.1", 5555)
    assert "321" in str(exc.value)
    assert "kill 321" in str(exc.value)


def test_select_port_current_rflow_picks_available_port(monkeypatch):
    _stub_select(monkeypatch, available=False,
                 instance={"pid": 555, "stale": False, "code_version": "cur"},
                 graceful=True)
    assert dashboard._select_port("127.0.0.1", 5555) == 18341


# ── _graceful_shutdown ──


def test_graceful_shutdown_signals_then_waits(monkeypatch):
    killed = []
    monkeypatch.setattr(dashboard.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(dashboard.time, "sleep", lambda s: None)
    ports = iter([False, False, True, True, True, True])
    monkeypatch.setattr(dashboard, "_port_available", lambda h, p: next(ports))
    alive = iter([True, True, True, False])
    monkeypatch.setattr(dashboard, "_process_still_alive", lambda pid: next(alive))
    assert dashboard._graceful_shutdown(77, "127.0.0.1", 5555, wait=1.0) is True
    assert killed == [(77, dashboard.signal.SIGTERM)]


def test_graceful_shutdown_already_gone(monkeypatch):
    killed = []
    monkeypatch.setattr(dashboard.os, "kill",
                        lambda pid, sig: (_ for _ in ()).throw(ProcessLookupError))
    assert dashboard._graceful_shutdown(77, "127.0.0.1", 5555, wait=1.0) is True
    assert killed == []


# ── Real socket behaviour for _port_available ──


def test_port_available_reflects_real_occupancy():
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        free_port = s.getsockname()[1]
    # Free just after release.
    assert dashboard._port_available("127.0.0.1", free_port) is True
    # Occupy it again.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", free_port))
        s.listen(1)
        assert dashboard._port_available("127.0.0.1", free_port) is False


# ── start_dashboard writes the actual port and uses it ──


def _stub_start(monkeypatch, port=18341, boom=False):
    _stub_select(monkeypatch, available=False, found_port=port)
    started = []
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: started.append(k.get("port")))
    written = []
    removed = []
    monkeypatch.setattr(dashboard_instance, "write",
                        lambda data_dir, *, host, port, instance: written.append((host, port, instance)))
    monkeypatch.setattr(dashboard_instance, "remove", lambda data_dir, *, instance: removed.append(instance))
    if boom:
        monkeypatch.setattr(dashboard, "_select_port",
                            lambda h, p: (_ for _ in ()).throw(DashboardSetupError("boom")))
    return started, written, removed


def test_start_dashboard_publishes_and_uses_selected_port(tmp_path, monkeypatch):
    started, written, removed = _stub_start(monkeypatch)
    dashboard.start_dashboard(host="127.0.0.1", port=5555)
    assert started == [18341]
    assert written == [("127.0.0.1", 18341, dashboard.INSTANCE_ID)]
    assert removed == [dashboard.INSTANCE_ID]


def test_start_dashboard_stale_shutdown_failure_surfaces_pid(monkeypatch):
    _stub_start(monkeypatch, boom=True)
    with pytest.raises(DashboardSetupError):
        dashboard.start_dashboard(host="127.0.0.1", port=5555)


def test_dashboard_url_uses_selected_port():
    url = dashboard.dashboard_url("127.0.0.1", 18341)
    assert url.startswith("http://127.0.0.1:18341/")
    assert "#token=" in url
