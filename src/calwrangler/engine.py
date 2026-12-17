"""Core CalWrangler synchronization orchestrator and dry-run preview engine."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from calwrangler.config import AppConfig, DestinationConfig, SourceConfig
from calwrangler.dedupe import assign_stable_keys
from calwrangler.models import (
    ChangeType,
    EventChange,
    PreviewItem,
    SourceSyncStats,
    SyncRunReport,
)
from calwrangler.notifier import deliver_sync_notifications
from calwrangler.pipeline import run_pipeline
from calwrangler.sources import get_source_adapter
from calwrangler.state import StateStore, SyncedEventRecord
from calwrangler.targets import CalendarTarget, GoogleCalendarTarget, IcsOnlyTarget

logger = logging.getLogger(__name__)

DIFF_TRACKED_FIELDS = ("summary", "start", "end", "location", "description", "reminders", "status")


def compute_field_diffs(old_snap: dict[str, Any], new_snap: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Compute human-readable field-by-field differences between two event snapshots."""
    diffs: dict[str, dict[str, Any]] = {}
    for field_name in DIFF_TRACKED_FIELDS:
        old_val = old_snap.get(field_name)
        new_val = new_snap.get(field_name)
        if old_val != new_val:
            diffs[field_name] = {"old": old_val, "new": new_val}
    return diffs


def _record_is_past(rec: SyncedEventRecord, now_utc: datetime, tz_name: str) -> bool:
    tz = ZoneInfo(tz_name)
    end_iso = rec.end_iso
    if len(end_iso) == 10:
        end_d = date.fromisoformat(end_iso)
        end_dt = datetime(end_d.year, end_d.month, end_d.day, tzinfo=tz).astimezone(UTC)
        return end_dt < now_utc
    end_dt = datetime.fromisoformat(end_iso)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=tz)
    return end_dt.astimezone(UTC) < now_utc


class SyncEngine:
    """Orchestrates concurrent fetching, filtering, deduping, target syncing, and notifications."""

    def __init__(
        self,
        state_store: StateStore,
        target_factory: Callable[[DestinationConfig, AppConfig], CalendarTarget] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.state = state_store
        self._target_factory = target_factory
        self._http_client = http_client

    def _build_target(self, dest: DestinationConfig, config: AppConfig) -> CalendarTarget:
        if self._target_factory is not None:
            return self._target_factory(dest, config)
        if dest.type == "ics_only":
            return IcsOnlyTarget()
        if dest.type == "google_calendar":
            assert dest.calendar_id is not None
            return GoogleCalendarTarget(
                calendar_id=dest.calendar_id,
                auth_config=config.effective_google_auth(dest),
                state_store=self.state,
            )
        raise ValueError(f"Unsupported destination type: {dest.type!r}")

    async def preview_source(
        self,
        source: SourceConfig,
        fallback_timezone: str,
        reference_now: datetime | None = None,
        config: AppConfig | None = None,
    ) -> dict[str, Any]:
        """Fetch and run pipeline + dedupe preview on a single source without writing anything."""
        t0 = time.monotonic()
        adapter = get_source_adapter(source, http_client=self._http_client)
        fetch_res = await adapter.fetch(source, fallback_timezone)
        eff_transforms = config.effective_transforms(source) if config is not None else None
        pipe_res = run_pipeline(
            fetch_res.events,
            source,
            reference_now=reference_now,
            transforms_override=eff_transforms,
        )

        key_res = assign_stable_keys(
            events=pipe_res.kept,
            source_id=source.id,
            dedupe=source.dedupe,
            prodid=fetch_res.prodid,
            previously_volatile=self.state.is_source_volatile(source.id),
        )

        # Backfill stable_key onto kept preview items
        kept_iter = iter(pipe_res.kept)
        items: list[PreviewItem] = []
        for item in pipe_res.preview_items:
            if item.status == "kept":
                ev = next(kept_iter)
                item.stable_key = ev.stable_key
            items.append(item)

        duration_ms = int((time.monotonic() - t0) * 1000)
        return {
            "source_id": source.id,
            "prodid": fetch_res.prodid,
            "calendar_name": fetch_res.calendar_name,
            "fetched_count": len(fetch_res.events),
            "kept_count": len(pipe_res.kept),
            "filtered_count": len(pipe_res.filtered),
            "volatile_uid_detected": key_res.volatile_uid_detected,
            "warnings": fetch_res.warnings,
            "duration_ms": duration_ms,
            "items": items,
        }

    async def sync_all(
        self,
        config: AppConfig,
        *,
        source_ids: list[str] | None = None,
        destination_ids: list[str] | None = None,
        dry_run: bool | None = None,
        notify: bool = True,
        reference_now: datetime | None = None,
    ) -> SyncRunReport:
        """Run a full or targeted sync across enabled sources."""
        effective_dry_run = config.settings.dry_run if dry_run is None else dry_run
        now_utc = reference_now or datetime.now(UTC)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)

        report = SyncRunReport(
            run_id=uuid.uuid4().hex[:12],
            started_at=now_utc.isoformat(),
            dry_run=effective_dry_run,
        )

        selected_sources = [s for s in config.sources if s.enabled]
        if source_ids:
            wanted = set(source_ids)
            selected_sources = [s for s in selected_sources if s.id in wanted]
        if destination_ids:
            wanted_dest = set(destination_ids)
            selected_sources = [s for s in selected_sources if s.destination in wanted_dest]

        if not selected_sources:
            report.finished_at = datetime.now(UTC).isoformat()
            self.state.record_sync_run(report, retention=config.settings.history_retention_runs)
            return report

        # Cache target instances per destination for this run
        targets: dict[str, CalendarTarget] = {}
        sem = asyncio.Semaphore(config.settings.concurrency)

        async def _sync_one(source: SourceConfig) -> tuple[SourceSyncStats, list[EventChange]]:
            async with sem:
                return await self._sync_source(
                    source=source,
                    config=config,
                    targets=targets,
                    dry_run=effective_dry_run,
                    now_utc=now_utc,
                )

        results = await asyncio.gather(*(_sync_one(s) for s in selected_sources))
        source_error_count = 0
        for stats, changes in results:
            report.source_stats.append(stats)
            report.changes.extend(changes)
            if stats.error:
                source_error_count += 1
                report.errors.append(f"[{stats.source_id}] {stats.error}")

        if notify:
            try:
                delivery = await asyncio.to_thread(deliver_sync_notifications, report, config)
                report.notification_attempted = delivery.attempted
                report.notification_ok = delivery.ok
                report.notification_warnings.extend(delivery.warnings)
                for n_err in delivery.errors:
                    report.errors.append(f"[notifications] {n_err}")
            except Exception as exc:
                logger.exception("Notification delivery failed: %s", exc)
                report.notification_attempted = True
                report.notification_ok = False
                report.errors.append(f"[notifications] {exc}")

        if source_error_count == len(selected_sources):
            report.status = "error"
        elif report.errors:
            report.status = "partial"
        else:
            report.status = "success"

        report.finished_at = datetime.now(UTC).isoformat()
        self.state.record_sync_run(report, retention=config.settings.history_retention_runs)

        return report

    async def _sync_source(
        self,
        source: SourceConfig,
        config: AppConfig,
        targets: dict[str, CalendarTarget],
        dry_run: bool,
        now_utc: datetime,
    ) -> tuple[SourceSyncStats, list[EventChange]]:
        t0 = time.monotonic()
        dest = config.get_destination(source.destination)
        fallback_tz = config.effective_source_timezone(source)
        stats = SourceSyncStats(source_id=source.id, destination_id=dest.id)
        changes: list[EventChange] = []

        try:
            adapter = get_source_adapter(source, http_client=self._http_client)
            fetch_res = await adapter.fetch(source, fallback_tz)
            stats.fetched_count = len(fetch_res.events)
            stats.warnings.extend(fetch_res.warnings)

            pipe_res = run_pipeline(
                fetch_res.events,
                source,
                reference_now=now_utc,
                transforms_override=config.effective_transforms(source),
            )
            stats.filtered_count = len(pipe_res.filtered)
            stats.kept_count = len(pipe_res.kept)

            existing = self.state.get_source_events(dest.id, source.id)
            existing_snaps = {k: rec.snapshot for k, rec in existing.items()}

            key_res = assign_stable_keys(
                events=pipe_res.kept,
                source_id=source.id,
                dedupe=source.dedupe,
                prodid=fetch_res.prodid,
                previously_volatile=self.state.is_source_volatile(source.id),
                existing_by_key=existing_snaps,
            )
            stats.volatile_uid_detected = key_res.volatile_uid_detected

            if key_res.migrated_keys and not dry_run:
                self.state.migrate_event_keys(dest.id, source.id, key_res.migrated_keys)
                existing = self.state.get_source_events(dest.id, source.id)
            elif key_res.migrated_keys and dry_run:
                # Apply migration in-memory for accurate dry-run diffing
                for old_k, new_k in key_res.migrated_keys.items():
                    if old_k in existing and new_k not in existing:
                        rec = existing.pop(old_k)
                        rec.stable_key = new_k
                        existing[new_k] = rec

            # Resolve target only if we actually need to write (and not dry-run)
            target: CalendarTarget | None = None

            def _ensure_target() -> CalendarTarget:
                nonlocal target
                if target is None:
                    if dest.id not in targets:
                        targets[dest.id] = self._build_target(dest, config)
                    target = targets[dest.id]
                return target

            incoming_by_key = {ev.stable_key: ev for ev in pipe_res.kept}

            # 1. Additions & Modifications
            for key, ev in incoming_by_key.items():
                new_hash = ev.content_hash()
                new_snap = ev.snapshot_dict()
                prev = existing.get(key)

                if prev is None:
                    if not dry_run:
                        ext_id = await asyncio.to_thread(_ensure_target().upsert_event, ev, None)
                        self.state.upsert_synced_event(
                            destination_id=dest.id,
                            source_id=source.id,
                            stable_key=key,
                            external_event_id=ext_id,
                            content_hash=new_hash,
                            snapshot=new_snap,
                            start_iso=ev.start_iso,
                            end_iso=ev.end_iso,
                        )
                    stats.added += 1
                    changes.append(
                        EventChange(
                            destination_id=dest.id,
                            source_id=source.id,
                            change_type=ChangeType.ADDED,
                            stable_key=key,
                            summary=ev.summary,
                            start_iso=ev.start_iso,
                            end_iso=ev.end_iso,
                        )
                    )
                elif prev.content_hash != new_hash:
                    diffs = compute_field_diffs(prev.snapshot, new_snap)
                    if not dry_run:
                        ext_id = await asyncio.to_thread(
                            _ensure_target().upsert_event, ev, prev.external_event_id
                        )
                        self.state.upsert_synced_event(
                            destination_id=dest.id,
                            source_id=source.id,
                            stable_key=key,
                            external_event_id=ext_id,
                            content_hash=new_hash,
                            snapshot=new_snap,
                            start_iso=ev.start_iso,
                            end_iso=ev.end_iso,
                        )
                    stats.modified += 1
                    changes.append(
                        EventChange(
                            destination_id=dest.id,
                            source_id=source.id,
                            change_type=ChangeType.MODIFIED,
                            stable_key=key,
                            summary=ev.summary,
                            start_iso=ev.start_iso,
                            end_iso=ev.end_iso,
                            field_diffs=diffs,
                        )
                    )
                else:
                    stats.unchanged += 1

            # 2. Removals (only if source fetch succeeded and remove_missing=True)
            if source.dedupe.remove_missing:
                for old_key, prev in existing.items():
                    if old_key in incoming_by_key:
                        continue
                    if not source.dedupe.remove_past_events and _record_is_past(
                        prev, now_utc, fallback_tz
                    ):
                        continue
                    if not dry_run:
                        await asyncio.to_thread(
                            _ensure_target().delete_event, prev.external_event_id
                        )
                        self.state.delete_synced_event(dest.id, source.id, old_key)
                    stats.removed += 1
                    changes.append(
                        EventChange(
                            destination_id=dest.id,
                            source_id=source.id,
                            change_type=ChangeType.REMOVED,
                            stable_key=old_key,
                            summary=prev.snapshot.get("summary", ""),
                            start_iso=prev.start_iso,
                            end_iso=prev.end_iso,
                        )
                    )

            stats.duration_ms = int((time.monotonic() - t0) * 1000)
            if not dry_run:
                self.state.update_source_status(
                    source.id,
                    volatile_uid=key_res.volatile_uid_detected,
                    status="ok",
                    error=None,
                    fetched=stats.fetched_count,
                    kept=stats.kept_count,
                    duration_ms=stats.duration_ms,
                )
        except Exception as exc:
            stats.duration_ms = int((time.monotonic() - t0) * 1000)
            stats.error = str(exc)
            logger.exception("Failed syncing source '%s': %s", source.id, exc)
            if not dry_run:
                self.state.update_source_status(
                    source.id,
                    status="error",
                    error=stats.error,
                    fetched=stats.fetched_count,
                    kept=stats.kept_count,
                    duration_ms=stats.duration_ms,
                )

        return stats, changes
