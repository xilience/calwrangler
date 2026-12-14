"""Tests for ICS parsing, malformed feed repair, and volatile-UID deduplication."""

from __future__ import annotations

from datetime import UTC, datetime

from calwrangler.config import DedupeConfig
from calwrangler.dedupe import assign_stable_keys
from calwrangler.sources.ics import parse_ics_text

THRILLSHARE_STYLE_FETCH_1 = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:icalendar-ruby
CALSCALE:GREGORIAN
BEGIN:VTIMEZONE
TZID:America/New_York
END:VTIMEZONE
BEGIN:VEVENT
DTSTAMP:20261211T232938Z
UID:8ce040b6-5a75-4103-905e-100c6274b2b3
DTSTART:20261215T190000
DTEND:20261215T200000
DESCRIPTION:
LOCATION:
SUMMARY:District Holiday Music Concert 
END:VEVENT
BEGIN:VEVENT
DTSTAMP:20261211T232938Z
UID:877aa8df-152a-4cd1-a8b6-abefdde5863a
DTSTART;VALUE=DATE:20261224
DTEND;VALUE=DATE:20261224
SUMMARY:Winter Break
END:VEVENT
END:VCALENDAR
"""

THRILLSHARE_STYLE_FETCH_2 = THRILLSHARE_STYLE_FETCH_1.replace(
    "8ce040b6-5a75-4103-905e-100c6274b2b3", "48954413-8a25-442f-94a1-5f55f566b7ac"
).replace(
    "877aa8df-152a-4cd1-a8b6-abefdde5863a", "9e815c2b-fff6-47ab-a2b9-c8683a867ac9"
)


def test_floating_times_and_zero_length_all_day_repaired() -> None:
    res = parse_ics_text(
        THRILLSHARE_STYLE_FETCH_1,
        source_id="school",
        fallback_timezone="America/New_York",
    )
    assert len(res.events) == 2
    assert res.prodid == "icalendar-ruby"
    assert any("floating timestamp" in w for w in res.warnings)

    concert = res.events[0]
    assert not concert.all_day
    # Repaired to America/New_York EST (-05:00 in December)
    assert concert.start_iso == "2026-12-15T19:00:00-05:00"
    assert concert.end_iso == "2026-12-15T20:00:00-05:00"

    all_day = res.events[1]
    assert all_day.all_day
    # Zero-length DTSTART==DTEND repaired to exclusive next-day end date
    assert all_day.start_iso == "2026-12-24"
    assert all_day.end_iso == "2026-12-25"


def test_volatile_ruby_uids_produce_identical_stable_keys() -> None:
    dedupe = DedupeConfig(uid_strategy="auto")
    f1 = parse_ics_text(THRILLSHARE_STYLE_FETCH_1, "school", "America/New_York")
    f2 = parse_ics_text(THRILLSHARE_STYLE_FETCH_2, "school", "America/New_York")

    r1 = assign_stable_keys(f1.events, "school", dedupe, prodid=f1.prodid)
    r2 = assign_stable_keys(f2.events, "school", dedupe, prodid=f2.prodid)

    assert r1.volatile_uid_detected is True
    assert r2.volatile_uid_detected is True
    assert [e.stable_key for e in f1.events] == [e.stable_key for e in f2.events]
    assert all(e.stable_key.startswith("fp:") for e in f1.events)


def test_byga_score_suffix_keeps_same_stable_key() -> None:
    byga_before = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:icalendar-ruby
BEGIN:VEVENT
UID:771c1cf0-a277-4f10-9eea-32bbfae168ea
DTSTART;TZID=America/New_York:20260912T160000
DTEND;TZID=America/New_York:20260912T170500
SUMMARY:United U12 at Riverside
END:VEVENT
END:VCALENDAR
"""
    byga_after_score = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:icalendar-ruby
BEGIN:VEVENT
UID:11111111-2222-4333-8444-555555555555
DTSTART;TZID=America/New_York:20260912T160000
DTEND;TZID=America/New_York:20260912T170500
SUMMARY:United U12 at Riverside (W 2-0)
END:VEVENT
END:VCALENDAR
"""
    dedupe = DedupeConfig(uid_strategy="auto")
    e1 = parse_ics_text(byga_before, "soccer", "America/New_York")
    e2 = parse_ics_text(byga_after_score, "soccer", "America/New_York")

    assign_stable_keys(e1.events, "soccer", dedupe, prodid=e1.prodid)
    assign_stable_keys(e2.events, "soccer", dedupe, prodid=e2.prodid)

    assert e1.events[0].stable_key == e2.events[0].stable_key
    assert e1.events[0].content_hash() != e2.events[0].content_hash()


def test_unknown_platform_runtime_uid_churn_migrates_keys() -> None:
    dedupe = DedupeConfig(uid_strategy="auto")
    ics1 = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Mystery Vendor//EN
BEGIN:VEVENT
UID:vendor-1
DTSTART;TZID=America/New_York:20261220T100000
DTEND;TZID=America/New_York:20261220T110000
SUMMARY:Event Alpha
END:VEVENT
BEGIN:VEVENT
UID:vendor-2
DTSTART;TZID=America/New_York:20261221T100000
DTEND;TZID=America/New_York:20261221T110000
SUMMARY:Event Beta
END:VEVENT
END:VCALENDAR
"""
    ics2 = ics1.replace("vendor-1", "vendor-991").replace("vendor-2", "vendor-992")

    f1 = parse_ics_text(ics1, "mystery", "America/New_York")
    r1 = assign_stable_keys(f1.events, "mystery", dedupe, prodid=f1.prodid)
    assert r1.volatile_uid_detected is False
    existing_snaps = {e.stable_key: e.snapshot_dict() for e in f1.events}

    f2 = parse_ics_text(ics2, "mystery", "America/New_York")
    r2 = assign_stable_keys(
        f2.events,
        "mystery",
        dedupe,
        prodid=f2.prodid,
        existing_by_key=existing_snaps,
    )
    assert r2.volatile_uid_detected is True
    assert len(r2.migrated_keys) == 2
    assert set(r2.migrated_keys.values()) == {e.stable_key for e in f2.events}


def test_windows_tzid_and_rrule_expansion() -> None:
    ics = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Exchange//EN
BEGIN:VEVENT
UID:rec-1@example.org
DTSTART;TZID="Eastern Standard Time":20261201T090000
DTEND;TZID="Eastern Standard Time":20261201T100000
RRULE:FREQ=WEEKLY;COUNT=3
SUMMARY:Weekly Standup
END:VEVENT
END:VCALENDAR
"""
    ref = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    res = parse_ics_text(ics, "work", "America/New_York", past_days=30, future_days=30, reference_now=ref)
    assert len(res.events) == 3
    assert res.events[0].start_iso == "2026-12-01T09:00:00-05:00"
    assert res.events[1].start_iso == "2026-12-08T09:00:00-05:00"
    assert res.events[2].start_iso == "2026-12-15T09:00:00-05:00"
