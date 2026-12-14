# Non-ICS & Custom Sources Guide

Not every organization publishes a clean `.ics` link. CalWrangler includes built-in adapters for the most common non-ICS calendar patterns.

---

## 1. Google Calendar Embed URLs & Webpages with Iframes (`type: google_embed`)

Many schools, churches, and towns embed a Google Calendar directly on their website using an `<iframe>` like:

```html
<iframe src="https://calendar.google.com/calendar/embed?src=abc123%40group.calendar.google.com&ctz=America%2FNew_York"></iframe>
```

CalWrangler accepts **either**:
- The `https://calendar.google.com/calendar/embed?...` URL directly (including embeds combining multiple `src=` calendars!), **OR**
- The regular webpage URL containing the `<iframe>`—CalWrangler automatically discovers all embedded Google Calendars and resolves them to their public ICS feeds.

You can test discovery ahead of time from the CLI or Web UI:

```bash
calwrangler discover "https://example.org/town-calendar"
```

Example config:

```yaml
- id: library_events
  name: Public Library
  destination: town
  type: google_embed
  url: https://calendar.google.com/calendar/embed?src=example123%40group.calendar.google.com&ctz=America%2FNew_York
  transforms:
    prefix: "[Library] "
```

> **Requirement:** The embedded Google Calendar must be set to **Public** by its owner. If it returns HTTP 401/404, verify the `src=` calendar ID wasn't truncated and that the calendar is publicly readable.

---

## 2. JSON API Calendars (`type: json`)

Many modern JavaScript calendar widgets (FullCalendar, municipal portals, recreation departments) actually fetch a clean JSON array in the background—open your browser's DevTools **Network → Fetch/XHR** tab to find the JSON URL! Once you have it, CalWrangler parses it directly with zero headless browser overhead:

```yaml
- id: rec_center
  name: Town Recreation Portal
  destination: town
  type: json
  url: https://example.org/api/v1/events?upcoming=true
  timezone: America/New_York
  json_mapping:
    events_path: data.items      # Dot-path to the array (omit if root is already a JSON list)
    summary: title
    start: startTime
    end: endTime
    location: venue.name
    description: notes
    uid: eventId
    all_day: isAllDay
    default_duration_minutes: 60
```

---

## 3. HTML & JavaScript-Rendered Web Calendars (`type: html`)

For sites that only render events as HTML elements (or require JavaScript to populate the DOM), use the `html` adapter with CSS selectors:

```yaml
- id: parish_schedule
  name: Parish Schedule
  destination: town
  type: html
  url: https://example.org/events
  timezone: America/New_York
  html_scraper:
    event_selector: ".event-card"
    summary_selector: ".event-title"
    start_selector: "time.event-start"
    date_attr: "datetime"        # Optional: read ISO date from an HTML attribute instead of text
    location_selector: ".event-location"
    description_selector: ".event-summary"
    use_browser: false           # Set true for JS-rendered widgets (requires Playwright / Dockerfile.browser)
    wait_for_selector: ".event-card"
    default_duration_minutes: 60
```

To enable `use_browser: true`:
- **Docker:** Use `Dockerfile.browser` in `docker-compose.yml`.
- **Local Python:** Run `pip install ".[browser]" && playwright install chromium`.
