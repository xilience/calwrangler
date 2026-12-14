"""Source adapter for Google Calendar embed URLs and webpages containing Google Calendar iframes."""

from __future__ import annotations

import httpx

from calwrangler.config import SourceConfig
from calwrangler.resolvers import (
    discover_feeds_from_html,
    extract_google_embed_info,
    google_calendar_id_to_public_ics,
    is_google_embed_url,
)
from calwrangler.sources.base import FetchResult, SourceAdapter
from calwrangler.sources.ics import parse_ics_text


class GoogleEmbedSourceAdapter(SourceAdapter):
    """Resolves Google Calendar embed URLs or pages containing Google Calendar iframes to ICS feeds."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._client = http_client

    async def _get_text(self, url: str, headers: dict[str, str], timeout: int) -> str:
        if self._client is not None:
            resp = await self._client.get(url, headers=headers, timeout=timeout, follow_redirects=True)
            resp.raise_for_status()
            return resp.text
        async with httpx.AsyncClient(follow_redirects=True) as client:
            resp = await client.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp.text

    async def fetch(self, source: SourceConfig, fallback_timezone: str) -> FetchResult:
        headers = {"User-Agent": "CalWrangler/0.1 (+https://github.com/calwrangler)"}
        headers.update(source.headers)
        url = source.url.strip()

        ics_targets: list[tuple[str, str | None]] = []  # (ics_url, tz_hint)

        if is_google_embed_url(url):
            info = extract_google_embed_info(url)
            if not info.calendar_ids:
                raise ValueError(
                    f"Google Calendar embed URL has no 'src=' calendar ID parameters: {url}"
                )
            for cid in info.calendar_ids:
                ics_targets.append((google_calendar_id_to_public_ics(cid), info.timezone))
        else:
            # Fetch the webpage and discover embedded Google Calendar iframes (or ICS links)
            html = await self._get_text(url, headers, source.timeout_seconds)
            discovered = discover_feeds_from_html(html, url)
            if not discovered:
                raise ValueError(
                    f"No Google Calendar iframe or ICS feed links found on page: {url}"
                )
            for feed in discovered:
                ics_targets.append((feed.url, feed.timezone))

        combined = FetchResult()
        for ics_url, tz_hint in ics_targets:
            tz = source.timezone or tz_hint or fallback_timezone
            try:
                raw_ics = await self._get_text(ics_url, headers, source.timeout_seconds)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in (401, 403, 404):
                    raise ValueError(
                        f"Google Calendar feed returned HTTP {exc.response.status_code} for "
                        f"{ics_url}. Verify the calendar ID is complete and that the calendar "
                        f"is set to 'Make available to public' in Google Calendar settings."
                    ) from exc
                raise
            part = parse_ics_text(
                raw_text=raw_ics,
                source_id=source.id,
                fallback_timezone=tz,
                past_days=source.filters.past_days,
                future_days=source.filters.future_days,
            )
            combined.events.extend(part.events)
            combined.warnings.extend(part.warnings)
            if not combined.prodid and part.prodid:
                combined.prodid = part.prodid
            if not combined.calendar_name and part.calendar_name:
                combined.calendar_name = part.calendar_name

        return combined
