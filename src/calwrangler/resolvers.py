"""Smart URL normalization and calendar feed discovery (webcal, Google embeds, HTML iframes)."""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import parse_qs, quote, urljoin, urlparse

from bs4 import BeautifulSoup


@dataclass(slots=True)
class DiscoveredFeed:
    url: str
    kind: str  # "ics" or "google_embed"
    label: str = ""
    timezone: str | None = None
    calendar_id: str | None = None


@dataclass(slots=True)
class GoogleEmbedInfo:
    calendar_ids: list[str] = field(default_factory=list)
    timezone: str | None = None


def normalize_feed_url(url: str) -> str:
    """Normalize webcal:// and webcals:// schemes to https://."""
    stripped = url.strip()
    if stripped.lower().startswith("webcals://"):
        return "https://" + stripped[len("webcals://") :]
    if stripped.lower().startswith("webcal://"):
        return "https://" + stripped[len("webcal://") :]
    return stripped


def is_google_embed_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return (
        parsed.netloc.lower() in {"calendar.google.com", "www.google.com"}
        and "/calendar/" in parsed.path.lower()
        and "embed" in parsed.path.lower()
    )


def extract_google_embed_info(url: str) -> GoogleEmbedInfo:
    """Extract all `src` calendar IDs and optional `ctz` timezone from a Google Calendar embed URL."""
    parsed = urlparse(url.strip())
    qs = parse_qs(parsed.query)
    cal_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in qs.get("src", []):
        cid = raw_id.strip()
        if cid and cid not in seen:
            seen.add(cid)
            cal_ids.append(cid)
    ctz_list = qs.get("ctz", [])
    tz = ctz_list[0].strip() if ctz_list and ctz_list[0].strip() else None
    return GoogleEmbedInfo(calendar_ids=cal_ids, timezone=tz)


def google_calendar_id_to_public_ics(calendar_id: str) -> str:
    """Convert a Google Calendar ID into its public ICS feed URL."""
    encoded = quote(calendar_id.strip(), safe="")
    return f"https://calendar.google.com/calendar/ical/{encoded}/public/basic.ics"


def discover_feeds_from_html(html: str, base_url: str) -> list[DiscoveredFeed]:
    """Scan an HTML page for embedded Google Calendar iframes and direct ICS/webcal links."""
    soup = BeautifulSoup(html, "html.parser")
    found: list[DiscoveredFeed] = []
    seen_urls: set[str] = set()

    # 1. Google Calendar iframes
    for iframe in soup.find_all("iframe"):
        src = iframe.get("src")
        if not src or not isinstance(src, str):
            continue
        abs_src = urljoin(base_url, src.strip())
        if is_google_embed_url(abs_src):
            info = extract_google_embed_info(abs_src)
            for cid in info.calendar_ids:
                ics_url = google_calendar_id_to_public_ics(cid)
                if ics_url not in seen_urls:
                    seen_urls.add(ics_url)
                    found.append(
                        DiscoveredFeed(
                            url=ics_url,
                            kind="google_embed",
                            label=iframe.get("title") or cid,
                            timezone=info.timezone,
                            calendar_id=cid,
                        )
                    )

    # 2. Direct <link type="text/calendar"> or <a href="...ics / webcal://">
    for tag in soup.find_all(["link", "a"]):
        href = tag.get("href")
        if not href or not isinstance(href, str):
            continue
        raw_href = href.strip()
        lower = raw_href.lower()
        is_cal = (
            lower.startswith(("webcal://", "webcals://"))
            or lower.endswith(".ics")
            or ".ics?" in lower
            or "generate_ical" in lower
            or (tag.get("type") or "").lower() == "text/calendar"
        )
        if is_cal:
            abs_url = normalize_feed_url(urljoin(base_url, raw_href))
            if abs_url not in seen_urls:
                seen_urls.add(abs_url)
                label = tag.get_text(strip=True) or tag.get("title") or abs_url
                found.append(DiscoveredFeed(url=abs_url, kind="ics", label=label))

    return found
