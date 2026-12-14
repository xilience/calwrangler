"""Universal change-summary notifications powered by Apprise (100+ services out of the box)."""

from __future__ import annotations

import logging
from collections import defaultdict

import apprise

from calwrangler.config import AppConfig
from calwrangler.models import ChangeType, EventChange, SyncRunReport

logger = logging.getLogger(__name__)


def _format_when(start_iso: str) -> str:
    if len(start_iso) == 10:
        return start_iso
    return start_iso[:16].replace("T", " ")


def format_sync_digest(report: SyncRunReport, config: AppConfig) -> tuple[str, str]:
    """Render a concise, readable (title, body) digest grouped by destination."""
    prefix = config.notifications.title_prefix
    max_items = config.notifications.max_items_per_section

    if report.dry_run:
        prefix = f"{prefix} [DRY RUN]"

    summary_parts = []
    if report.total_added:
        summary_parts.append(f"+{report.total_added} added")
    if report.total_modified:
        summary_parts.append(f"~{report.total_modified} updated")
    if report.total_removed:
        summary_parts.append(f"-{report.total_removed} removed")
    if report.errors:
        summary_parts.append(f"{len(report.errors)} error(s)")

    summary_str = ", ".join(summary_parts) if summary_parts else "No changes"
    title = f"{prefix}: {summary_str}"

    lines: list[str] = []

    if report.errors:
        lines.append("ERRORS:")
        for err in report.errors[:max_items]:
            lines.append(f"  ! {err}")
        lines.append("")

    by_dest: dict[str, list[EventChange]] = defaultdict(list)
    for ch in report.changes:
        by_dest[ch.destination_id].append(ch)

    dest_names = {d.id: d.name for d in config.destinations}

    for dest_id, changes in by_dest.items():
        d_name = dest_names.get(dest_id, dest_id)
        lines.append(f"=== {d_name} ===")

        for ctype, label, symbol in (
            (ChangeType.ADDED, "Added", "+"),
            (ChangeType.MODIFIED, "Updated", "~"),
            (ChangeType.REMOVED, "Removed", "-"),
        ):
            subset = [c for c in changes if c.change_type == ctype]
            if not subset:
                continue
            lines.append(f"{label} ({len(subset)}):")
            for item in subset[:max_items]:
                lines.append(
                    f"  {symbol} [{_format_when(item.start_iso)}] {item.summary} ({item.source_id})"
                )
                if item.field_diffs:
                    for field_name, diff in item.field_diffs.items():
                        old_v = str(diff.get("old", ""))[:60]
                        new_v = str(diff.get("new", ""))[:60]
                        lines.append(f"      {field_name}: {old_v!r} -> {new_v!r}")
            if len(subset) > max_items:
                lines.append(f"  ... and {len(subset) - max_items} more")
        lines.append("")

    return title, "\n".join(lines).strip()


def send_sync_notifications(report: SyncRunReport, config: AppConfig) -> bool:
    """Dispatch Apprise notifications if configured and criteria are met."""
    ncfg = config.notifications
    if not ncfg.enabled or not ncfg.urls:
        return False

    should_send = False
    if report.has_changes:
        should_send = True
    elif not ncfg.on_changes_only:
        should_send = True
    elif report.errors and ncfg.on_error:
        should_send = True

    if not should_send:
        return False

    title, body = format_sync_digest(report, config)
    apobj = apprise.Apprise()
    added_any = False
    for url in ncfg.urls:
        if url and url.strip() and not url.strip().startswith("${"):
            if apobj.add(url.strip()):
                added_any = True
            else:
                logger.warning("Skipping invalid Apprise notification URL: %s", url)

    if not added_any:
        return False

    notify_type = apprise.NotifyType.WARNING if report.errors else apprise.NotifyType.INFO
    ok = apobj.notify(title=title, body=body, notify_type=notify_type)
    if not ok:
        logger.error("Apprise reported failure delivering sync digest notification")
    return bool(ok)
