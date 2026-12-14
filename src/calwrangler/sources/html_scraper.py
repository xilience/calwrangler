"""HTML and optional headless Playwright browser scraper adapter for non-ICS web calendars."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import httpx
from bs4 import BeautifulSoup
from dateutil import parser as dt_parser

from calwrangler.config import HtmlScraperConfig, SourceConfig
from calwrangler.models import CalendarEvent
from calwrangler.sources.base import FetchResult, SourceAdapter
from calwrangler.sources.ics import resolve_zoneinfo


async def _render_with_playwright(url: str, cfg: HtmlScraperConfig) -> str:
    """Render a JS-driven calendar page using Playwright (optional `[browser]` extra)."""
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise RuntimeError(
            "Headless browser scraping requires Playwright. Install with "
            "`pip install 'calwrangler[browser]' && playwright install chromium` "
            "or use the `calwrangler:browser` Docker image."
        ) from exc

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(url, wait_until="networkidle", timeout=cfg.timeout_seconds * 1000)
            if cfg.wait_for_selector:
                await page.wait_for_selector(
                    cfg.wait_for_selector, timeout=cfg.timeout_seconds * 1000
                )
            return await page.content()
        finally:
            await browser.close()


class HtmlScraperSourceAdapter(SourceAdapter):
    """Scrapes events from static HTML or JS-rendered pages via CSS selectors."""

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        self._client = http_client

    async def fetch(self, source: SourceConfig, fallback_timezone: str) -> FetchResult:
        if source.html_scraper is None:
            raise ValueError(f"Source '{source.id}' missing html_scraper configuration")
        cfg = source.html_scraper
        headers = {"User-Agent": "CalWrangler/0.1 (+https://github.com/calwrangler)"}
        headers.update(source.headers)

        if cfg.use_browser:
            html = await _render_with_playwright(source.url, cfg)
        elif self._client is not None:
            resp = await self._client.get(
                source.url, headers=headers, timeout=cfg.timeout_seconds, follow_redirects=True
            )
            resp.raise_for_status()
            html = resp.text
        else:
            async with httpx.AsyncClient(follow_redirects=True) as client:
                resp = await client.get(source.url, headers=headers, timeout=cfg.timeout_seconds)
                resp.raise_for_status()
                html = resp.text

        soup = BeautifulSoup(html, "html.parser")
        tz_name = source.timezone or fallback_timezone
        tz = resolve_zoneinfo(tz_name, tz_name)
        result = FetchResult(prodid="calwrangler-html")

        for node in soup.select(cfg.event_selector):
            summary_el = node.select_one(cfg.summary_selector)
            start_el = node.select_one(cfg.start_selector)
            if not summary_el or not start_el:
                continue

            summary = summary_el.get_text(" ", strip=True)
            start_text = (
                str(start_el.get(cfg.date_attr, "")).strip()
                if cfg.date_attr and start_el.get(cfg.date_attr)
                else start_el.get_text(" ", strip=True)
            )
            if not summary or not start_text:
                continue

            try:
                parsed_start = dt_parser.parse(start_text, fuzzy=True)
            except Exception:
                result.warnings.append(f"Could not parse date {start_text!r} for {summary!r}")
                continue

            is_all_day = ":" not in start_text and "T" not in start_text
            if is_all_day:
                start_val: datetime | date = parsed_start.date()
            else:
                start_val = (
                    parsed_start.replace(tzinfo=tz)
                    if parsed_start.tzinfo is None
                    else parsed_start.astimezone(tz)
                )

            end_val: datetime | date
            end_el = node.select_one(cfg.end_selector) if cfg.end_selector else None
            if end_el:
                end_text = (
                    str(end_el.get(cfg.date_attr, "")).strip()
                    if cfg.date_attr and end_el.get(cfg.date_attr)
                    else end_el.get_text(" ", strip=True)
                )
                try:
                    parsed_end = dt_parser.parse(end_text, fuzzy=True)
                    if is_all_day:
                        end_val = parsed_end.date()
                        if isinstance(start_val, date) and end_val <= start_val:
                            end_val = start_val + timedelta(days=1)
                    else:
                        end_val = (
                            parsed_end.replace(tzinfo=tz)
                            if parsed_end.tzinfo is None
                            else parsed_end.astimezone(tz)
                        )
                except Exception:
                    end_val = (
                        start_val + timedelta(days=1)
                        if is_all_day and isinstance(start_val, date)
                        else start_val + timedelta(minutes=cfg.default_duration_minutes)
                    )
            else:
                end_val = (
                    start_val + timedelta(days=1)
                    if is_all_day and isinstance(start_val, date)
                    else start_val + timedelta(minutes=cfg.default_duration_minutes)
                )

            loc_el = node.select_one(cfg.location_selector) if cfg.location_selector else None
            desc_el = node.select_one(cfg.description_selector) if cfg.description_selector else None

            result.events.append(
                CalendarEvent(
                    source_id=source.id,
                    summary=summary,
                    start=start_val,
                    end=end_val,
                    all_day=is_all_day,
                    location=loc_el.get_text(" ", strip=True) if loc_el else "",
                    description=desc_el.get_text("\n", strip=True) if desc_el else "",
                    timezone=tz_name,
                )
            )

        return result
