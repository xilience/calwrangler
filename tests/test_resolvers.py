"""Tests for URL normalization, Google Calendar embed parsing, and HTML iframe discovery."""

from __future__ import annotations

from calwrangler.resolvers import (
    discover_feeds_from_html,
    extract_google_embed_info,
    google_calendar_id_to_public_ics,
    is_google_embed_url,
    normalize_feed_url,
)


def test_webcal_normalization() -> None:
    assert normalize_feed_url("webcal://example.org/team.ics") == "https://example.org/team.ics"
    assert normalize_feed_url("webcals://example.org/team.ics") == "https://example.org/team.ics"
    assert normalize_feed_url("https://example.org/a.ics") == "https://example.org/a.ics"


def test_google_embed_url_multi_src_extraction() -> None:
    url = (
        "https://calendar.google.com/calendar/embed?"
        "src=cal1%40group.calendar.google.com&src=cal2%40group.calendar.google.com&ctz=America%2FNew_York"
    )
    assert is_google_embed_url(url) is True
    info = extract_google_embed_info(url)
    assert info.calendar_ids == [
        "cal1@group.calendar.google.com",
        "cal2@group.calendar.google.com",
    ]
    assert info.timezone == "America/New_York"
    assert (
        google_calendar_id_to_public_ics(info.calendar_ids[0])
        == "https://calendar.google.com/calendar/ical/cal1%40group.calendar.google.com/public/basic.ics"
    )


def test_html_page_discovers_google_iframe_and_ics_link() -> None:
    html = """
    <html><body>
      <iframe title="Town Events"
        src="https://calendar.google.com/calendar/embed?src=town123%40group.calendar.google.com&amp;ctz=America%2FNew_York">
      </iframe>
      <a href="/feeds/dpw.ics">Subscribe to DPW</a>
      <a href="webcal://sports.example.org/u12.ics">Soccer</a>
    </body></html>
    """
    feeds = discover_feeds_from_html(html, "https://mytown.example.org/calendar")
    assert len(feeds) == 3
    assert feeds[0].kind == "google_embed"
    assert feeds[0].calendar_id == "town123@group.calendar.google.com"
    assert feeds[1].url == "https://mytown.example.org/feeds/dpw.ics"
    assert feeds[2].url == "https://sports.example.org/u12.ics"
