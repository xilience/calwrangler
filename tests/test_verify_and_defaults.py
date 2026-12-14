"""Tests for destination defaults, label matching, color-coded Verify engine, and ICS Inspector."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from calwrangler.config import (
    AppConfig,
    DestinationConfig,
    DestinationDefaultsConfig,
    FilterConfig,
    FilterRule,
    ReminderConfig,
    SourceConfig,
    TextReplaceRule,
    TransformConfig,
)
from calwrangler.engine import SyncEngine
from calwrangler.state import StateStore
from calwrangler.verify import build_diff_segments, inspect_destination_ics, run_verify
from calwrangler.web.app import create_app


def test_destination_defaults_label_matching_and_transform_cascade() -> None:
    cfg = AppConfig(
        destination_defaults=DestinationDefaultsConfig(
            type="ics_only",
            publish_ics=True,
            timezone="America/New_York",
            defaults=TransformConfig(
                reminders=[ReminderConfig(method="popup", minutes=30)],
                replace=[TextReplaceRule(pattern="  ", replacement=" ")],
            ),
        ),
        destinations=[
            DestinationConfig(
                id="sports",
                label="Kids Sports",
                defaults=TransformConfig(
                    color_id="10",
                    reminders=[
                        ReminderConfig(method="popup", minutes=90),
                        ReminderConfig(method="popup", minutes=30),
                    ],
                ),
            ),
            DestinationConfig(
                id="town",
                label="Town & School",
                publish_ics=False,
            ),
        ],
        sources=[
            SourceConfig(
                id="soccer",
                name="Youth Soccer",
                destination="Kids Sports",  # Matches by label!
                url="https://example.org/soccer.ics",
                transforms=TransformConfig(prefix="Soccer: "),
            ),
            SourceConfig(
                id="dpw",
                name="Town DPW",
                destination="town & school",  # Case-insensitive label match!
                url="https://example.org/dpw.ics",
                transforms=TransformConfig(reminders=[]),  # Explicit empty overrides global 30m
            ),
        ],
    )

    assert cfg.destinations[0].type == "ics_only"
    assert cfg.destinations[0].publish_ics is True
    assert cfg.destinations[1].publish_ics is False

    # Sources resolved cleanly to canonical destination IDs
    assert cfg.get_source("soccer").destination == "sports"
    assert cfg.get_source("dpw").destination == "town"

    # Lookup by label works too
    assert cfg.get_destination("Kids Sports").id == "sports"

    # Effective transforms cascade destination_defaults -> destination.defaults -> source.transforms
    soccer_xf = cfg.effective_transforms(cfg.get_source("soccer"))
    assert soccer_xf.prefix == "Soccer: "
    assert soccer_xf.color_id == "10"
    assert [(r.method, r.minutes) for r in (soccer_xf.reminders or [])] == [
        ("popup", 90),
        ("popup", 30),
    ]

    dpw_xf = cfg.effective_transforms(cfg.get_source("dpw"))
    assert dpw_xf.reminders == []


def test_build_diff_segments_identical_vs_changed() -> None:
    changed, segs = build_diff_segments("Field 4", "Field 4")
    assert changed is False
    assert [(s.op, s.text) for s in segs] == [("equal", "Field 4")]

    changed2, segs2 = build_diff_segments("HS - Holiday Concert", "[School] Holiday Concert")
    assert changed2 is True
    ops = {s.op for s in segs2}
    assert ops == {"delete", "insert", "equal"}


@pytest.mark.asyncio
async def test_verify_and_ics_inspector_live_and_synced(tmp_path: Path) -> None:
    sample_ics = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:icalendar-ruby
BEGIN:VEVENT
UID:aaaa1111-1111-4111-8111-111111111111
DTSTART:20261220T190000
DTEND:20261220T200000
LOCATION:Main Auditorium
SUMMARY:Winter Concert
END:VEVENT
BEGIN:VEVENT
UID:bbbb2222-2222-4222-8222-222222222222
DTSTART:20261221T090000
DTEND:20261221T100000
SUMMARY:Staff Only Briefing
END:VEVENT
END:VCALENDAR
"""

    transport = httpx.MockTransport(lambda _req: httpx.Response(200, text=sample_ics))
    async with httpx.AsyncClient(transport=transport) as client:
        state = StateStore(tmp_path / "state.db")
        cfg = AppConfig(
            destination_defaults=DestinationDefaultsConfig(type="ics_only", publish_ics=True),
            destinations=[
                DestinationConfig(
                    id="town",
                    label="Town & School",
                    defaults=TransformConfig(
                        reminders=[ReminderConfig(method="popup", minutes=60)],
                    ),
                )
            ],
            sources=[
                SourceConfig(
                    id="school",
                    name="School District",
                    destination="Town & School",
                    url="https://example.org/school.ics",
                    timezone="America/New_York",
                    filters=FilterConfig(
                        past_days=30,
                        future_days=90,
                        exclude=[FilterRule(pattern="Staff Only")],
                    ),
                    transforms=TransformConfig(
                        prefix="[School] ",
                        append_notes="District Calendar",
                    ),
                )
            ],
        )
        ref_now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

        # 1. Verify before syncing
        rep = await run_verify(cfg, state, http_client=client, reference_now=ref_now)
        assert len(rep.sources) == 1
        assert rep.sources[0].kept == 1
        assert rep.sources[0].filtered == 1
        assert rep.sources[0].sync_new == 1

        kept_row = next(r for r in rep.rows if r.status == "kept")
        assert kept_row.sync_status == "new"
        assert kept_row.summary is not None and kept_row.summary.changed is True
        assert kept_row.time_field is not None and kept_row.time_field.changed is True  # floating TZ repaired
        assert kept_row.location is not None and kept_row.location.changed is False  # identical -> no color!
        assert kept_row.reminders is not None and kept_row.reminders.changed is True
        assert kept_row.reminders.dest_value == "popup 1h"
        assert kept_row.description is not None and kept_row.description.changed is True

        # 2. Live ICS Inspector works even BEFORE syncing
        live_ics = await inspect_destination_ics(
            cfg, state, "Town & School", live=True, http_client=client, reference_now=ref_now
        )
        assert live_ics["valid_rfc5545"] is True
        assert live_ics["event_count"] == 1
        assert live_ics["events"][0]["summary"] == "[School] Winter Concert"
        assert live_ics["events"][0]["reminders"] == [{"method": "popup", "minutes": 60}]
        assert "BEGIN:VCALENDAR" in live_ics["ics_text"]

        # 3. Sync, then verify again -> sync_status becomes "identical"
        engine = SyncEngine(state_store=state, http_client=client)
        await engine.sync_all(cfg, notify=False, reference_now=ref_now)
        rep2 = await run_verify(cfg, state, http_client=client, reference_now=ref_now)
        kept_row2 = next(r for r in rep2.rows if r.status == "kept")
        assert kept_row2.sync_status == "identical"

        # 4. Synced ICS Inspector now matches live
        synced_ics = await inspect_destination_ics(cfg, state, "town", live=False)
        assert synced_ics["event_count"] == 1
        assert synced_ics["events"][0]["summary"] == "[School] Winter Concert"


def test_web_verify_and_ics_inspector_routes(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """version: 1
destination_defaults:
  type: ics_only
  publish_ics: true
destinations:
  - id: town
    label: "Town & School"
sources: []
""",
        encoding="utf-8",
    )
    app = create_app(config_path=cfg_file, db_path=tmp_path / "state.db", enable_scheduler=False)
    client = TestClient(app)

    assert client.get("/verify").status_code == 200
    assert client.get("/ics").status_code == 200

    v_res = client.post("/api/verify", json={})
    assert v_res.status_code == 200
    assert v_res.json()["totals"]["events"] == 0

    ics_res = client.get("/api/ics/town?live=false")
    assert ics_res.status_code == 200
    assert ics_res.json()["valid_rfc5545"] is True
    assert ics_res.json()["destination_name"] == "Town & School"
