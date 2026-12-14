"""End-to-end tests for SyncEngine, SQLite state, diffing, ICS export, and Apprise formatting."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from icalendar import Calendar

from calwrangler.config import (
    AppConfig,
    ConfigStore,
    DestinationConfig,
    FilterConfig,
    SourceConfig,
    TransformConfig,
)
from calwrangler.engine import SyncEngine
from calwrangler.models import CalendarEvent
from calwrangler.notifier import format_sync_digest
from calwrangler.state import StateStore
from calwrangler.targets.base import CalendarTarget
from calwrangler.targets.ics_export import build_destination_ics


class FakeCalendarTarget(CalendarTarget):
    def __init__(self) -> None:
        self.events: dict[str, CalendarEvent] = {}
        self.upserts = 0
        self.deletes = 0
        self._seq = 0

    def upsert_event(self, event: CalendarEvent, existing_external_id: str | None = None) -> str:
        self.upserts += 1
        eid = existing_external_id or f"gcal_{self._seq}"
        if not existing_external_id:
            self._seq += 1
        self.events[eid] = event
        return eid

    def delete_event(self, external_event_id: str) -> None:
        self.deletes += 1
        self.events.pop(external_event_id, None)


@pytest.mark.asyncio
async def test_full_sync_lifecycle_with_volatile_uids_and_score_updates(tmp_path: Path) -> None:
    feed_version = {"v": 1}

    ics_v1 = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:icalendar-ruby
BEGIN:VEVENT
UID:aaaa1111-1111-4111-8111-111111111111
DTSTART;TZID=America/New_York:20261220T140000
DTEND;TZID=America/New_York:20261220T153000
SUMMARY:Rockets at Riverside
LOCATION:Field 4
END:VEVENT
BEGIN:VEVENT
UID:bbbb2222-2222-4222-8222-222222222222
DTSTART;TZID=America/New_York:20261222T180000
DTEND;TZID=America/New_York:20261222T190000
SUMMARY:Team Practice
END:VEVENT
END:VCALENDAR
"""
    # V2: Brand new random UIDs, identical content -> should result in ZERO target writes!
    ics_v2 = ics_v1.replace("aaaa1111-1111-4111-8111-111111111111", "cccc3333-3333-4333-8333-333333333333").replace(
        "bbbb2222-2222-4222-8222-222222222222", "dddd4444-4444-4444-8444-444444444444"
    )
    # V3: Score posted on game 1 + Practice removed!
    ics_v3 = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:icalendar-ruby
BEGIN:VEVENT
UID:eeee5555-5555-4555-8555-555555555555
DTSTART;TZID=America/New_York:20261220T140000
DTEND;TZID=America/New_York:20261220T153000
SUMMARY:Rockets at Riverside (W 3-1)
LOCATION:Field 4
END:VEVENT
END:VCALENDAR
"""

    def handler(request: httpx.Request) -> httpx.Response:
        bodies = {1: ics_v1, 2: ics_v2, 3: ics_v3}
        return httpx.Response(200, text=bodies[feed_version["v"]])

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        state = StateStore(tmp_path / "state.db")
        fake_target = FakeCalendarTarget()
        engine = SyncEngine(
            state_store=state,
            target_factory=lambda _d, _c: fake_target,
            http_client=client,
        )

        cfg = AppConfig(
            destinations=[
                DestinationConfig(
                    id="sports",
                    name="Kids Sports",
                    type="google_calendar",
                    calendar_id="fake@group.calendar.google.com",
                )
            ],
            sources=[
                SourceConfig(
                    id="soccer",
                    name="Soccer",
                    destination="sports",
                    type="ics",
                    url="https://soccer.example.org/cal.ics",
                    filters=FilterConfig(past_days=30, future_days=90),
                    transforms=TransformConfig(prefix="Soccer: "),
                )
            ],
        )

        ref_now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

        # Run 1: Initial sync adds 2 events
        r1 = await engine.sync_all(cfg, notify=False, reference_now=ref_now)
        assert r1.total_added == 2
        assert r1.total_modified == 0
        assert r1.total_removed == 0
        assert fake_target.upserts == 2
        assert r1.source_stats[0].volatile_uid_detected is True

        # Run 2: Brand new random UIDs, same events -> ZERO writes!
        feed_version["v"] = 2
        r2 = await engine.sync_all(cfg, notify=False, reference_now=ref_now)
        assert r2.total_added == 0
        assert r2.total_modified == 0
        assert r2.total_removed == 0
        assert fake_target.upserts == 2
        assert fake_target.deletes == 0

        # Run 3: Score posted -> 1 in-place update, 1 removed
        feed_version["v"] = 3
        r3 = await engine.sync_all(cfg, notify=False, reference_now=ref_now)
        assert r3.total_added == 0
        assert r3.total_modified == 1
        assert r3.total_removed == 1
        assert fake_target.upserts == 3
        assert fake_target.deletes == 1
        assert len(fake_target.events) == 1

        # Verify digest formatting
        title, body = format_sync_digest(r3, cfg)
        assert "~1 updated, -1 removed" in title
        assert "Rockets at Riverside (W 3-1)" in body
        assert "Team Practice" in body

        # Verify cleaned .ics export
        ics_bytes = build_destination_ics("Kids Sports", state.get_destination_events("sports"))
        parsed_cal = Calendar.from_ical(ics_bytes)
        vevents = [c for c in parsed_cal.walk() if c.name == "VEVENT"]
        assert len(vevents) == 1
        assert str(vevents[0].get("SUMMARY")) == "Soccer: Rockets at Riverside (W 3-1)"


def test_example_config_is_valid() -> None:
    example_path = Path(__file__).resolve().parents[1] / "config.example.yaml"
    cfg = ConfigStore(example_path).load()
    assert len(cfg.destinations) == 2
    assert len(cfg.sources) == 4
