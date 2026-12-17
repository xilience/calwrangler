"""Universal change-summary notifications powered by Apprise (100+ services out of the box)."""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import apprise

from calwrangler import __version__
from calwrangler.config import AppConfig
from calwrangler.models import ChangeType, EventChange, SyncRunReport

logger = logging.getLogger(__name__)

_V1_FALLBACK_STATUS_CODES = ("204", "404", "405")


@dataclass(slots=True)
class NotificationTargetResult:
    """Delivery outcome for a single configured Apprise target URL."""

    url_redacted: str
    ok: bool
    detail: str = ""
    used_v1_fallback: bool = False
    warning: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url_redacted,
            "ok": self.ok,
            "detail": self.detail,
            "used_v1_fallback": self.used_v1_fallback,
            "warning": self.warning,
        }


@dataclass(slots=True)
class NotificationDeliveryReport:
    """Aggregated outcome across all notification URLs for a sync or test send."""

    attempted: bool
    ok: bool
    results: list[NotificationTargetResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "ok": self.ok,
            "results": [r.to_dict() for r in self.results],
            "errors": list(self.errors),
            "warnings": list(self.warnings),
        }


class _AppriseLogCapture(logging.Handler):
    """Thread-scoped log handler that captures Apprise warnings/errors during a notify() call."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._thread_id = threading.get_ident()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.thread != self._thread_id:
            return
        msg = record.getMessage().strip()
        if msg:
            self.messages.append(msg)


def _redact_url_fallback(raw_url: str) -> str:
    """Best-effort redaction when Apprise rejects a URL before privacy formatting is available."""
    try:
        parts = urlsplit(raw_url)
        if not parts.scheme:
            return "<invalid-url>"
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        netloc = f"***@{host}{port}" if (parts.username or parts.password) else f"{host}{port}"
        path = "/..." if parts.path and parts.path != "/" else ""
        return f"{parts.scheme}://{netloc}{path}"
    except Exception:
        return "<redacted-url>"


def _is_apprise_api_url_without_version(raw_url: str) -> bool:
    """Return True if raw_url targets an Apprise API server without an explicit ?version= param."""
    try:
        parts = urlsplit(raw_url)
    except Exception:
        return False
    if parts.scheme.lower() not in ("apprise", "apprises"):
        return False
    query_keys = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    return "version" not in query_keys


def _with_apprise_version(raw_url: str, version: str = "1") -> str:
    """Return raw_url with ?version=<version> appended while preserving existing query params."""
    parts = urlsplit(raw_url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "version"]
    pairs.append(("version", version))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))


def _has_tags_param(raw_url: str) -> bool:
    try:
        parts = urlsplit(raw_url)
    except Exception:
        return False
    return any(k.lower() in ("tag", "tags") for k, _ in parse_qsl(parts.query, keep_blank_values=True))


def _is_apprise_api_scheme(raw_url: str) -> bool:
    try:
        return urlsplit(raw_url).scheme.lower() in ("apprise", "apprises")
    except Exception:
        return False


def _run_apprise_notify(
    raw_url: str,
    *,
    title: str,
    body: str,
    notify_type: apprise.NotifyType,
) -> tuple[bool, str, list[str], bool]:
    """Execute one Apprise notify() attempt.

    Returns (ok, redacted_url, captured_log_messages, valid_url).
    """
    apobj = apprise.Apprise()
    if not apobj.add(raw_url):
        return False, _redact_url_fallback(raw_url), ["Invalid Apprise notification URL"], False

    redacted = apobj[0].url(privacy=True) if len(apobj) > 0 else _redact_url_fallback(raw_url)
    apprise_logger = logging.getLogger("apprise")
    handler = _AppriseLogCapture()
    apprise_logger.addHandler(handler)
    try:
        ok = bool(apobj.notify(title=title, body=body, notify_type=notify_type))
    finally:
        apprise_logger.removeHandler(handler)
    return ok, redacted, handler.messages, True


def _deliver_single_url(
    raw_url: str,
    *,
    title: str,
    body: str,
    notify_type: apprise.NotifyType,
) -> NotificationTargetResult:
    """Deliver to a single Apprise URL with automatic Apprise API v1 fallback on v2 204/404/405."""
    ok, redacted, msgs, valid = _run_apprise_notify(
        raw_url,
        title=title,
        body=body,
        notify_type=notify_type,
    )
    if not valid:
        logger.warning("Skipping invalid Apprise notification URL: %s", redacted)
        return NotificationTargetResult(
            url_redacted=redacted,
            ok=False,
            detail="Invalid Apprise notification URL",
        )

    if ok:
        return NotificationTargetResult(url_redacted=redacted, ok=True, detail="Delivered")

    joined = "; ".join(msgs)
    should_try_v1 = _is_apprise_api_url_without_version(raw_url) and any(
        code in joined for code in _V1_FALLBACK_STATUS_CODES
    )
    if should_try_v1:
        v1_url = _with_apprise_version(raw_url, "1")
        v1_ok, v1_redacted, v1_msgs, v1_valid = _run_apprise_notify(
            v1_url,
            title=title,
            body=body,
            notify_type=notify_type,
        )
        if v1_valid and v1_ok:
            warning_msg = (
                "Apprise API v2 request failed ("
                + (joined or "HTTP 204/404")
                + "); succeeded via v1 fallback. Add ?version=1 (or &version=1) to your Apprise API URL."
            )
            logger.warning("%s (%s)", warning_msg, v1_redacted)
            return NotificationTargetResult(
                url_redacted=v1_redacted,
                ok=True,
                detail="Delivered via Apprise API v1 fallback",
                used_v1_fallback=True,
                warning=warning_msg,
            )
        if v1_msgs:
            joined = "; ".join(v1_msgs)

    detail = joined or "Apprise reported delivery failure"
    if _is_apprise_api_scheme(raw_url) and "204" in detail:
        if _has_tags_param(raw_url):
            detail += (
                " (Hint: HTTP 204 usually means no routes matched the config key in the URL path "
                "or the ?tags=... value on your Apprise API server.)"
            )
        else:
            detail += (
                " (Hint: HTTP 204 usually means the config key in the URL path was not found or "
                "all configured routes require a ?tags=... filter on your Apprise API server.)"
            )

    logger.error("Apprise notification failed for %s: %s", redacted, detail)
    return NotificationTargetResult(url_redacted=redacted, ok=False, detail=detail)


def _resolve_active_urls(urls: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in urls:
        u = (raw or "").strip()
        if not u or u.startswith("${"):
            continue
        cleaned.append(u)
    return cleaned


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


def deliver_sync_notifications(
    report: SyncRunReport,
    config: AppConfig,
) -> NotificationDeliveryReport:
    """Dispatch Apprise notifications and return structured per-target delivery results."""
    ncfg = config.notifications
    if not ncfg.enabled:
        return NotificationDeliveryReport(attempted=False, ok=True)

    active_urls = _resolve_active_urls(ncfg.urls)
    if not active_urls:
        return NotificationDeliveryReport(attempted=False, ok=True)

    should_send = False
    if report.has_changes:
        should_send = True
    elif not ncfg.on_changes_only:
        should_send = True
    elif report.errors and ncfg.on_error:
        should_send = True

    if not should_send:
        return NotificationDeliveryReport(attempted=False, ok=True)

    title, body = format_sync_digest(report, config)
    notify_type = apprise.NotifyType.WARNING if report.errors else apprise.NotifyType.INFO

    results: list[NotificationTargetResult] = []
    errors: list[str] = []
    warnings: list[str] = []

    for url in active_urls:
        res = _deliver_single_url(url, title=title, body=body, notify_type=notify_type)
        results.append(res)
        if res.warning:
            warnings.append(f"{res.url_redacted}: {res.warning}")
        if not res.ok:
            errors.append(f"{res.url_redacted}: {res.detail}")

    return NotificationDeliveryReport(
        attempted=True,
        ok=len(errors) == 0,
        results=results,
        errors=errors,
        warnings=warnings,
    )


def send_sync_notifications(report: SyncRunReport, config: AppConfig) -> bool:
    """Dispatch Apprise notifications if configured and criteria are met (bool compatibility wrapper)."""
    delivery = deliver_sync_notifications(report, config)
    return delivery.ok if delivery.attempted else False


def send_test_notification(
    config: AppConfig,
    *,
    urls: list[str] | None = None,
    message: str | None = None,
) -> NotificationDeliveryReport:
    """Send a diagnostic test notification to configured (or ad-hoc) Apprise URLs."""
    raw_urls = urls if urls is not None else config.notifications.urls
    active_urls = _resolve_active_urls(raw_urls)
    if not active_urls:
        return NotificationDeliveryReport(
            attempted=False,
            ok=False,
            errors=[
                "No notification URLs configured. Add one or more Apprise URLs under "
                "notifications.urls (or set NOTIFY_APPRISE_URL in .env)."
            ],
        )

    prefix = config.notifications.title_prefix
    title = f"{prefix}: Test Notification"
    now_str = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    body = message.strip() if message and message.strip() else (
        f"Test notification from CalWrangler v{__version__} at {now_str}.\n"
        f"Configured: {len(config.destinations)} destination(s), {len(config.sources)} source(s)."
    )

    results: list[NotificationTargetResult] = []
    errors: list[str] = []
    warnings: list[str] = []

    for url in active_urls:
        res = _deliver_single_url(
            url,
            title=title,
            body=body,
            notify_type=apprise.NotifyType.INFO,
        )
        results.append(res)
        if res.warning:
            warnings.append(f"{res.url_redacted}: {res.warning}")
        if not res.ok:
            errors.append(f"{res.url_redacted}: {res.detail}")

    return NotificationDeliveryReport(
        attempted=True,
        ok=len(errors) == 0,
        results=results,
        errors=errors,
        warnings=warnings,
    )
