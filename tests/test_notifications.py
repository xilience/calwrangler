"""Tests for Apprise v1 fallback, diagnostic hints, sync error surfacing, CLI, and Web UI test endpoint."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from calwrangler.cli import app as cli_app
from calwrangler.config import AppConfig, DestinationConfig, NotificationConfig, SourceConfig
from calwrangler.engine import SyncEngine
from calwrangler.models import ChangeType, EventChange, SyncRunReport
from calwrangler.notifier import (
    _is_apprise_api_url_without_version,
    _with_apprise_version,
    deliver_sync_notifications,
    send_test_notification,
)
from calwrangler.state import StateStore
from calwrangler.web.app import create_app

SAMPLE_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Example//Test//EN
BEGIN:VEVENT
UID:ev-1@example.org
DTSTART:20261220T180000Z
DTEND:20261220T190000Z
SUMMARY:School Concert
END:VEVENT
END:VCALENDAR
"""


def test_apprise_url_version_helpers() -> None:
    assert _is_apprise_api_url_without_version("apprise://apprise:8000/mykey?tags=calendar")
    assert _is_apprise_api_url_without_version("apprises://notify.example.com/mykey")
    assert not _is_apprise_api_url_without_version("apprise://apprise:8000/mykey?version=1&tags=calendar")
    assert not _is_apprise_api_url_without_version("apprise://apprise:8000/mykey?VERSION=2")
    assert not _is_apprise_api_url_without_version("pover://user@token")

    rewritten = _with_apprise_version("apprise://apprise:8000/mykey?tags=calendar", "1")
    assert rewritten == "apprise://apprise:8000/mykey?tags=calendar&version=1"
    assert _with_apprise_version("apprise://apprise:8000/mykey", "1") == "apprise://apprise:8000/mykey?version=1"


def test_apprise_v1_fallback_succeeds_with_warning() -> None:
    cfg = AppConfig(
        notifications=NotificationConfig(
            enabled=True,
            urls=["apprise://apprise-host:8000/apprise?tags=calendar"],
        )
    )
    calls: list[str] = []

    def fake_run(raw_url: str, *, title: str, body: str, notify_type: object):
        calls.append(raw_url)
        if "version=1" not in raw_url:
            return (
                False,
                "apprise://apprise-host:8000/a...e/?tags=calendar",
                ["Failed to send Apprise API notification: error=204."],
                True,
            )
        return (
            True,
            "apprise://apprise-host:8000/a...e/?tags=calendar&version=1",
            [],
            True,
        )

    with patch("calwrangler.notifier._run_apprise_notify", side_effect=fake_run):
        res = send_test_notification(cfg)

    assert res.attempted is True
    assert res.ok is True
    assert len(calls) == 2
    assert calls[0] == "apprise://apprise-host:8000/apprise?tags=calendar"
    assert "version=1" in calls[1]
    assert res.results[0].used_v1_fallback is True
    assert res.results[0].warning is not None
    assert "version=1" in res.results[0].warning
    assert len(res.warnings) == 1
    assert res.errors == []


def test_apprise_v1_also_204_includes_tag_and_key_hint() -> None:
    cfg = AppConfig(
        notifications=NotificationConfig(
            enabled=True,
            urls=["apprise://apprise-host:8000/apprise?tags=nonexistent"],
        )
    )

    def fake_run(raw_url: str, *, title: str, body: str, notify_type: object):
        return (
            False,
            "apprise://apprise-host:8000/a...e/?tags=nonexistent",
            ["Failed to send Apprise API notification: error=204."],
            True,
        )

    with patch("calwrangler.notifier._run_apprise_notify", side_effect=fake_run):
        res = send_test_notification(cfg)

    assert res.attempted is True
    assert res.ok is False
    assert len(res.errors) == 1
    assert "204" in res.errors[0]
    assert "?tags=..." in res.errors[0]


def test_explicit_version_2_does_not_auto_fallback() -> None:
    cfg = AppConfig(
        notifications=NotificationConfig(
            enabled=True,
            urls=["apprise://apprise-host:8000/apprise?version=2"],
        )
    )
    calls: list[str] = []

    def fake_run(raw_url: str, *, title: str, body: str, notify_type: object):
        calls.append(raw_url)
        return (False, "apprise://apprise-host:8000/a...e/?version=2", ["error=204"], True)

    with patch("calwrangler.notifier._run_apprise_notify", side_effect=fake_run):
        res = send_test_notification(cfg)

    assert len(calls) == 1
    assert res.ok is False


def test_deliver_sync_notifications_skips_when_no_changes_and_on_changes_only() -> None:
    cfg = AppConfig(
        notifications=NotificationConfig(
            enabled=True,
            on_changes_only=True,
            urls=["pover://user@token"],
        )
    )
    report = SyncRunReport(run_id="r1", started_at="2026-12-17T00:00:00+00:00")
    res = deliver_sync_notifications(report, cfg)
    assert res.attempted is False
    assert res.ok is True


def test_deliver_sync_notifications_redacts_invalid_url() -> None:
    cfg = AppConfig(
        notifications=NotificationConfig(
            enabled=True,
            on_changes_only=False,
            urls=["notarealscheme://secretuser:supersecretpass@example.com/private-token"],
        )
    )
    report = SyncRunReport(
        run_id="r2",
        started_at="2026-12-17T00:00:00+00:00",
        changes=[
            EventChange(
                destination_id="school",
                source_id="src1",
                change_type=ChangeType.ADDED,
                stable_key="k1",
                summary="Test",
                start_iso="2026-12-20",
                end_iso="2026-12-21",
            )
        ],
    )
    res = deliver_sync_notifications(report, cfg)
    assert res.attempted is True
    assert res.ok is False
    assert "supersecretpass" not in res.errors[0]
    assert "private-token" not in res.errors[0]


@pytest.mark.asyncio
async def test_sync_engine_persists_notification_failures_to_history(tmp_path: Path) -> None:
    cfg = AppConfig(
        destinations=[DestinationConfig(id="school", name="School", type="ics_only")],
        sources=[
            SourceConfig(
                id="src1",
                name="Test Feed",
                destination="school",
                type="ics",
                url="https://example.org/test.ics",
            )
        ],
        notifications=NotificationConfig(
            enabled=True,
            on_changes_only=True,
            urls=["apprise://apprise-host:8000/apprise?version=1&tags=badtag"],
        ),
    )

    transport = httpx.MockTransport(lambda req: httpx.Response(200, text=SAMPLE_ICS))
    state = StateStore(tmp_path / "state.db")

    def fake_run(raw_url: str, *, title: str, body: str, notify_type: object):
        return (
            False,
            "apprise://apprise-host:8000/a...e/?version=1&tags=badtag",
            ["Failed to send Apprise API notification: error=204."],
            True,
        )

    async with httpx.AsyncClient(transport=transport) as client:
        engine = SyncEngine(state_store=state, http_client=client)
        with patch("calwrangler.notifier._run_apprise_notify", side_effect=fake_run):
            report = await engine.sync_all(cfg, notify=True)

    assert report.total_added == 1
    assert report.notification_attempted is True
    assert report.notification_ok is False
    assert report.status == "partial"
    assert any(e.startswith("[notifications]") and "204" in e for e in report.errors)

    runs = state.get_recent_runs(limit=5)
    assert len(runs) == 1
    assert runs[0]["status"] == "partial"
    assert any("[notifications]" in e for e in runs[0]["errors"])


def test_web_api_notification_test_and_ui_surfacing(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """version: 1
settings:
  default_timezone: America/New_York
notifications:
  enabled: true
  urls:
    - apprise://apprise-host:8000/apprise?version=1&tags=calendar
destinations:
  - id: town
    name: Town
    type: ics_only
sources: []
""",
        encoding="utf-8",
    )
    app = create_app(config_path=cfg_file, db_path=tmp_path / "state.db", enable_scheduler=False)
    client = TestClient(app)

    # Dashboard & Config pages include the Test Notification button
    dash = client.get("/")
    assert dash.status_code == 200
    assert "Test Notification" in dash.text
    assert "1 target(s)" in dash.text

    cfg_page = client.get("/config")
    assert cfg_page.status_code == 200
    assert "Test Notification" in cfg_page.text

    # Successful test endpoint
    with patch(
        "calwrangler.notifier._run_apprise_notify",
        return_value=(True, "apprise://apprise-host:8000/a...e/?version=1&tags=calendar", [], True),
    ):
        ok_resp = client.post("/api/notifications/test", json={})
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["ok"] is True
    assert body["attempted"] is True
    assert len(body["results"]) == 1

    # Failed test endpoint returns 400 with diagnostic errors
    with patch(
        "calwrangler.notifier._run_apprise_notify",
        return_value=(False, "apprise://apprise-host:8000/a...e/?version=1&tags=calendar", ["error=204"], True),
    ):
        err_resp = client.post("/api/notifications/test", json={})
    assert err_resp.status_code == 400
    assert err_resp.json()["ok"] is False
    assert "204" in err_resp.json()["errors"][0]


def test_cli_notify_test_command() -> None:
    runner = CliRunner()

    with patch(
        "calwrangler.notifier._run_apprise_notify",
        return_value=(True, "apprise://apprise-host:8000/a...e/?version=1", [], True),
    ):
        res_ok = runner.invoke(
            cli_app,
            ["notify", "test", "--url", "apprise://apprise-host:8000/apprise?version=1"],
        )
    assert res_ok.exit_code == 0
    assert "OK" in res_ok.stdout

    with patch(
        "calwrangler.notifier._run_apprise_notify",
        return_value=(False, "apprise://apprise-host:8000/a...e/?version=1", ["error=204"], True),
    ):
        res_fail = runner.invoke(
            cli_app,
            ["notify", "test", "--url", "apprise://apprise-host:8000/apprise?version=1"],
        )
    assert res_fail.exit_code == 1
    assert "FAILED" in res_fail.stdout
