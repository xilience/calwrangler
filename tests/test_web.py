"""Tests for FastAPI Web UI, REST API, config editor, and cleaned .ics feed endpoint."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from calwrangler.web.app import create_app

SAMPLE_CFG = """version: 1
settings:
  default_timezone: America/New_York
  sync_interval_minutes: 30
destinations:
  - id: town
    name: Town Calendar
    type: ics_only
    publish_ics: true
    ics_feed_token: secret123
sources: []
"""


def test_web_ui_health_pages_and_ics_feed_auth(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(SAMPLE_CFG, encoding="utf-8")
    db_file = tmp_path / "state.db"

    app = create_app(config_path=cfg_file, db_path=db_file, enable_scheduler=False)
    client = TestClient(app)

    # Health
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert r.json()["destinations"] == 1

    # HTML pages render cleanly
    for path in ("/", "/preview", "/config", "/history"):
        page = client.get(path)
        assert page.status_code == 200
        assert "CalWrangler" in page.text

    # Protected ICS feed enforces token
    assert client.get("/feeds/town.ics").status_code == 401
    ok_feed = client.get("/feeds/town.ics?token=secret123")
    assert ok_feed.status_code == 200
    assert "BEGIN:VCALENDAR" in ok_feed.text

    # Config validation & save with backup
    val = client.post("/api/config/validate", json={"yaml_text": SAMPLE_CFG})
    assert val.status_code == 200
    assert val.json()["valid"] is True

    bad = client.post("/api/config/validate", json={"yaml_text": "sources:\n  - id: broken"})
    assert bad.status_code == 400
    assert bad.json()["valid"] is False

    saved = client.post(
        "/api/config",
        json={"yaml_text": SAMPLE_CFG.replace("sync_interval_minutes: 30", "sync_interval_minutes: 15")},
    )
    assert saved.status_code == 200
    assert saved.json()["sync_interval_minutes"] == 15
    assert list(tmp_path.glob("config.yaml.*.bak"))


def test_read_only_config_blocks_saves(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(SAMPLE_CFG, encoding="utf-8")
    app = create_app(
        config_path=cfg_file,
        db_path=tmp_path / "state.db",
        enable_scheduler=False,
        read_only_config=True,
    )
    client = TestClient(app)
    resp = client.post("/api/config", json={"yaml_text": SAMPLE_CFG})
    assert resp.status_code == 403
