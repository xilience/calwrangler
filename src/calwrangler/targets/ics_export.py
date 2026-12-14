"""Local ICS-only target and RFC-5545 cleaned .ics feed generator for any destination."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from icalendar import Alarm, Calendar, Event

from calwrangler.models import CalendarEvent
from calwrangler.state import SyncedEventRecord
from calwrangler.targets.base import CalendarTarget


class IcsOnlyTarget(CalendarTarget):
    """Virtual destination target that stores events only in SQLite for /feeds/<dest>.ics export."""

    def upsert_event(
        self,
        event: CalendarEvent,
        existing_external_id: str | None = None,
    ) -> str:
        return existing_external_id or f"ics:{event.stable_key}"

    def delete_event(self, external_event_id: str) -> None:
        return None


def build_destination_ics(
    destination_name: str,
    records: list[SyncedEventRecord],
    default_timezone: str = "America/New_York",
) -> bytes:
    """Render a clean, RFC-5545 compliant .ics feed from synced destination snapshots."""
    cal = Calendar()
    cal.add("prodid", "-//CalWrangler//Clean Aggregated Feed//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("method", "PUBLISH")
    cal.add("x-wr-calname", destination_name)
    cal.add("x-wr-timezone", default_timezone)
    cal.add("refresh-interval;value=duration", "PT15M")
    cal.add("x-published-ttl", "PT15M")

    now_utc = datetime.now(UTC)

    for rec in records:
        snap = rec.snapshot
        ev = Event()
        ev.add("uid", f"{rec.stable_key}@calwrangler")
        ev.add("dtstamp", now_utc)
        ev.add("summary", snap.get("summary", ""))

        if snap.get("description"):
            ev.add("description", snap["description"])
        if snap.get("location"):
            ev.add("location", snap["location"])

        status = (snap.get("status") or "confirmed").upper()
        ev.add("status", status if status in ("CONFIRMED", "TENTATIVE", "CANCELLED") else "CONFIRMED")

        all_day = bool(snap.get("all_day"))
        if all_day:
            s_d = date.fromisoformat(snap["start"][:10])
            e_d = date.fromisoformat(snap["end"][:10])
            ev.add("dtstart", s_d)
            ev.add("dtend", e_d)
        else:
            s_dt = datetime.fromisoformat(snap["start"])
            e_dt = datetime.fromisoformat(snap["end"])
            ev.add("dtstart", s_dt)
            ev.add("dtend", e_dt)

        for rem in snap.get("reminders") or []:
            alarm = Alarm()
            alarm.add("action", "EMAIL" if rem.get("method") == "email" else "DISPLAY")
            alarm.add("description", snap.get("summary", "Reminder"))
            alarm.add("trigger", timedelta(minutes=-int(rem.get("minutes", 30))))
            ev.add_component(alarm)

        cal.add_component(ev)

    return cal.to_ical()
