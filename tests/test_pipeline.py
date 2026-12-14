"""Tests for per-source filtering, transforms, reminders, notes, and date windows."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from calwrangler.config import (
    FilterConfig,
    FilterRule,
    ReminderConfig,
    SourceConfig,
    TextReplaceRule,
    TransformConfig,
)
from calwrangler.models import CalendarEvent
from calwrangler.pipeline import run_pipeline


def _make_source(**kwargs) -> SourceConfig:
    base = dict(
        id="dpw",
        name="Town DPW",
        destination="town",
        type="ics",
        url="https://example.org/dpw.ics",
    )
    base.update(kwargs)
    return SourceConfig(**base)


def test_include_exclude_and_date_window_filters() -> None:
    tz = ZoneInfo("America/New_York")
    ref_now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    events = [
        CalendarEvent("dpw", "Recycling Pickup - Zone A", date(2026, 12, 16), date(2026, 12, 17), all_day=True),
        CalendarEvent("dpw", "Recycling Pickup - Zone B", date(2026, 12, 17), date(2026, 12, 18), all_day=True),
        CalendarEvent("dpw", "Old Recycling - Zone A", date(2025, 1, 5), date(2025, 1, 6), all_day=True),
        CalendarEvent(
            "dpw",
            "Town Council Meeting",
            datetime(2026, 12, 20, 19, 0, tzinfo=tz),
            datetime(2026, 12, 20, 21, 0, tzinfo=tz),
        ),
    ]

    src = _make_source(
        filters=FilterConfig(
            past_days=14,
            future_days=90,
            exclude=[FilterRule(pattern="Zone B")],
        )
    )
    res = run_pipeline(events, src, reference_now=ref_now)
    kept_titles = [e.summary for e in res.kept]
    assert kept_titles == ["Recycling Pickup - Zone A", "Town Council Meeting"]
    assert len(res.filtered) == 2


def test_transforms_replace_prefix_notes_and_reminders() -> None:
    tz = ZoneInfo("America/New_York")
    ref_now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    events = [
        CalendarEvent(
            source_id="dpw",
            summary="Township of Example - DPW   Zone A Recycling  ",
            start=date(2026, 12, 16),
            end=date(2026, 12, 17),
            all_day=True,
            description="Put cans at curb.",
        ),
        CalendarEvent(
            source_id="dpw",
            summary="[DPW] Already Prefixed Meeting",
            start=datetime(2026, 12, 18, 18, 0, tzinfo=tz),
            end=datetime(2026, 12, 18, 19, 0, tzinfo=tz),
            all_day=False,
        ),
    ]

    src = _make_source(
        transforms=TransformConfig(
            prefix="[DPW] ",
            replace=[
                TextReplaceRule(pattern="Township of Example - DPW ", replacement=""),
            ],
            append_notes="Synced via CalWrangler",
            default_location="Municipal Building",
            reminders=[ReminderConfig(method="popup", minutes=45)],
            all_day_reminders=[ReminderConfig(method="popup", minutes=300)],
        )
    )

    res = run_pipeline(events, src, reference_now=ref_now)
    assert len(res.kept) == 2

    all_day_ev = res.kept[0]
    assert all_day_ev.summary == "[DPW] Zone A Recycling"
    assert all_day_ev.location == "Municipal Building"
    assert all_day_ev.description == "Put cans at curb.\n\nSynced via CalWrangler"
    assert [(r.method, r.minutes) for r in all_day_ev.reminders] == [("popup", 300)]

    timed_ev = res.kept[1]
    # Prefix must be idempotent
    assert timed_ev.summary == "[DPW] Already Prefixed Meeting"
    assert [(r.method, r.minutes) for r in timed_ev.reminders] == [("popup", 45)]
