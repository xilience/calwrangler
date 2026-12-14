"""Resilient ICS/iCalendar source adapter with malformed-feed repair and RRULE expansion."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import recurring_ical_events
from icalendar import Calendar

from calwrangler.config import SourceConfig
from calwrangler.models import CalendarEvent, ReminderSpec
from calwrangler.resolvers import normalize_feed_url
from calwrangler.sources.base import FetchResult, SourceAdapter

logger = logging.getLogger(__name__)

# Common Windows / legacy timezone identifiers emitted by Exchange, Outlook, and older CMS tools.
WINDOWS_TZ_MAP: dict[str, str] = {
    "Eastern Standard Time": "America/New_York",
    "US Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Mountain Standard Time": "America/Denver",
    "US Mountain Standard Time": "America/Phoenix",
    "Pacific Standard Time": "America/Los_Angeles",
    "Alaskan Standard Time": "America/Anchorage",
    "Hawaiian Standard Time": "Pacific/Honolulu",
    "Atlantic Standard Time": "America/Halifax",
    "GMT Standard Time": "Europe/London",
    "UTC": "UTC",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "Tokyo Standard Time": "Asia/Tokyo",
    "India Standard Time": "Asia/Kolkata",
    "China Standard Time": "Asia/Shanghai",
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
}


def resolve_zoneinfo(tz_name: str | None, fallback_tz: str) -> ZoneInfo:
    """Resolve an IANA or Windows timezone string safely, falling back to fallback_tz."""
    if tz_name:
        cleaned = tz_name.strip().strip('"').strip("'")
        mapped = WINDOWS_TZ_MAP.get(cleaned, cleaned)
        try:
            return ZoneInfo(mapped)
        except ZoneInfoNotFoundError:
            # Handle prefixes like "/freeassociation.sourceforge.net/America/New_York"
            for candidate in (mapped.split("/")[-2:],):
                if len(candidate) == 2:
                    guess = "/".join(candidate)
                    try:
                        return ZoneInfo(guess)
                    except ZoneInfoNotFoundError:
                        pass
            logger.debug("Unrecognized timezone %r; falling back to %s", tz_name, fallback_tz)
    return ZoneInfo(fallback_tz)


def _preprocess_raw_ics(raw_text: str) -> str:
    """Repair common syntax issues before handing to icalendar."""
    # Strip UTF-8 BOM
    if raw_text.startswith("\ufeff"):
        raw_text = raw_text[1:]
    # Normalize lone CR to CRLF
    raw_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    # Replace known Windows TZIDs inline so icalendar/recurring-ical-events resolve them cleanly
    for win_tz, iana_tz in WINDOWS_TZ_MAP.items():
        if f"TZID={win_tz}" in raw_text:
            raw_text = raw_text.replace(f"TZID={win_tz}", f"TZID={iana_tz}")
        if f'TZID="{win_tz}"' in raw_text:
            raw_text = raw_text.replace(f'TZID="{win_tz}"', f"TZID={iana_tz}")
    return raw_text.strip() + "\n"


def _extract_valarm_reminders(component: Any) -> list[ReminderSpec]:
    """Extract standard VALARM triggers from a VEVENT."""
    reminders: list[ReminderSpec] = []
    seen: set[tuple[str, int]] = set()
    for sub in component.subcomponents:
        if sub.name != "VALARM":
            continue
        trigger = sub.get("TRIGGER")
        if trigger is None:
            continue
        dt_val = getattr(trigger, "dt", None)
        if isinstance(dt_val, timedelta):
            minutes = max(0, int(round(-dt_val.total_seconds() / 60)))
            action = str(sub.get("ACTION", "DISPLAY")).upper()
            method = "email" if action == "EMAIL" else "popup"
            key = (method, minutes)
            if key not in seen and minutes <= 40320:
                seen.add(key)
                reminders.append(ReminderSpec(method=method, minutes=minutes))
    return reminders


def _normalize_dt(
    dt_val: datetime | date,
    tz_param: str | None,
    fallback_tz: str,
    target_tz: ZoneInfo,
) -> tuple[datetime | date, bool, bool]:
    """Normalize a date/datetime value.

    Returns (normalized_value, is_all_day, was_floating_repaired).
    """
    if isinstance(dt_val, date) and not isinstance(dt_val, datetime):
        return dt_val, True, False

    was_floating = False
    if dt_val.tzinfo is None:
        # Floating time (e.g. Thrillshare emits DTSTART:20261215T190000 with no TZID or Z)
        was_floating = True
        zi = resolve_zoneinfo(tz_param, fallback_tz)
        dt_val = dt_val.replace(tzinfo=zi)
    else:
        # Convert to target timezone for consistent representation (avoids pytz/zoneinfo mismatches)
        dt_val = dt_val.astimezone(target_tz)
    return dt_val, False, was_floating


def parse_ics_text(
    raw_text: str,
    source_id: str,
    fallback_timezone: str,
    past_days: int | None = 30,
    future_days: int | None = 365,
    reference_now: datetime | None = None,
) -> FetchResult:
    """Parse raw ICS text into normalized CalendarEvent objects with robust repair."""
    result = FetchResult()
    cleaned = _preprocess_raw_ics(raw_text)

    try:
        cal = Calendar.from_ical(cleaned)
    except Exception as exc:
        raise ValueError(f"Failed to parse ICS calendar for source '{source_id}': {exc}") from exc

    result.prodid = str(cal.get("PRODID", "")).strip()
    result.calendar_name = str(cal.get("X-WR-CALNAME", "")).strip()

    cal_tz_raw = cal.get("X-WR-TIMEZONE")
    cal_tz_str = str(cal_tz_raw).strip() if cal_tz_raw else None
    effective_tz_name = fallback_timezone
    if cal_tz_str:
        try:
            effective_tz_name = resolve_zoneinfo(cal_tz_str, fallback_timezone).key
        except Exception:
            effective_tz_name = fallback_timezone
    target_tz = resolve_zoneinfo(effective_tz_name, fallback_timezone)

    now = reference_now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    # Check if the calendar contains any recurrence rules; only run recurring-ical-events when needed
    # so non-recurring feeds preserve raw component properties with zero overhead.
    raw_vevents = [comp for comp in cal.walk() if comp.name == "VEVENT"]
    has_recurrence = any(
        comp.get("RRULE") is not None or comp.get("RDATE") is not None for comp in raw_vevents
    )

    if has_recurrence:
        win_start = (now - timedelta(days=past_days if past_days is not None else 365)).date()
        win_end = (now + timedelta(days=future_days if future_days is not None else 730)).date()
        try:
            components = recurring_ical_events.of(cal).between(win_start, win_end)
        except Exception as exc:
            result.warnings.append(
                f"Recurrence expansion encountered an issue ({exc}); falling back to raw VEVENTs"
            )
            components = raw_vevents
    else:
        components = raw_vevents

    floating_count = 0
    missing_dtend_count = 0

    for comp in components:
        dtstart_prop = comp.get("DTSTART")
        if dtstart_prop is None:
            result.warnings.append("Skipped VEVENT missing DTSTART")
            continue

        start_raw = dtstart_prop.dt
        raw_dtstart_repr = start_raw.isoformat() if isinstance(start_raw, (datetime, date)) else str(start_raw)
        start_tz_param = dtstart_prop.params.get("TZID") if hasattr(dtstart_prop, "params") else None
        start_val, is_all_day, was_floating = _normalize_dt(
            start_raw, start_tz_param, effective_tz_name, target_tz
        )
        if was_floating:
            floating_count += 1

        dtend_prop = comp.get("DTEND")
        duration_prop = comp.get("DURATION")
        raw_dtend_repr = ""
        dtend_repaired = False
        if dtend_prop is not None:
            end_raw = dtend_prop.dt
            raw_dtend_repr = end_raw.isoformat() if isinstance(end_raw, (datetime, date)) else str(end_raw)
            end_tz_param = dtend_prop.params.get("TZID") if hasattr(dtend_prop, "params") else None
            end_val, end_all_day, _ = _normalize_dt(
                end_raw, end_tz_param, effective_tz_name, target_tz
            )
            if is_all_day and isinstance(end_val, datetime):
                end_val = end_val.date()
            elif not is_all_day and end_all_day and isinstance(end_val, date):
                end_val = datetime.combine(end_val, time.min, tzinfo=target_tz)
        elif duration_prop is not None and isinstance(duration_prop.dt, timedelta):
            end_val = start_val + duration_prop.dt
            raw_dtend_repr = end_val.isoformat()
        else:
            missing_dtend_count += 1
            dtend_repaired = True
            raw_dtend_repr = "(missing)"
            if is_all_day and isinstance(start_val, date):
                end_val = start_val + timedelta(days=1)
            else:
                end_val = start_val + timedelta(hours=1)

        # Ensure valid end > start (Google Calendar rejects all-day events with start == end)
        if is_all_day and isinstance(start_val, date) and isinstance(end_val, date):
            if end_val <= start_val:
                end_val = start_val + timedelta(days=1)
                dtend_repaired = True
        elif isinstance(start_val, datetime) and isinstance(end_val, datetime):
            if end_val < start_val:
                end_val = start_val + timedelta(hours=1)
                dtend_repaired = True

        summary = str(comp.get("SUMMARY", "") or "")
        description = str(comp.get("DESCRIPTION", "") or "")
        location = str(comp.get("LOCATION", "") or "")
        url = str(comp.get("URL", "") or "")
        raw_uid = str(comp.get("UID", "") or "").strip()
        status_raw = str(comp.get("STATUS", "CONFIRMED") or "CONFIRMED").strip().lower()
        status = status_raw if status_raw in {"confirmed", "tentative", "cancelled"} else "confirmed"

        # If this is an expanded recurring instance, disambiguate native UID with its occurrence start
        if has_recurrence and raw_uid:
            start_token = start_val.isoformat()
            raw_uid = f"{raw_uid}__{start_token}"

        event = CalendarEvent(
            source_id=source_id,
            summary=summary,
            start=start_val,
            end=end_val,
            all_day=is_all_day,
            description=description,
            location=location,
            url=url,
            status=status,
            raw_uid=raw_uid,
            timezone=target_tz.key,
            reminders=_extract_valarm_reminders(comp),
            extra_meta={
                "prodid": result.prodid,
                "raw_dtstart": raw_dtstart_repr,
                "raw_dtend": raw_dtend_repr,
                "floating_repaired": was_floating,
                "dtend_repaired": dtend_repaired,
            },
        )
        result.events.append(event)

    if floating_count > 0:
        result.warnings.append(
            f"Repaired {floating_count} floating timestamp(s) using timezone '{target_tz.key}'"
        )
    if missing_dtend_count > 0:
        result.warnings.append(f"Synthesized missing DTEND on {missing_dtend_count} event(s)")

    return result


class IcsSourceAdapter(SourceAdapter):
    """Fetches an ICS or webcal:// URL over HTTP(S) and parses it with malformed-feed repair."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._client = http_client

    async def fetch(self, source: SourceConfig, fallback_timezone: str) -> FetchResult:
        url = normalize_feed_url(source.url)
        headers = {"User-Agent": "CalWrangler/0.1 (+https://github.com/calwrangler)"}
        headers.update(source.headers)

        if self._client is not None:
            resp = await self._client.get(
                url, headers=headers, timeout=source.timeout_seconds, follow_redirects=True
            )
            resp.raise_for_status()
            raw_text = resp.text
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get(url, headers=headers, timeout=source.timeout_seconds)
                resp.raise_for_status()
                raw_text = resp.text

        return parse_ics_text(
            raw_text=raw_text,
            source_id=source.id,
            fallback_timezone=fallback_timezone,
            past_days=source.filters.past_days,
            future_days=source.filters.future_days,
        )
