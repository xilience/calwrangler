"""Source-to-destination verification diff engine and built-in ICS file inspector."""

from __future__ import annotations

import asyncio
import difflib
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from icalendar import Calendar

from calwrangler.config import AppConfig, SourceConfig
from calwrangler.dedupe import assign_stable_keys
from calwrangler.engine import compute_field_diffs
from calwrangler.models import CalendarEvent, ReminderSpec
from calwrangler.pipeline import run_pipeline
from calwrangler.sources import get_source_adapter
from calwrangler.state import StateStore, SyncedEventRecord
from calwrangler.targets.ics_export import build_destination_ics

TOKEN_SPLIT_RE = re.compile(r"(\s+|[^\w\s])")


@dataclass(slots=True)
class DiffSegment:
    """Single token chunk of an inline diff: equal (no color), delete (red), insert (green)."""

    op: str  # "equal" | "delete" | "insert"
    text: str

    def to_dict(self) -> dict[str, str]:
        return {"op": self.op, "text": self.text}


@dataclass(slots=True)
class FieldComparison:
    """Comparison of a single field between raw source input and destination output."""

    field_name: str
    source_value: str
    dest_value: str
    changed: bool
    segments: list[DiffSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_name": self.field_name,
            "source_value": self.source_value,
            "dest_value": self.dest_value,
            "changed": self.changed,
            "segments": [s.to_dict() for s in self.segments],
        }


@dataclass(slots=True)
class VerifiedEventRow:
    """One source->destination event comparison row for the Verify UI & CLI."""

    destination_id: str
    destination_label: str
    source_id: str
    source_name: str
    stable_key: str
    start_iso: str
    end_iso: str
    all_day: bool
    status: str  # "kept" | "filtered" | "removed"
    sync_status: str  # "identical" | "new" | "modified" | "removed" | "filtered"
    filter_reason: str = ""
    has_transform_diffs: bool = False
    summary: FieldComparison | None = None
    time_field: FieldComparison | None = None
    location: FieldComparison | None = None
    description: FieldComparison | None = None
    reminders: FieldComparison | None = None
    meta: FieldComparison | None = None
    sync_field_diffs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "destination_id": self.destination_id,
            "destination_label": self.destination_label,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "stable_key": self.stable_key,
            "start_iso": self.start_iso,
            "end_iso": self.end_iso,
            "all_day": self.all_day,
            "status": self.status,
            "sync_status": self.sync_status,
            "filter_reason": self.filter_reason,
            "has_transform_diffs": self.has_transform_diffs,
            "summary": self.summary.to_dict() if self.summary else None,
            "time_field": self.time_field.to_dict() if self.time_field else None,
            "location": self.location.to_dict() if self.location else None,
            "description": self.description.to_dict() if self.description else None,
            "reminders": self.reminders.to_dict() if self.reminders else None,
            "meta": self.meta.to_dict() if self.meta else None,
            "sync_field_diffs": self.sync_field_diffs,
        }


@dataclass(slots=True)
class VerifySourceSummary:
    source_id: str
    source_name: str
    destination_id: str
    destination_label: str
    fetched: int = 0
    kept: int = 0
    filtered: int = 0
    with_transform_diffs: int = 0
    sync_new: int = 0
    sync_modified: int = 0
    sync_removed: int = 0
    sync_identical: int = 0
    volatile_uid_detected: bool = False
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    duration_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_id": self.source_id,
            "source_name": self.source_name,
            "destination_id": self.destination_id,
            "destination_label": self.destination_label,
            "fetched": self.fetched,
            "kept": self.kept,
            "filtered": self.filtered,
            "with_transform_diffs": self.with_transform_diffs,
            "sync_new": self.sync_new,
            "sync_modified": self.sync_modified,
            "sync_removed": self.sync_removed,
            "sync_identical": self.sync_identical,
            "volatile_uid_detected": self.volatile_uid_detected,
            "warnings": self.warnings,
            "error": self.error,
            "duration_ms": self.duration_ms,
        }


@dataclass(slots=True)
class VerifyReport:
    generated_at: str
    sources: list[VerifySourceSummary] = field(default_factory=list)
    rows: list[VerifiedEventRow] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at,
            "sources": [s.to_dict() for s in self.sources],
            "rows": [r.to_dict() for r in self.rows],
            "totals": {
                "events": len(self.rows),
                "kept": sum(1 for r in self.rows if r.status == "kept"),
                "filtered": sum(1 for r in self.rows if r.status == "filtered"),
                "removed": sum(1 for r in self.rows if r.status == "removed"),
                "with_transform_diffs": sum(1 for r in self.rows if r.has_transform_diffs),
                "identical_transform": sum(
                    1 for r in self.rows if r.status == "kept" and not r.has_transform_diffs
                ),
            },
        }


def build_diff_segments(old_text: str, new_text: str) -> tuple[bool, list[DiffSegment]]:
    """Build inline word/token diff segments. Returns (changed, segments)."""
    if old_text == new_text:
        return False, [DiffSegment("equal", new_text)] if new_text else []

    old_tokens = [t for t in TOKEN_SPLIT_RE.split(old_text) if t]
    new_tokens = [t for t in TOKEN_SPLIT_RE.split(new_text) if t]

    matcher = difflib.SequenceMatcher(a=old_tokens, b=new_tokens, autojunk=False)
    raw_segments: list[DiffSegment] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            raw_segments.append(DiffSegment("equal", "".join(old_tokens[i1:i2])))
        elif tag == "delete":
            raw_segments.append(DiffSegment("delete", "".join(old_tokens[i1:i2])))
        elif tag == "insert":
            raw_segments.append(DiffSegment("insert", "".join(new_tokens[j1:j2])))
        elif tag == "replace":
            raw_segments.append(DiffSegment("delete", "".join(old_tokens[i1:i2])))
            raw_segments.append(DiffSegment("insert", "".join(new_tokens[j1:j2])))

    # Merge adjacent segments of the same op for cleaner rendering
    merged: list[DiffSegment] = []
    for seg in raw_segments:
        if not seg.text:
            continue
        if merged and merged[-1].op == seg.op:
            merged[-1] = DiffSegment(seg.op, merged[-1].text + seg.text)
        else:
            merged.append(seg)
    return True, merged


def compare_field(field_name: str, old_val: str, new_val: str) -> FieldComparison:
    changed, segs = build_diff_segments(old_val, new_val)
    return FieldComparison(
        field_name=field_name,
        source_value=old_val,
        dest_value=new_val,
        changed=changed,
        segments=segs,
    )


def format_reminders(reminders: list[ReminderSpec]) -> str:
    if not reminders:
        return "none"
    parts = []
    for r in reminders:
        if r.minutes >= 1440 and r.minutes % 1440 == 0:
            dur = f"{r.minutes // 1440}d"
        elif r.minutes >= 60 and r.minutes % 60 == 0:
            dur = f"{r.minutes // 60}h"
        else:
            dur = f"{r.minutes}m"
        parts.append(f"{r.method} {dur}")
    return ", ".join(parts)


def _format_time_range(start_str: str, end_str: str, all_day: bool) -> str:
    if all_day:
        return f"{start_str[:10]} -> {end_str[:10]} (all-day)"
    return f"{start_str} -> {end_str}"


def _format_meta(ev: CalendarEvent) -> str:
    parts = []
    if ev.color_id:
        parts.append(f"color={ev.color_id}")
    if ev.visibility:
        parts.append(f"visibility={ev.visibility}")
    if ev.status and ev.status != "confirmed":
        parts.append(f"status={ev.status}")
    return ", ".join(parts)


async def run_verify(
    config: AppConfig,
    state: StateStore,
    *,
    destination_ids: list[str] | None = None,
    source_ids: list[str] | None = None,
    include_disabled: bool = False,
    http_client: httpx.AsyncClient | None = None,
    reference_now: datetime | None = None,
) -> VerifyReport:
    """Fetch sources live (read-only) and build a complete Source -> Destination comparison report."""
    now_utc = reference_now or datetime.now(UTC)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=UTC)

    selected = list(config.sources)
    if not include_disabled:
        selected = [s for s in selected if s.enabled]
    if destination_ids:
        wanted_d = set()
        for ref in destination_ids:
            try:
                wanted_d.add(config.get_destination(ref).id)
            except KeyError:
                wanted_d.add(ref)
        selected = [s for s in selected if s.destination in wanted_d]
    if source_ids:
        wanted_s = set(source_ids)
        selected = [s for s in selected if s.id in wanted_s]

    report = VerifyReport(generated_at=now_utc.isoformat())
    sem = asyncio.Semaphore(config.settings.concurrency)

    async def _verify_one(source: SourceConfig) -> tuple[VerifySourceSummary, list[VerifiedEventRow]]:
        async with sem:
            t0 = time.monotonic()
            dest = config.get_destination(source.destination)
            dest_label = dest.label or dest.name
            tz = config.effective_source_timezone(source)
            summary = VerifySourceSummary(
                source_id=source.id,
                source_name=source.name,
                destination_id=dest.id,
                destination_label=dest_label,
            )
            rows: list[VerifiedEventRow] = []

            try:
                adapter = get_source_adapter(source, http_client=http_client)
                fetch_res = await adapter.fetch(source, tz)
                summary.fetched = len(fetch_res.events)
                summary.warnings.extend(fetch_res.warnings)

                pipe_res = run_pipeline(
                    fetch_res.events,
                    source,
                    reference_now=now_utc,
                    transforms_override=config.effective_transforms(source),
                )
                summary.kept = len(pipe_res.kept)
                summary.filtered = len(pipe_res.filtered)

                existing = state.get_source_events(dest.id, source.id)
                existing_snaps = {k: rec.snapshot for k, rec in existing.items()}

                key_res = assign_stable_keys(
                    events=pipe_res.kept,
                    source_id=source.id,
                    dedupe=source.dedupe,
                    prodid=fetch_res.prodid,
                    previously_volatile=state.is_source_volatile(source.id),
                    existing_by_key=existing_snaps,
                )
                summary.volatile_uid_detected = key_res.volatile_uid_detected

                # Apply in-memory key migration so sync_status reflects true deltas
                effective_existing = dict(existing)
                for old_k, new_k in key_res.migrated_keys.items():
                    if old_k in effective_existing and new_k not in effective_existing:
                        rec = effective_existing.pop(old_k)
                        effective_existing[new_k] = rec

                seen_keys: set[str] = set()
                for raw_ev, xform_ev in pipe_res.kept_pairs:
                    seen_keys.add(xform_ev.stable_key)

                    raw_start = raw_ev.extra_meta.get("raw_dtstart") or raw_ev.start_iso
                    raw_end = raw_ev.extra_meta.get("raw_dtend") or raw_ev.end_iso
                    if raw_ev.extra_meta.get("floating_repaired") or raw_ev.extra_meta.get("dtend_repaired"):
                        src_time_str = _format_time_range(str(raw_start), str(raw_end), raw_ev.all_day)
                    else:
                        src_time_str = _format_time_range(raw_ev.start_iso, raw_ev.end_iso, raw_ev.all_day)
                    dst_time_str = _format_time_range(xform_ev.start_iso, xform_ev.end_iso, xform_ev.all_day)

                    f_summary = compare_field("summary", raw_ev.summary, xform_ev.summary)
                    f_time = compare_field("time", src_time_str, dst_time_str)
                    f_loc = compare_field("location", raw_ev.location, xform_ev.location)
                    f_desc = compare_field("description", raw_ev.description, xform_ev.description)
                    f_rem = compare_field(
                        "reminders",
                        format_reminders(raw_ev.reminders),
                        format_reminders(xform_ev.reminders),
                    )
                    f_meta = compare_field("meta", _format_meta(raw_ev), _format_meta(xform_ev))

                    has_xform_diffs = any(
                        fc.changed for fc in (f_summary, f_time, f_loc, f_desc, f_rem, f_meta)
                    )
                    if has_xform_diffs:
                        summary.with_transform_diffs += 1

                    # Compare against currently synced state
                    prev = effective_existing.get(xform_ev.stable_key)
                    sync_diffs: dict[str, dict[str, Any]] = {}
                    if prev is None:
                        sync_status = "new"
                        summary.sync_new += 1
                    elif prev.content_hash != xform_ev.content_hash():
                        sync_status = "modified"
                        sync_diffs = compute_field_diffs(prev.snapshot, xform_ev.snapshot_dict())
                        summary.sync_modified += 1
                    else:
                        sync_status = "identical"
                        summary.sync_identical += 1

                    rows.append(
                        VerifiedEventRow(
                            destination_id=dest.id,
                            destination_label=dest_label,
                            source_id=source.id,
                            source_name=source.name,
                            stable_key=xform_ev.stable_key,
                            start_iso=xform_ev.start_iso,
                            end_iso=xform_ev.end_iso,
                            all_day=xform_ev.all_day,
                            status="kept",
                            sync_status=sync_status,
                            has_transform_diffs=has_xform_diffs,
                            summary=f_summary,
                            time_field=f_time,
                            location=f_loc,
                            description=f_desc,
                            reminders=f_rem,
                            meta=f_meta,
                            sync_field_diffs=sync_diffs,
                        )
                    )

                # Filtered-out events
                for flt in pipe_res.filtered:
                    rows.append(
                        VerifiedEventRow(
                            destination_id=dest.id,
                            destination_label=dest_label,
                            source_id=source.id,
                            source_name=source.name,
                            stable_key="",
                            start_iso=flt.start_iso,
                            end_iso="",
                            all_day=len(flt.start_iso) == 10,
                            status="filtered",
                            sync_status="filtered",
                            filter_reason=flt.reason,
                            summary=compare_field("summary", flt.summary, flt.summary),
                        )
                    )

                # Removals currently in destination state but missing from source
                if source.dedupe.remove_missing:
                    for old_k, prev in effective_existing.items():
                        if old_k in seen_keys:
                            continue
                        summary.sync_removed += 1
                        old_sum = prev.snapshot.get("summary", "")
                        rows.append(
                            VerifiedEventRow(
                                destination_id=dest.id,
                                destination_label=dest_label,
                                source_id=source.id,
                                source_name=source.name,
                                stable_key=old_k,
                                start_iso=prev.start_iso,
                                end_iso=prev.end_iso,
                                all_day=bool(prev.snapshot.get("all_day")),
                                status="removed",
                                sync_status="removed",
                                summary=compare_field("summary", old_sum, ""),
                                location=compare_field("location", prev.snapshot.get("location", ""), ""),
                            )
                        )
            except Exception as exc:
                summary.error = str(exc)

            summary.duration_ms = int((time.monotonic() - t0) * 1000)
            return summary, rows

    results = await asyncio.gather(*(_verify_one(s) for s in selected))
    for src_sum, src_rows in results:
        report.sources.append(src_sum)
        report.rows.extend(src_rows)

    report.rows.sort(key=lambda r: (r.destination_id, r.start_iso, r.source_id))
    return report


async def inspect_destination_ics(
    config: AppConfig,
    state: StateStore,
    destination_ref: str,
    *,
    live: bool = False,
    http_client: httpx.AsyncClient | None = None,
    reference_now: datetime | None = None,
) -> dict[str, Any]:
    """Generate and inspect a destination's cleaned .ics file (from synced state or live dry-run)."""
    dest = config.get_destination(destination_ref)
    tz = dest.timezone or config.destination_defaults.timezone or config.settings.default_timezone
    warnings: list[str] = []

    if not live:
        records = state.get_destination_events(dest.id)
    else:
        # Build ephemeral SyncedEventRecords in memory by fetching all enabled sources for this destination
        now_utc = reference_now or datetime.now(UTC)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        dest_sources = [s for s in config.sources if s.enabled and s.destination == dest.id]
        records = []

        async def _build_live(source: SourceConfig) -> list[SyncedEventRecord]:
            adapter = get_source_adapter(source, http_client=http_client)
            src_tz = config.effective_source_timezone(source)
            fetch_res = await adapter.fetch(source, src_tz)
            warnings.extend(f"[{source.id}] {w}" for w in fetch_res.warnings)
            pipe_res = run_pipeline(
                fetch_res.events,
                source,
                reference_now=now_utc,
                transforms_override=config.effective_transforms(source),
            )
            assign_stable_keys(
                events=pipe_res.kept,
                source_id=source.id,
                dedupe=source.dedupe,
                prodid=fetch_res.prodid,
                previously_volatile=state.is_source_volatile(source.id),
            )
            out_recs: list[SyncedEventRecord] = []
            for ev in pipe_res.kept:
                out_recs.append(
                    SyncedEventRecord(
                        destination_id=dest.id,
                        source_id=source.id,
                        stable_key=ev.stable_key,
                        external_event_id=f"live:{ev.stable_key}",
                        content_hash=ev.content_hash(),
                        snapshot=ev.snapshot_dict(),
                        start_iso=ev.start_iso,
                        end_iso=ev.end_iso,
                        updated_at=now_utc.isoformat(),
                    )
                )
            return out_recs

        chunks = await asyncio.gather(*(_build_live(s) for s in dest_sources))
        for ch in chunks:
            records.extend(ch)
        records.sort(key=lambda r: r.start_iso)

    ics_bytes = build_destination_ics(dest.label or dest.name, records, default_timezone=tz)
    ics_text = ics_bytes.decode("utf-8", errors="replace")

    # Round-trip parse to verify RFC-5545 integrity
    valid_rfc = True
    parse_error = None
    parsed_events: list[dict[str, Any]] = []
    source_by_uid = {f"{r.stable_key}@calwrangler": r.source_id for r in records}

    try:
        cal = Calendar.from_ical(ics_bytes)
        for comp in cal.walk():
            if comp.name != "VEVENT":
                continue
            uid = str(comp.get("UID", ""))
            dtstart = comp.get("DTSTART")
            dtend = comp.get("DTEND")
            s_val = dtstart.dt if dtstart else None
            e_val = dtend.dt if dtend else None
            all_day = s_val is not None and not isinstance(s_val, datetime)
            alarms = []
            for sub in comp.subcomponents:
                if sub.name == "VALARM":
                    trig = sub.get("TRIGGER")
                    act = str(sub.get("ACTION", "DISPLAY")).lower()
                    if trig is not None and hasattr(trig, "dt"):
                        mins = max(0, int(round(-trig.dt.total_seconds() / 60)))
                        alarms.append({"method": "email" if act == "email" else "popup", "minutes": mins})
            parsed_events.append(
                {
                    "uid": uid,
                    "source_id": source_by_uid.get(uid, ""),
                    "summary": str(comp.get("SUMMARY", "")),
                    "start": s_val.isoformat() if s_val else "",
                    "end": e_val.isoformat() if e_val else "",
                    "all_day": all_day,
                    "location": str(comp.get("LOCATION", "")),
                    "description": str(comp.get("DESCRIPTION", "")),
                    "status": str(comp.get("STATUS", "CONFIRMED")).lower(),
                    "reminders": alarms,
                }
            )
    except Exception as exc:
        valid_rfc = False
        parse_error = str(exc)

    starts = [e["start"] for e in parsed_events if e["start"]]
    return {
        "destination_id": dest.id,
        "destination_name": dest.label or dest.name,
        "mode": "live" if live else "synced",
        "valid_rfc5545": valid_rfc,
        "parse_error": parse_error,
        "event_count": len(parsed_events),
        "size_bytes": len(ics_bytes),
        "date_min": min(starts)[:10] if starts else None,
        "date_max": max(starts)[:10] if starts else None,
        "warnings": warnings,
        "events": parsed_events,
        "ics_text": ics_text,
    }
