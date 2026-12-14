"""Declarative HTTP JSON API source adapter (covers JS calendars backed by JSON endpoints)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import httpx
from dateutil import parser as dt_parser

from calwrangler.config import JsonMappingConfig, SourceConfig
from calwrangler.models import CalendarEvent
from calwrangler.sources.base import FetchResult, SourceAdapter
from calwrangler.sources.ics import resolve_zoneinfo


def _get_dot_path(obj: Any, path: str | None) -> Any:
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def _parse_flexible_date(val: Any, tz_name: str, force_all_day: bool = False) -> tuple[datetime | date, bool]:
    tz = resolve_zoneinfo(tz_name, tz_name)
    if isinstance(val, (int, float)):
        # Unix epoch seconds (or ms if > 1e12)
        ts = val / 1000.0 if val > 1e12 else float(val)
        return datetime.fromtimestamp(ts, tz=tz), False
    text = str(val).strip()
    is_date_only = force_all_day or (len(text) == 10 and text[4] == "-" and text[7] == "-")
    parsed = dt_parser.parse(text)
    if is_date_only:
        return parsed.date(), True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    else:
        parsed = parsed.astimezone(tz)
    return parsed, False


class JsonApiSourceAdapter(SourceAdapter):
    """Fetches a JSON endpoint and maps fields into CalendarEvents using JsonMappingConfig."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._client = http_client

    async def fetch(self, source: SourceConfig, fallback_timezone: str) -> FetchResult:
        mapping: JsonMappingConfig = source.json_mapping or JsonMappingConfig()
        headers = {
            "User-Agent": "CalWrangler/0.1 (+https://github.com/calwrangler)",
            "Accept": "application/json",
        }
        headers.update(source.headers)

        if self._client is not None:
            resp = await self._client.get(
                source.url, headers=headers, timeout=source.timeout_seconds, follow_redirects=True
            )
            resp.raise_for_status()
            payload = resp.json()
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get(source.url, headers=headers, timeout=source.timeout_seconds)
                resp.raise_for_status()
                payload = resp.json()

        items = _get_dot_path(payload, mapping.events_path)
        if not isinstance(items, list):
            raise ValueError(
                f"Expected a JSON list at path {mapping.events_path!r} for source '{source.id}'"
            )

        result = FetchResult(prodid="calwrangler-json")
        tz_name = source.timezone or fallback_timezone

        for item in items:
            if not isinstance(item, dict):
                continue
            summary = str(_get_dot_path(item, mapping.summary) or "").strip()
            start_raw = _get_dot_path(item, mapping.start)
            if not summary or start_raw is None:
                continue

            force_all_day = bool(_get_dot_path(item, mapping.all_day)) if mapping.all_day else False
            start_val, is_all_day = _parse_flexible_date(start_raw, tz_name, force_all_day)

            end_raw = _get_dot_path(item, mapping.end) if mapping.end else None
            if end_raw is not None:
                end_val, _ = _parse_flexible_date(end_raw, tz_name, is_all_day)
                if is_all_day and isinstance(end_val, datetime):
                    end_val = end_val.date()
            elif is_all_day and isinstance(start_val, date):
                end_val = start_val + timedelta(days=1)
            else:
                end_val = start_val + timedelta(minutes=mapping.default_duration_minutes)

            if is_all_day and isinstance(start_val, date) and isinstance(end_val, date) and end_val <= start_val:
                end_val = start_val + timedelta(days=1)

            result.events.append(
                CalendarEvent(
                    source_id=source.id,
                    summary=summary,
                    start=start_val,
                    end=end_val,
                    all_day=is_all_day,
                    description=str(_get_dot_path(item, mapping.description) or ""),
                    location=str(_get_dot_path(item, mapping.location) or ""),
                    raw_uid=str(_get_dot_path(item, mapping.uid) or ""),
                    timezone=tz_name,
                )
            )

        return result
