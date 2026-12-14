"""Filtering and transformation pipeline for CalendarEvents."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from calwrangler.config import FilterRule, SourceConfig, TextReplaceRule, TransformConfig
from calwrangler.models import CalendarEvent, FilteredEventRecord, PreviewItem, ReminderSpec


@dataclass(slots=True)
class PipelineResult:
    kept: list[CalendarEvent] = field(default_factory=list)
    kept_pairs: list[tuple[CalendarEvent, CalendarEvent]] = field(default_factory=list)
    filtered: list[FilteredEventRecord] = field(default_factory=list)
    preview_items: list[PreviewItem] = field(default_factory=list)


def _rule_matches(event: CalendarEvent, rule: FilterRule) -> bool:
    flags = re.IGNORECASE if rule.ignore_case else 0
    for field_name in rule.fields:
        text = getattr(event, field_name, "") or ""
        if rule.regex:
            if re.search(rule.pattern, text, flags):
                return True
        else:
            if rule.ignore_case:
                if rule.pattern.lower() in text.lower():
                    return True
            elif rule.pattern in text:
                return True
    return False


def _apply_replace_rule(text: str, rule: TextReplaceRule) -> str:
    if not text:
        return text
    flags = re.IGNORECASE if rule.ignore_case else 0
    if rule.regex:
        return re.sub(rule.pattern, rule.replacement, text, flags=flags)
    if rule.ignore_case:
        return re.sub(re.escape(rule.pattern), rule.replacement, text, flags=re.IGNORECASE)
    return text.replace(rule.pattern, rule.replacement)


def _event_bounds_utc(event: CalendarEvent) -> tuple[datetime, datetime]:
    tz = ZoneInfo(event.timezone)
    if event.all_day:
        s_date = event.start.date() if isinstance(event.start, datetime) else event.start
        e_date = event.end.date() if isinstance(event.end, datetime) else event.end
        s_dt = datetime.combine(s_date, time.min, tzinfo=tz).astimezone(UTC)
        e_dt = datetime.combine(e_date, time.min, tzinfo=tz).astimezone(UTC)
        return s_dt, e_dt
    assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
    return event.start.astimezone(UTC), event.end.astimezone(UTC)


def run_pipeline(
    events: list[CalendarEvent],
    source: SourceConfig,
    reference_now: datetime | None = None,
    transforms_override: TransformConfig | None = None,
) -> PipelineResult:
    """Apply date windowing, include/exclude filters, and effective (destination + source) transforms."""
    now = reference_now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    out = PipelineResult()
    flt = source.filters
    xf = transforms_override if transforms_override is not None else source.transforms

    min_end_utc = now - timedelta(days=flt.past_days) if flt.past_days is not None else None
    max_start_utc = now + timedelta(days=flt.future_days) if flt.future_days is not None else None

    for raw_event in events:
        raw_summary = raw_event.summary
        start_utc, end_utc = _event_bounds_utc(raw_event)

        # 1. Date windowing
        if min_end_utc is not None and end_utc < min_end_utc:
            reason = f"Ended more than {flt.past_days} days ago"
            out.filtered.append(FilteredEventRecord(raw_summary, raw_event.start_iso, reason))
            out.preview_items.append(
                PreviewItem(
                    raw_summary=raw_summary,
                    transformed_summary=raw_summary,
                    start_iso=raw_event.start_iso,
                    end_iso=raw_event.end_iso,
                    all_day=raw_event.all_day,
                    location=raw_event.location,
                    raw_uid=raw_event.raw_uid,
                    stable_key="",
                    reminders=[],
                    status="filtered",
                    filter_reason=reason,
                )
            )
            continue

        if max_start_utc is not None and start_utc > max_start_utc:
            reason = f"Starts more than {flt.future_days} days in the future"
            out.filtered.append(FilteredEventRecord(raw_summary, raw_event.start_iso, reason))
            out.preview_items.append(
                PreviewItem(
                    raw_summary=raw_summary,
                    transformed_summary=raw_summary,
                    start_iso=raw_event.start_iso,
                    end_iso=raw_event.end_iso,
                    all_day=raw_event.all_day,
                    location=raw_event.location,
                    raw_uid=raw_event.raw_uid,
                    stable_key="",
                    reminders=[],
                    status="filtered",
                    filter_reason=reason,
                )
            )
            continue

        # 2. Include rules (if defined, must match at least one)
        if flt.include and not any(_rule_matches(raw_event, r) for r in flt.include):
            reason = "Did not match any include rule"
            out.filtered.append(FilteredEventRecord(raw_summary, raw_event.start_iso, reason))
            out.preview_items.append(
                PreviewItem(
                    raw_summary=raw_summary,
                    transformed_summary=raw_summary,
                    start_iso=raw_event.start_iso,
                    end_iso=raw_event.end_iso,
                    all_day=raw_event.all_day,
                    location=raw_event.location,
                    raw_uid=raw_event.raw_uid,
                    stable_key="",
                    reminders=[],
                    status="filtered",
                    filter_reason=reason,
                )
            )
            continue

        # 3. Exclude rules
        matched_exclude = next((r for r in flt.exclude if _rule_matches(raw_event, r)), None)
        if matched_exclude is not None:
            reason = f"Matched exclude rule: {matched_exclude.pattern!r}"
            out.filtered.append(FilteredEventRecord(raw_summary, raw_event.start_iso, reason))
            out.preview_items.append(
                PreviewItem(
                    raw_summary=raw_summary,
                    transformed_summary=raw_summary,
                    start_iso=raw_event.start_iso,
                    end_iso=raw_event.end_iso,
                    all_day=raw_event.all_day,
                    location=raw_event.location,
                    raw_uid=raw_event.raw_uid,
                    stable_key="",
                    reminders=[],
                    status="filtered",
                    filter_reason=reason,
                )
            )
            continue

        # 4. Copy & Transform
        ev = copy.deepcopy(raw_event)

        if xf.strip_whitespace:
            ev.summary = re.sub(r"\s+", " ", ev.summary).strip()
            ev.location = re.sub(r"\s+", " ", ev.location).strip()
            ev.description = ev.description.strip()

        for rep in xf.replace:
            for field_name in rep.fields:
                current = getattr(ev, field_name, "")
                setattr(ev, field_name, _apply_replace_rule(current, rep))

        if xf.strip_whitespace:
            ev.summary = re.sub(r"\s+", " ", ev.summary).strip()
            ev.location = re.sub(r"\s+", " ", ev.location).strip()

        if xf.prefix and not ev.summary.startswith(xf.prefix):
            ev.summary = f"{xf.prefix}{ev.summary}"
        if xf.suffix and not ev.summary.endswith(xf.suffix):
            ev.summary = f"{ev.summary}{xf.suffix}"

        if not ev.location and xf.default_location:
            ev.location = xf.default_location

        if xf.prepend_notes:
            ev.description = (
                f"{xf.prepend_notes}\n\n{ev.description}" if ev.description else xf.prepend_notes
            )
        if xf.append_notes:
            ev.description = (
                f"{ev.description}\n\n{xf.append_notes}" if ev.description else xf.append_notes
            )

        if xf.color_id is not None:
            ev.color_id = xf.color_id
        if xf.visibility is not None:
            ev.visibility = xf.visibility

        if ev.all_day and xf.all_day_reminders is not None:
            ev.reminders = [ReminderSpec(r.method, r.minutes) for r in xf.all_day_reminders]
        elif not ev.all_day and xf.reminders is not None:
            ev.reminders = [ReminderSpec(r.method, r.minutes) for r in xf.reminders]

        out.kept.append(ev)
        out.kept_pairs.append((raw_event, ev))
        out.preview_items.append(
            PreviewItem(
                raw_summary=raw_summary,
                transformed_summary=ev.summary,
                start_iso=ev.start_iso,
                end_iso=ev.end_iso,
                all_day=ev.all_day,
                location=ev.location,
                raw_uid=ev.raw_uid,
                stable_key=ev.stable_key,
                reminders=[r.to_dict() for r in ev.reminders],
                status="kept",
            )
        )

    return out
