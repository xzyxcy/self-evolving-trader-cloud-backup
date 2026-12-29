import json
from pathlib import Path
from web import entry_reports as reports, profit


def test_demo_signal_contains_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("ENTRY_SIGNAL_DIR", str(tmp_path))
    monkeypatch.setattr(reports, "_last", (None, 0.0))
    demo = ("demo", "demo:first-account", "first-account")
    reports.signal(demo)
    f = tmp_path / "pulse.json"
    info = json.loads(f.read_text())
    assert info == {"mode": "demo", "pin": reports.pin(demo)}
    assert "first-account" not in f.read_text()
    reports.signal(("live", "demo:first-account", "first-account"))
    assert json.loads(f.read_text()) == {"mode": "inactive", "pin": None}


def test_only_matching_demo_can_read_its_results(tmp_path, monkeypatch):
    a = ("demo", "a", "project-a")
    chart = "k-" + "1"*24 + ".json"
    directory = tmp_path / reports.pin(a)
    directory.mkdir()
    (directory / chart).write_text("[]")
    (directory / "summary.json").write_text('{"data":"isolated"}')
    monkeypatch.setenv("ENTRY_REPORT_DIR", str(tmp_path))
    monkeypatch.setattr(profit, "identity", lambda: a)
    assert reports.route(chart).body == b"[]"
    assert b"isolated" in reports.route("summary.json").body
    assert reports.route("../summary.json").status_code == 404
    for mode in [("demo", "b", "project-b"), ("paper", None, None), ("live", "a", "project-a")]:
        monkeypatch.setattr(profit, "identity", lambda: mode)
        assert reports.route(chart).status_code == 404
        result = json.loads(reports.route("summary.json").body)
        assert result["reference"] is False and not result["rows"]
    keys = iter([a, ("demo", "b", "project-b")])
    monkeypatch.setattr(profit, "identity", lambda: next(keys))
    assert reports.route("summary.json").status_code == 404
