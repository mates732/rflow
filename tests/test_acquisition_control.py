import pytest
import yaml

from sellbird.acquisition_control import update_acquisition_config


def test_acquisition_settings_backup_and_preserve_unrelated_values(tmp_path):
    path = tmp_path / "sellbird.local.yaml"
    original = "product:\n  name: Example product\nchannels:\n  email:\n    enabled: false\n"
    path.write_text(original, encoding="utf-8")

    saved = update_acquisition_config(path, {
        "enabled": True,
        "mode": "draft",
        "start_date": "2026-11-14",
        "weekdays": [0, 1, 2, 3, 4, 5, 6],
        "allowed_sources": ["osm"],
        "max_daily_sends": 5,
    })

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["product"]["name"] == "Example product"
    assert data["channels"]["email"] == {"enabled": False, "max_daily_sends": 5}
    assert data["daily_workflow"]["enabled"] is True
    assert data["daily_workflow"]["start_date"] == "2026-11-14"
    assert data["daily_workflow"]["weekdays"] == list(range(7))
    assert data["daily_workflow"]["allowed_sources"] == ["osm"]
    assert (tmp_path / saved["backup"]).read_text(encoding="utf-8") == original


@pytest.mark.parametrize("values", [
    {"max_daily_sends": 6},
    {"max_hourly_sends": 61},
    {"min_send_interval_minutes": 1441},
    {"draft_target": 11},
    {"weekdays": []},
    {"allowed_sources": []},
    {"unknown": True},
])
def test_invalid_acquisition_settings_leave_config_unchanged(tmp_path, values):
    path = tmp_path / "sellbird.yaml"
    original = "product:\n  name: Example product\n"
    path.write_text(original, encoding="utf-8")

    with pytest.raises((ValueError, TypeError)):
        update_acquisition_config(path, values)

    assert path.read_text(encoding="utf-8") == original
    assert not list(tmp_path.glob("*.bak"))
