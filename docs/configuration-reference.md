# Configuration Reference

CalWrangler uses a single YAML configuration file (`config.yaml`) validated by Pydantic v2. Any string value may reference environment variables using `${VAR_NAME}` or `${VAR_NAME:-default_value}` so secrets never need to live in YAML.

---

## Top-Level Structure

```yaml
version: 1
settings: { ... }
destination_defaults: { ... }
notifications: { ... }
destinations: [ ... ]
sources: [ ... ]
```

---

## `settings`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `default_timezone` | IANA string | `America/New_York` | Fallback timezone for floating timestamps and date windows |
| `sync_interval_minutes` | int (`1..1440`) | `30` | Periodic scheduler interval |
| `concurrency` | int (`1..16`) | `4` | Max sources fetched in parallel |
| `dry_run` | bool | `false` | Compute diffs without writing to targets or mutating state |
| `read_only_config` | bool | `false` | Disable edits in the Web UI (also enabled automatically if `config.yaml` is mounted `:ro`) |
| `database_path` | string | `./data/calwrangler.db` | SQLite WAL state & history file |
| `history_retention_runs` | int | `200` | Number of past sync runs kept in SQLite |
| `google_auth` | object | `{mode: service_account}` | Default Google Calendar credentials (`mode`, `service_account_file`, `oauth_client_id`, `oauth_client_secret`, `oauth_redirect_uri`) |

---

## `notifications`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `enabled` | bool | `true` | Master toggle for change digests |
| `on_changes_only` | bool | `true` | Suppress notifications when a sync has 0 changes and 0 errors |
| `on_error` | bool | `true` | Send notification when any source fails |
| `title_prefix` | string | `CalWrangler` | Prefix for notification subjects/titles |
| `max_items_per_section` | int | `25` | Truncate Added/Updated/Removed lists after N events |
| `urls` | list[string] | `[]` | One or more [Apprise URLs](https://github.com/caronc/apprise/wiki) |

> **Self-hosted Apprise API (`caronc/apprise`) syntax:** Use `apprise://<host>:<port>/<config_key>?version=1&tags=<tag>` (or `apprises://` for HTTPS). The path segment is the Apprise API **config key** (the `<key>` used with `/notify/<key>`), while `?tags=<tag>` filters routes inside that key. Include `version=1` for Apprise API v1 servers (CalWrangler also auto-falls back to `version=1` with a warning if omitted). Verify delivery anytime with `calwrangler notify test` or the Web UI **Test Notification** button.

---

## `destination_defaults`

One shared destination configuration inherited by every entry in `destinations` unless overridden:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `type` | `google_calendar` \| `ics_only` | `google_calendar` | Default destination backend |
| `publish_ics` | bool | `true` | Default `/feeds/<id>.ics` publishing toggle |
| `ics_feed_token` | string \| `null` | `null` | Default `?token=...` secret for `/feeds/<id>.ics` |
| `timezone` | IANA string \| `null` | `null` | Default destination timezone |
| `google_auth` | object \| `null` | `null` | Default Google auth block (falls back to `settings.google_auth`) |
| `defaults` | `TransformConfig` | `{}` | Event-level defaults (`reminders`, `all_day_reminders`, `color_id`, `prefix`, `append_notes`, etc.) inherited by all destinations and sources |

---

## `destinations`

Each entry defines a target calendar category. Settings cascade cleanly from **`destination_defaults` → `destinations[i]` → `sources[j]`**:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `id` | string | *(required)* | Unique slug (`a-z`, `0-9`, `-`, `_`) |
| `label` / `name` | string | `id` | Human-readable label (sources may reference either `id` or `label` case-insensitively; also used as `X-WR-CALNAME` in exported `.ics`) |
| `type` | `google_calendar` \| `ics_only` | *(inherited)* | Target backend override |
| `calendar_id` | string | `null` | Required when effective `type` is `google_calendar` |
| `google_auth` | object | *(inherited)* | Optional per-destination Google auth override |
| `publish_ics` | bool | *(inherited)* | Expose cleaned merged feed at `/feeds/<id>.ics` |
| `ics_feed_token` | string \| `null` | *(inherited)* | Optional query token required as `?token=...` on `/feeds/<id>.ics` |
| `timezone` | IANA string \| `null` | *(inherited)* | Optional destination timezone override |
| `defaults` | `TransformConfig` | `{}` | Per-destination default reminders, `color_id`, `prefix`, `append_notes`, `replace`, etc. inherited by every source targeting this destination |

---

## `sources`

Each entry defines an external calendar funneled into a destination:

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `id` | string | *(required)* | Unique source slug |
| `name` | string | *(required)* | Human-friendly name |
| `destination` | string | *(required)* | ID of a defined destination |
| `enabled` | bool | `true` | Set `false` to pause syncing without deleting config |
| `type` | `ics` \| `google_embed` \| `json` \| `html` | `ics` | Ingest adapter |
| `url` | string | *(required)* | Feed URL (`https://`, `http://`, `webcal://`, embed URL, or webpage) |
| `timezone` | IANA string | `null` | Fallback timezone for floating times |
| `headers` | dict | `{}` | Optional custom HTTP request headers |
| `timeout_seconds` | int (`5..180`) | `30` | HTTP fetch timeout |

### `sources[].filters`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `include` | list[FilterRule] | `[]` | If non-empty, **only** matching events are kept |
| `exclude` | list[FilterRule] | `[]` | Any matching event is skipped |
| `past_days` | int \| `null` | `30` | Skip events that ended more than N days ago (`null` = keep all) |
| `future_days` | int \| `null` | `365` | Skip events starting more than N days out (`null` = unlimited) |

Each `FilterRule` supports:
```yaml
- pattern: "Zone B"
  regex: false          # true for Python regular expressions
  ignore_case: true
  fields: [summary, description, location]
```

### `sources[].transforms`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `prefix` | string | `""` | Prepended to title (idempotent—won't double-apply) |
| `suffix` | string | `""` | Appended to title (idempotent) |
| `strip_whitespace` | bool | `true` | Collapses/trims excess whitespace on title & location |
| `replace` | list[ReplaceRule] | `[]` | Find/replace rules (`pattern`, `replacement`, `regex`, `ignore_case`, `fields`) |
| `prepend_notes` | string | `""` | Added before description |
| `append_notes` | string | `""` | Added after description |
| `default_location` | string | `""` | Used only when the source event leaves location blank |
| `color_id` | string \| `null` | `null` | Google Calendar color ID (`"1"`–`"11"`) |
| `visibility` | string \| `null` | `null` | `default`, `public`, `private`, or `confidential` |
| `reminders` | list[Reminder] \| `null` | `null` | Timed event reminder overrides (`{method: popup\|email, minutes: int}`) |
| `all_day_reminders` | list[Reminder] \| `null` | `null` | All-day event reminder overrides |

### `sources[].dedupe`

| Key | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `uid_strategy` | `auto` \| `fingerprint` \| `native_uid` | `auto` | How stable event identity is computed |
| `strip_title_patterns` | list[regex] | score & status tags | Regexes removed from title **only** during fingerprint calculation |
| `remove_missing` | bool | `true` | Delete previously synced events that disappeared from the feed |
| `remove_past_events` | bool | `false` | When `false`, past events remain on your calendar even after they age off the upstream feed |
