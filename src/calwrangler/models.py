"""Core normalized data models for CalWrangler."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Any


class ChangeType(StrEnum):
    ADDED = "added"
    MODIFIED = "modified"
    REMOVED = "removed"


@dataclass(slots=True)
class ReminderSpec:
    """A single notification reminder attached to an event."""

    method: str = "popup"  # "popup" or "email"
    minutes: int = 30

    def to_dict(self) -> dict[str, Any]:
        return {"method": self.method, "minutes": self.minutes}


@dataclass(slots=True)
class CalendarEvent:
    """Normalized internal representation of a single calendar event."""

    source_id: str
    summary: str
    start: datetime | date
    end: datetime | date
    all_day: bool = False
    description: str = ""
    location: str = ""
    url: str = ""
    status: str = "confirmed"  # confirmed, tentative, cancelled
    raw_uid: str = ""
    stable_key: str = ""
    timezone: str = "America/New_York"
    reminders: list[ReminderSpec] = field(default_factory=list)
    color_id: str | None = None
    visibility: str | None = None
    extra_meta: dict[str, Any] = field(default_factory=dict)

    @property
    def start_iso(self) -> str:
        if self.all_day:
            if isinstance(self.start, datetime):
                return self.start.date().isoformat()
            return self.start.isoformat()
        if isinstance(self.start, datetime):
            return self.start.isoformat()
        return self.start.isoformat()

    @property
    def end_iso(self) -> str:
        if self.all_day:
            if isinstance(self.end, datetime):
                return self.end.date().isoformat()
            return self.end.isoformat()
        if isinstance(self.end, datetime):
            return self.end.isoformat()
        return self.end.isoformat()

    def content_hash(self) -> str:
        """Deterministic SHA-256 of all user-visible event fields (excluding volatile UIDs/DTSTAMP)."""
        payload = {
            "summary": self.summary,
            "start": self.start_iso,
            "end": self.end_iso,
            "all_day": self.all_day,
            "description": self.description,
            "location": self.location,
            "status": self.status,
            "reminders": [r.to_dict() for r in self.reminders],
            "color_id": self.color_id,
            "visibility": self.visibility,
        }
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def snapshot_dict(self) -> dict[str, Any]:
        """Compact JSON-serializable snapshot used for diffing and audit history."""
        return {
            "summary": self.summary,
            "start": self.start_iso,
            "end": self.end_iso,
            "all_day": self.all_day,
            "location": self.location,
            "description": self.description,
            "status": self.status,
            "reminders": [r.to_dict() for r in self.reminders],
            "color_id": self.color_id,
        }


@dataclass(slots=True)
class FilteredEventRecord:
    """Record of an event that was excluded by a filter rule (for dry-run preview)."""

    summary: str
    start_iso: str
    reason: str


@dataclass(slots=True)
class PreviewItem:
    """Side-by-side before/after comparison for dry-run preview in CLI and Web UI."""

    raw_summary: str
    transformed_summary: str
    start_iso: str
    end_iso: str
    all_day: bool
    location: str
    raw_uid: str
    stable_key: str
    reminders: list[dict[str, Any]]
    status: str = "kept"  # "kept" or "filtered"
    filter_reason: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class EventChange:
    """Single tracked delta produced during a sync run."""

    destination_id: str
    source_id: str
    change_type: ChangeType
    stable_key: str
    summary: str
    start_iso: str
    end_iso: str
    field_diffs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "destination_id": self.destination_id,
            "source_id": self.source_id,
            "change_type": self.change_type.value,
            "stable_key": self.stable_key,
            "summary": self.summary,
            "start_iso": self.start_iso,
            "end_iso": self.end_iso,
            "field_diffs": self.field_diffs,
        }


@dataclass(slots=True)
class SourceSyncStats:
    """Per-source execution summary."""

    source_id: str
    destination_id: str
    fetched_count: int = 0
    filtered_count: int = 0
    kept_count: int = 0
    added: int = 0
    modified: int = 0
    removed: int = 0
    unchanged: int = 0
    volatile_uid_detected: bool = False
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    duration_ms: int = 0


@dataclass(slots=True)
class SyncRunReport:
    """Full summary of a single sync run across one or more destinations."""

    run_id: str
    started_at: str
    finished_at: str = ""
    dry_run: bool = False
    status: str = "success"  # success, partial, error
    source_stats: list[SourceSyncStats] = field(default_factory=list)
    changes: list[EventChange] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notification_attempted: bool = False
    notification_ok: bool = True
    notification_warnings: list[str] = field(default_factory=list)

    @property
    def total_added(self) -> int:
        return sum(1 for c in self.changes if c.change_type == ChangeType.ADDED)

    @property
    def total_modified(self) -> int:
        return sum(1 for c in self.changes if c.change_type == ChangeType.MODIFIED)

    @property
    def total_removed(self) -> int:
        return sum(1 for c in self.changes if c.change_type == ChangeType.REMOVED)

    @property
    def has_changes(self) -> bool:
        return len(self.changes) > 0
