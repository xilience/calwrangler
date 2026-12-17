# CalWrangler

[![CI](https://github.com/xilience/calwrangler/actions/workflows/ci.yml/badge.svg)](https://github.com/xilience/calwrangler/actions/workflows/ci.yml)
[![Docker](https://github.com/xilience/calwrangler/actions/workflows/docker.yml/badge.svg)](https://github.com/xilience/calwrangler/actions/workflows/docker.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Tame unruly external calendars into clean, categorized calendars you actually own.**

CalWrangler pulls events from messy external calendar feeds (`.ics`, `webcal://`, Google Calendar embeds/iframes, JSON APIs, and web pages), repairs broken formatting, filters out noise, transforms titles/notes/reminders per source, deduplicates reliably even when upstream feeds regenerate random `UID`s, pushes fast delta-only updates to **Google Calendar** (and clean `/feeds/<name>.ics` endpoints), and sends change digests to **100+ notification platforms** via Apprise.

---

## Table of Contents

- [Why CalWrangler Exists (The Problem)](#why-calwrangler-exists-the-problem)
- [Key Features](#key-features)
- [How It Works](#how-it-works)
- [Quick Start: Docker Compose (Recommended)](#quick-start-docker-compose-recommended)
- [Quick Start: Single Local Application (No Docker)](#quick-start-single-local-application-no-docker)
- [Connecting Google Calendar](#connecting-google-calendar)
- [Using the Web UI & Live Dry-Run Preview](#using-the-web-ui--live-dry-run-preview)
- [CLI Commands](#cli-commands)
- [Notifications (Email, Pushover, Discord, Apprise, etc.)](#notifications-email-pushover-discord-apprise-etc)
- [Deep-Dive Documentation](#deep-dive-documentation)
- [Troubleshooting & FAQ](#troubleshooting--faq)
- [License](#license)

---

## Why CalWrangler Exists (The Problem)

Managing a busy household means juggling dozens of external calendars—school districts, town DPW recycling zones, youth sports leagues, church classes, community events—while trying to keep family phones simple with just a few clean calendars (e.g., **Town**, **Sports**, **Family**).

Existing options break down quickly in the real world:

1. **Google Calendar's native "Subscribe by URL"** refreshes painfully slowly (**12–24+ hours**—useless for last-minute game rainouts), can't filter out events (like recycling pickups for other neighborhoods), can't rewrite noisy titles, and can't funnel 10 feeds into 1 shareable calendar.
2. **Google Apps Script tools (like `GAS-ICS-Sync`)** are clever workarounds, *until* you hit modern platforms:
   - **Random `UID` regeneration:** Many school and sports platforms (such as Thrillshare/Apptegy and Byga, built on Ruby's `icalendar` gem) omit persistent `UID`s, generating a brand-new random UUIDv4 for every event on **every single HTTP request**. Traditional sync scripts treat every event as brand new on every run, hitting Apps Script's **6-minute execution timeout** before cleanup runs—creating hundreds of duplicate events.
   - **Floating timestamps & malformed `VTIMEZONE`s:** Some feeds emit `DTSTART:20261215T190000` with no timezone or emit Windows timezone names (`Eastern Standard Time`), shifting events by 4–5 hours.
   - **Post-event title mutations:** Sports platforms append scores like `(W 2-0)` or `(D 0-0)` after games finish, tripping naive title-hash deduplicators into deleting and recreating events.
   - **Non-ICS sources:** Town/community calendars embedded in Google Calendar iframes, JSON endpoints, or HTML pages can't be ingested by simple ICS scripts.
   - **No per-source customization:** You can't easily set different reminders, notes, prefixes, or ignore lists per calendar—or send change alerts to Pushover/Discord/ntfy/Apprise.

**CalWrangler solves all of these in a single lightweight, self-hosted app.**

---

## Key Features

- **Category Funneling with Shared Destination Defaults:** Define shared `destination_defaults` plus per-destination settings (`label`, reminders, color, notes, timezone) and map sources by destination `id` **or** human-readable `label` (e.g., `destination: "Kids Sports"`), with per-source overrides cleanly cascading on top.
- **Survives Broken Feeds Automatically:**
  - **Volatile-UID Auto-Detection (`uid_strategy: auto`):** Automatically detects random-UID generators (like `icalendar-ruby`) and runtime UID churn, switching seamlessly to deterministic content fingerprinting without duplicating or deleting existing events.
  - **Score/Status-Aware Matching:** Strips configurable trailing suffixes like `(W 2-0)`, `(L 1-2)`, `(D 0-0)`, or `[POSTPONED]` when computing fingerprints so score updates edit the existing event in place.
  - **Malformed ICS Repair:** Repairs floating timestamps with a per-source fallback IANA timezone, translates Windows timezone names (`Eastern Standard Time` → `America/New_York`), synthesizes missing `DTEND`s, fixes zero-length all-day events, and expands `RRULE`/`EXDATE` recurring series cleanly.
- **Per-Source Filters & Transforms:**
  - `include` and `exclude` rules (substring or regex across title, description, or location)
  - Rolling date windows (`past_days` / `future_days`) so multi-year ongoing feeds stay tiny and fast
  - Title `prefix`, `suffix`, whitespace cleanup, and literal/regex `replace` rules
  - Per-source `prepend_notes` / `append_notes`, fallback `default_location`, Google Calendar `color_id`, and `visibility`
  - Per-source **default reminders** (with separate overrides for timed vs. all-day events!)
- **ICS + Non-ICS Sources:**
  - `ics`: Standard `.ics` and `webcal://` URLs
  - `google_embed`: Paste a Google Calendar embed URL (`calendar.google.com/calendar/embed?src=...`, even multi-calendar embeds) **or** a webpage containing a Google Calendar `<iframe>`—CalWrangler resolves the underlying calendar(s) automatically
  - `json`: Declarative dot-path mapping for web calendars backed by JSON APIs
  - `html`: CSS-selector scraper for static HTML pages (or JS-rendered widgets via optional Playwright browser support)
- **Fast Delta-Only Syncing:** Local SQLite (WAL) state tracks synced events and content hashes. Syncs finish in seconds and only call the Google Calendar API for actual additions, modifications, or removals.
- **YAML Config + Web UI (Zero Split-Brain):**
  - `config.yaml` is the single source of truth (GitOps/Ansible friendly, with optional read-only mode)
  - Built-in Web UI provides a live Dashboard, **Interactive Dry-Run Preview / Filter Tester**, comment-preserving YAML editor with schema validation & automatic `.bak` backups, and field-by-field Sync History
- **Built-In Verify Tool & ICS Inspector:**
  - **Color-Coded Verify (`/verify` & `calwrangler verify`):** Lists every event from every source → destination with **no color** when fields are identical and **inline red/green color-coded diffs** wherever titles, timestamps/timezones, locations, notes, or reminders change.
  - **ICS Inspector (`/ics` & `calwrangler inspect-ics`):** Browse parsed `VEVENT`s, `VALARM` reminders, RFC-5545 validation status, and download/review the raw generated `.ics` file for any destination (either currently synced state or live dry-run output).
- **Bonus Cleaned `.ics` Export:** Every destination can optionally publish a repaired, deduplicated, merged feed at `/feeds/<destination_id>.ics` (with optional `?token=...` protection) for Apple Calendar, Home Assistant, or other clients.
- **Universal Change Digests via Apprise:** Send grouped Added / Updated (with field diffs) / Removed summaries to Email (SMTP), Pushover, Discord, Slack, Telegram, ntfy, Gotify, Home Assistant, or an existing Apprise API server.

---

## How It Works

```text
  External Sources               CalWrangler (Single Process)              Destinations & Alerts
  ────────────────               ────────────────────────────              ─────────────────────
  • School ICS (floating TZ) ──┐   ┌───────────────────────┐               ┌──────────────────────┐
  • Sports webcal (random UID)─┼──▶│ Adapters & ICS Repair │               │ Google Calendar API  │
  • Google Calendar iframe ────┤   └──────────┬────────────┘           ┌──▶│ (Town / Sports / ..) │
  • JSON / HTML calendar ──────┘              ▼                        │   └──────────────────────┘
                                   ┌───────────────────────┐           │   ┌──────────────────────┐
                                   │ Filter & Transform    │           ├──▶│ Clean /feeds/*.ics   │
                                   │ (prefix/replace/notes)│           │   └──────────────────────┘
                                   └──────────┬────────────┘           │   ┌──────────────────────┐
                                              ▼                        └──▶│ Apprise Change Digest│
                                   ┌───────────────────────┐               │ (Email/Pushover/etc) │
                                   │ Smart Dedupe + SQLite │               └──────────────────────┘
                                   │ (delta-only diffing)  │
                                   └───────────────────────┘
```

---

## Quick Start: Docker Compose (Recommended)

Run CalWrangler as a single lightweight multi-arch container (`linux/amd64` & `linux/arm64`, `~120 MB`, zero external database required) using the prebuilt image from GitHub Container Registry (`ghcr.io/xilience/calwrangler:latest`).

### 1. Clone the repository and prepare files

```bash
git clone https://github.com/xilience/calwrangler.git
cd calwrangler

cp .env.example .env
cp config.example.yaml config.yaml
mkdir -p data secrets
```

### 2. Configure your calendars (or test in `ics_only` mode first)

Edit `config.yaml`:
- If you want to test immediately **without** setting up Google Calendar credentials yet, set `destination_defaults.type: ics_only`.
- When ready for Google Calendar, place your Service Account JSON at `./secrets/google-service-account.json` (see [Google Calendar Setup Guide](docs/google-calendar-setup.md)).

### 3. Start CalWrangler

```bash
docker compose pull
docker compose up -d
```

Open **`http://localhost:8080`** in your browser:
1. Open **Verify Diffs** or **ICS Inspector** to check every transformed event, reminder, and generated `.ics` file safely before syncing.
2. Click **Dry Run All** on the Dashboard to inspect what would be added without touching Google Calendar.
3. Click **Sync All Now**—and let the built-in scheduler keep everything updated automatically.

> **Need headless browser scraping (`use_browser: true`)?** Change the image in `docker-compose.yml` to `ghcr.io/xilience/calwrangler:browser` (includes Playwright + Chromium).

---

## Quick Start: Single Local Application (No Docker)

CalWrangler runs cleanly as a single standalone Python application (Python 3.11+) on Linux, macOS, or Windows—great for a Raspberry Pi, bare-metal server, or systemd service.

```bash
git clone https://github.com/xilience/calwrangler.git
cd calwrangler

python3 -m venv .venv
source .venv/bin/activate      # On Windows: .venv\Scripts\activate
pip install .                  # Optional JS browser scraping: pip install ".[browser]" && playwright install chromium

# Create a starter config.yaml
calwrangler init

# Validate your config
calwrangler validate --config config.yaml

# Option A: Start the Web UI + built-in periodic scheduler
calwrangler serve --config config.yaml --port 8080

# Option B: Run a one-shot sync (great for cron or systemd timers)
calwrangler sync --config config.yaml --dry-run
calwrangler sync --config config.yaml
```

---

## Connecting Google Calendar

CalWrangler supports **two** authentication methods—pick whichever fits your setup best:

| Method | Best For | Token Expiry | Setup Time |
| :--- | :--- | :--- | :--- |
| **Service Account** *(Recommended)* | Secondary/shared calendars (`Town`, `Sports`, `Family`) | **Never expires** | ~5 minutes |
| **OAuth 2.0 Web Login** | Syncing to your `primary` Google Calendar via the Web UI | Auto-refreshed in SQLite | ~5 minutes |

Follow the complete step-by-step walkthrough (with exact Google Cloud Console navigation and calendar sharing instructions) in **[docs/google-calendar-setup.md](docs/google-calendar-setup.md)**.

---

## Using the Web UI & Live Dry-Run Preview

The Web UI (default `http://localhost:8080`) has six focused views:

1. **Dashboard (`/`):** Shows all destinations (with tracked event counts, `/feeds/<id>.ics` links, and direct **Verify Diffs** / **Inspect ICS** buttons), per-source health badges (including a `volatile UID` badge when CalWrangler automatically catches random-UID feeds), one-click **Test Notification** / **Dry Run All** / **Sync All Now** / per-source **Sync**, last-sync error alerts (including notification delivery failures), and a live feed of recent changes.
2. **Verify Diffs (`/verify`):** Side-by-side Source → Destination verifier across all your configured calendars. Fields that remain unchanged appear in **plain neutral text (no color)**; any title prefix/replacement, repaired timezone, appended note, reminder override, or color change is highlighted inline (`red strikethrough` → `green`), alongside each event's live sync delta (`identical`, `+ new`, `~ modified`, `- removed`, `filtered`).
3. **ICS Inspector (`/ics`):** Inspect any destination's generated `.ics` file—either currently synced state or a live dry-run preview—with searchable parsed `VEVENT`s, `VALARM` reminders, RFC-5545 validation check, raw `.ics` source viewer, and one-click `.ics` download.
4. **Live Preview (`/preview`):** Paste *any* ad-hoc ICS URL, `webcal://` link, Google Calendar embed URL, or webpage URL, tweak filters/transforms, and test Before → After output without editing `config.yaml`. Also includes a **Discover Feeds on Webpage** scanner.
5. **Config YAML (`/config`):** Edit `config.yaml` directly in the browser with live Pydantic schema validation and automatic timestamped `.bak` backups on save. If you mount `config.yaml` read-only (`:ro`) or set `read_only_config: true`, this tab switches to safe read-only view.
6. **Sync History (`/history`):** Full audit trail of every sync run with field-by-field diffs (e.g., showing old vs. new title, start time, or location).

---

## CLI Commands

```bash
# Start Web UI + periodic scheduler
calwrangler serve --config config.yaml --host 0.0.0.0 --port 8080

# One-shot sync (supports --dry-run, --source, --destination, --no-notify)
calwrangler sync --config config.yaml --dry-run
calwrangler sync --config config.yaml --source school_district

# Verify all Source -> Destination events with color-coded inline diffs (no color when identical)
calwrangler verify --config config.yaml
calwrangler verify --config config.yaml --destination "Kids Sports" --only-diffs

# Inspect a destination's generated .ics file (parsed VEVENT table or raw output)
calwrangler inspect-ics "Town & School" --config config.yaml --live
calwrangler inspect-ics town --config config.yaml --live --raw --output town-preview.ics

# Test a single ad-hoc feed directly in the terminal
calwrangler preview "https://example.org/events.ics" --prefix "[School] " --exclude "Staff Only"

# Scan a webpage for Google Calendar iframes or .ics links
calwrangler discover "https://example.org/community-calendar"

# Validate config.yaml syntax and schema
calwrangler validate --config config.yaml

# Send a test notification (uses notifications.urls from config.yaml, or pass --url)
calwrangler notify test --config config.yaml
calwrangler notify test --url "apprise://apprise-host:8000/mykey?version=1&tags=calendar"
```

---

## Notifications (Email, Pushover, Discord, Apprise, etc.)

CalWrangler embeds the **[Apprise](https://github.com/caronc/apprise/wiki)** library directly, giving you 100+ notification platforms out of the box with zero extra containers. Add one or more Apprise URLs under `notifications.urls` in `config.yaml` (using `${ENV_VAR}` placeholders to keep secrets out of YAML):

```yaml
notifications:
  enabled: true
  on_changes_only: true
  on_error: true
  urls:
    # Option A: Direct service URLs (no separate Apprise server needed)
    - ${NOTIFY_PUSHOVER_URL}        # pover://user_key@app_token
    - ${NOTIFY_EMAIL_URL}           # mailto://user:app_password@gmail.com
    - ${NOTIFY_NTFY_URL}            # ntfy://ntfy.sh/my-family-calendars

    # Option B: Existing self-hosted Apprise API server (caronc/apprise)
    - ${NOTIFY_APPRISE_URL}         # apprise://apprise-host:8000/<config_key>?version=1&tags=<tag>
```

### Connecting to a Self-Hosted Apprise API Server (`caronc/apprise`)

If you already run a central [Apprise API](https://github.com/caronc/apprise-api) server, use `apprise://` (HTTP) or `apprises://` (HTTPS):

```text
apprise://<host>:<port>/<config_key>?version=1&tags=<tag>
```

- **`<config_key>` (URL path):** The **stateful configuration key** stored on your Apprise API server (the `<key>` in `/notify/<key>` or `/add/<key>`, e.g., `apprise`) — **not** a tag name.
- **`tags=<tag>` (optional query param):** Filters which tagged routes inside that config key receive the digest. Omit `tags` to deliver to untagged/default routes. Make sure the tag exists on your Apprise server; unmatched tags return HTTP `204` with no delivery.
- **`version=1` (query param):** Recommended for `caronc/apprise` API v1 servers. Python `apprise>=2.x` defaults to API v2 (`POST /notify` with an `X-Apprise-Config-ID` header), which v1 servers reject with `204`. If you omit `version=1`, CalWrangler automatically falls back to `version=1` and logs a warning suggesting you add it.

### Testing & Troubleshooting Notifications

Don't wait for a calendar change to verify your URL—test it immediately via the **Test Notification** button on the Web UI Dashboard / Config YAML page, or from the CLI:

```bash
calwrangler notify test --config config.yaml
# Or test an ad-hoc URL before saving it to config.yaml:
calwrangler notify test --url "apprise://apprise-host:8000/apprise?version=1&tags=calendar"
```

Any notification delivery failure during a sync run is recorded in the run's errors and surfaced on the Dashboard banner and `/history` page.

Sample notification digest:

```text
CalWrangler: +1 added, ~1 updated, -1 removed

=== Kids Sports ===
Added (1):
  + [2026-10-18 14:00] Soccer: U12 vs Oakridge (youth_soccer)
Updated (1):
  ~ [2026-10-11 16:00] Soccer: U12 at Riverside (W 2-0) (youth_soccer)
      summary: 'Soccer: U12 at Riverside' -> 'Soccer: U12 at Riverside (W 2-0)'
Removed (1):
  - [2026-10-15 18:00] Soccer: Rainout Practice (youth_soccer)
```

---

## Deep-Dive Documentation

- **[Google Calendar Setup Guide](docs/google-calendar-setup.md):** Step-by-step Service Account and OAuth 2.0 setup, plus how to find your Google Calendar ID.
- **[Configuration Reference](docs/configuration-reference.md):** Every YAML option for sources, filters, transforms, reminders, deduplication, destinations, and notifications.
- **[Non-ICS & Custom Sources Guide](docs/custom-sources.md):** Working with Google Calendar embeds/iframes, JSON APIs, and static or JS-rendered HTML calendars.

---

## Troubleshooting & FAQ

### Why did my old sync tool create duplicate events, and how does CalWrangler prevent it?
If an upstream ICS server regenerates random `UID`s on every HTTP fetch (common on Thrillshare, Byga, and other Ruby `icalendar` apps), CalWrangler's default `uid_strategy: auto` detects this automatically—both via known generator heuristics and runtime UID-churn detection—and keys events by a deterministic hash of `(source_id, start_time, normalized_title)`.

### What happens if I wipe the SQLite database? Will CalWrangler duplicate everything in Google Calendar?
No! Every event CalWrangler writes to Google Calendar is tagged with `extendedProperties.private.calwrangler_key`. If local state is lost, CalWrangler checks Google Calendar for an existing event with that key and adopts/updates it instead of inserting a duplicate.

### My source calendar uses floating timestamps and events appear 4–5 hours off.
Set `timezone: America/New_York` (or your IANA timezone) on the source or `settings.default_timezone`. CalWrangler attaches that timezone to any floating `DTSTART`/`DTEND` values automatically and logs a repair warning in the preview UI.

### A public Google Calendar embed link returned HTTP 401/404.
Verify that (1) the `src=` calendar ID wasn't truncated when copying, and (2) the calendar owner has checked **"Make available to public"** in Google Calendar settings.

---

## License

MIT License — see [LICENSE](LICENSE).
