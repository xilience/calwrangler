"""Pydantic v2 configuration schema + comment-preserving YAML persistence."""

from __future__ import annotations

import os
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator
from ruamel.yaml import YAML

ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


def resolve_env_vars(value: Any) -> Any:
    """Recursively expand ${VAR} and ${VAR:-default} placeholders in loaded YAML data."""
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2)
            env_val = os.environ.get(var_name)
            if env_val is not None:
                return env_val
            if default is not None:
                return default
            return match.group(0)

        return ENV_VAR_PATTERN.sub(_repl, value)
    if isinstance(value, list):
        return [resolve_env_vars(v) for v in value]
    if isinstance(value, dict):
        return {k: resolve_env_vars(v) for k, v in value.items()}
    return value


class ReminderConfig(BaseModel):
    method: Literal["popup", "email"] = "popup"
    minutes: Annotated[int, Field(ge=0, le=40320)] = 30


class TextReplaceRule(BaseModel):
    pattern: str = Field(..., description="Literal substring or regex pattern to match")
    replacement: str = Field(default="", description="Replacement string")
    regex: bool = Field(default=False, description="Treat pattern as a Python regular expression")
    ignore_case: bool = Field(default=False, description="Case-insensitive matching")
    fields: list[Literal["summary", "description", "location"]] = Field(
        default_factory=lambda: ["summary"]
    )


class FilterRule(BaseModel):
    pattern: str = Field(..., description="Substring or regex pattern to match")
    regex: bool = False
    ignore_case: bool = True
    fields: list[Literal["summary", "description", "location"]] = Field(
        default_factory=lambda: ["summary", "description", "location"]
    )


class TransformConfig(BaseModel):
    prefix: str = Field(default="", description="Prefix added to event titles (idempotent)")
    suffix: str = Field(default="", description="Suffix added to event titles (idempotent)")
    strip_whitespace: bool = Field(
        default=True, description="Collapse/trim trailing and leading whitespace on titles/locations"
    )
    replace: list[TextReplaceRule] = Field(default_factory=list)
    append_notes: str = Field(
        default="", description="Text appended to the description of every event from this source"
    )
    prepend_notes: str = Field(
        default="", description="Text prepended to the description of every event from this source"
    )
    default_location: str = Field(
        default="", description="Fallback location if the source event leaves location empty"
    )
    color_id: str | None = Field(
        default=None, description="Optional Google Calendar event colorId ('1'..'11')"
    )
    visibility: Literal["default", "public", "private", "confidential"] | None = None
    reminders: list[ReminderConfig] | None = Field(
        default=None,
        description="Per-source reminder overrides for timed events (empty list disables reminders)",
    )
    all_day_reminders: list[ReminderConfig] | None = Field(
        default=None,
        description="Per-source reminder overrides for all-day events",
    )


class FilterConfig(BaseModel):
    include: list[FilterRule] = Field(
        default_factory=list,
        description="If non-empty, ONLY events matching at least one include rule are kept",
    )
    exclude: list[FilterRule] = Field(
        default_factory=list,
        description="Events matching any exclude rule are skipped",
    )
    past_days: int | None = Field(
        default=30,
        ge=0,
        description="Ignore events that ended more than N days ago (null = keep all past events)",
    )
    future_days: int | None = Field(
        default=365,
        ge=1,
        description="Ignore events starting more than N days in the future (null = unlimited)",
    )


class DedupeConfig(BaseModel):
    uid_strategy: Literal["auto", "native_uid", "fingerprint"] = Field(
        default="auto",
        description=(
            "'auto' uses native UID when stable and automatically switches to deterministic "
            "fingerprinting if volatile/random UIDs (like icalendar-ruby) are detected; "
            "'fingerprint' always hashes (source_id, start, normalized_title); "
            "'native_uid' always trusts the feed UID."
        ),
    )
    strip_title_patterns: list[str] = Field(
        default_factory=lambda: [
            r"\s*\([WLDT]\s+\d+\s*[-–]\s*\d+\)\s*$",  # Sports scores e.g. "(W 2-0)", "(D 0-0)"
            r"\s*\[(CANCELLED|POSTPONED|RESCHEDULED|UPDATED)\]\s*",
        ],
        description=(
            "Regex patterns stripped from the title ONLY when computing a fingerprint key so "
            "minor updates like posted game scores update the existing event instead of duplicating it."
        ),
    )
    remove_missing: bool = Field(
        default=True,
        description="Remove previously synced events that no longer appear in the source feed",
    )
    remove_past_events: bool = Field(
        default=False,
        description="When false, events that already occurred are left intact even when they drop off the feed",
    )


class JsonMappingConfig(BaseModel):
    events_path: str = Field(
        default="",
        description="Dot-separated path to the list of events in the JSON response (empty = root list)",
    )
    summary: str = "title"
    start: str = "start"
    end: str | None = "end"
    description: str | None = "description"
    location: str | None = "location"
    uid: str | None = "id"
    all_day: str | None = None
    default_duration_minutes: int = 60


class HtmlScraperConfig(BaseModel):
    event_selector: str = Field(..., description="CSS selector for each event container element")
    summary_selector: str
    start_selector: str
    end_selector: str | None = None
    location_selector: str | None = None
    description_selector: str | None = None
    date_attr: str | None = Field(
        default=None, description="Optional HTML attribute (e.g. 'datetime') to read start/end from"
    )
    use_browser: bool = Field(
        default=False,
        description="Render page with headless Playwright Chromium before scraping (requires [browser] extra)",
    )
    wait_for_selector: str | None = None
    timeout_seconds: int = 30
    default_duration_minutes: int = 60


class SourceConfig(BaseModel):
    id: str = Field(..., pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    name: str
    destination: str = Field(
        ...,
        description="Destination ID or label (matches a destination's 'id', 'label', or 'name')",
    )
    enabled: bool = True
    type: Literal["ics", "google_embed", "json", "html"] = "ics"
    url: str = Field(..., description="ICS/webcal URL, Google Calendar embed URL, page URL, or JSON endpoint")
    timezone: str | None = Field(
        default=None,
        description="Fallback IANA timezone for floating/naive timestamps (defaults to settings.default_timezone)",
    )
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_seconds: int = Field(default=30, ge=5, le=180)
    filters: FilterConfig = Field(default_factory=FilterConfig)
    transforms: TransformConfig = Field(default_factory=TransformConfig)
    dedupe: DedupeConfig = Field(default_factory=DedupeConfig)
    json_mapping: JsonMappingConfig | None = None
    html_scraper: HtmlScraperConfig | None = None

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {v!r}") from exc
        return v

    @model_validator(mode="after")
    def _validate_adapter_config(self) -> SourceConfig:
        if self.type == "json" and self.json_mapping is None:
            self.json_mapping = JsonMappingConfig()
        if self.type == "html" and self.html_scraper is None:
            raise ValueError("Source with type='html' requires an 'html_scraper' configuration block")
        return self


class GoogleAuthConfig(BaseModel):
    mode: Literal["service_account", "oauth"] = "service_account"
    service_account_file: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    oauth_redirect_uri: str = "http://localhost:8080/auth/google/callback"


class DestinationDefaultsConfig(BaseModel):
    """Shared defaults inherited by every destination unless explicitly overridden."""

    type: Literal["google_calendar", "ics_only"] = "google_calendar"
    publish_ics: bool = True
    ics_feed_token: str | None = None
    timezone: str | None = None
    google_auth: GoogleAuthConfig | None = None
    defaults: TransformConfig = Field(
        default_factory=TransformConfig,
        description="Default event transforms/reminders/notes inherited by all destinations",
    )

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {v!r}") from exc
        return v


class DestinationConfig(BaseModel):
    id: str = Field(..., pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    name: str = ""
    label: str | None = Field(
        default=None,
        description="Human-readable label that sources can reference in 'destination:' (defaults to name)",
    )
    type: Literal["google_calendar", "ics_only"] | None = None
    calendar_id: str | None = Field(
        default=None,
        description="Google Calendar ID (e.g. 'primary' or 'xxxx@group.calendar.google.com')",
    )
    google_auth: GoogleAuthConfig | None = None
    publish_ics: bool | None = Field(
        default=None,
        description="Expose a cleaned, merged .ics feed at /feeds/<id>.ics (inherits destination_defaults)",
    )
    ics_feed_token: str | None = Field(
        default=None,
        description="Optional secret token required as ?token=... to fetch /feeds/<id>.ics",
    )
    timezone: str | None = None
    defaults: TransformConfig = Field(
        default_factory=TransformConfig,
        description="Per-destination default transforms (reminders, color_id, prefix, notes) inherited by sources",
    )

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, v: str | None) -> str | None:
        if v is None:
            return v
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {v!r}") from exc
        return v

    @model_validator(mode="after")
    def _sync_name_and_label(self) -> DestinationConfig:
        if not self.name and self.label:
            self.name = self.label
        elif self.name and not self.label:
            self.label = self.name
        elif not self.name and not self.label:
            self.name = self.id
            self.label = self.id
        return self


class NotificationConfig(BaseModel):
    enabled: bool = True
    on_changes_only: bool = True
    on_error: bool = True
    urls: list[str] = Field(
        default_factory=list,
        description="Apprise notification URLs (Pushover, SMTP email, Discord, Apprise API, etc.)",
    )
    title_prefix: str = "CalWrangler"
    max_items_per_section: int = Field(default=25, ge=1, le=200)


class SettingsConfig(BaseModel):
    default_timezone: str = "America/New_York"
    sync_interval_minutes: int = Field(default=30, ge=1, le=1440)
    concurrency: int = Field(default=4, ge=1, le=16)
    dry_run: bool = False
    read_only_config: bool = False
    database_path: str = "./data/calwrangler.db"
    history_retention_runs: int = Field(default=200, ge=10, le=5000)
    google_auth: GoogleAuthConfig = Field(default_factory=GoogleAuthConfig)

    @field_validator("default_timezone")
    @classmethod
    def _validate_tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: {v!r}") from exc
        return v


def merge_transforms(*layers: TransformConfig) -> TransformConfig:
    """Merge TransformConfig layers from least specific (defaults) to most specific (source)."""
    prefix = ""
    suffix = ""
    strip_whitespace = True
    replace: list[TextReplaceRule] = []
    append_notes = ""
    prepend_notes = ""
    default_location = ""
    color_id: str | None = None
    visibility: Literal["default", "public", "private", "confidential"] | None = None
    reminders: list[ReminderConfig] | None = None
    all_day_reminders: list[ReminderConfig] | None = None

    for layer in layers:
        if layer.prefix:
            prefix = layer.prefix
        if layer.suffix:
            suffix = layer.suffix
        strip_whitespace = layer.strip_whitespace
        if layer.replace:
            replace.extend(layer.replace)
        if layer.append_notes:
            append_notes = layer.append_notes
        if layer.prepend_notes:
            prepend_notes = layer.prepend_notes
        if layer.default_location:
            default_location = layer.default_location
        if layer.color_id is not None:
            color_id = layer.color_id
        if layer.visibility is not None:
            visibility = layer.visibility
        if layer.reminders is not None:
            reminders = list(layer.reminders)
        if layer.all_day_reminders is not None:
            all_day_reminders = list(layer.all_day_reminders)

    return TransformConfig(
        prefix=prefix,
        suffix=suffix,
        strip_whitespace=strip_whitespace,
        replace=replace,
        append_notes=append_notes,
        prepend_notes=prepend_notes,
        default_location=default_location,
        color_id=color_id,
        visibility=visibility,
        reminders=reminders,
        all_day_reminders=all_day_reminders,
    )


class AppConfig(BaseModel):
    version: int = 1
    settings: SettingsConfig = Field(default_factory=SettingsConfig)
    destination_defaults: DestinationDefaultsConfig = Field(
        default_factory=DestinationDefaultsConfig
    )
    notifications: NotificationConfig = Field(default_factory=NotificationConfig)
    destinations: list[DestinationConfig] = Field(default_factory=list)
    sources: list[SourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_references(self) -> AppConfig:
        dest_ids: set[str] = set()
        lookup: dict[str, str] = {}  # lowercased id / label / name -> canonical dest.id
        dd = self.destination_defaults

        for d in self.destinations:
            if d.id in dest_ids:
                raise ValueError(f"Duplicate destination id: {d.id!r}")
            dest_ids.add(d.id)

            # Inherit from destination_defaults where unset on this destination
            if d.type is None:
                d.type = dd.type
            if d.publish_ics is None:
                d.publish_ics = dd.publish_ics
            if d.ics_feed_token is None and dd.ics_feed_token is not None:
                d.ics_feed_token = dd.ics_feed_token
            if d.timezone is None and dd.timezone is not None:
                d.timezone = dd.timezone
            if d.google_auth is None and dd.google_auth is not None:
                d.google_auth = dd.google_auth

            if d.type == "google_calendar" and not d.calendar_id:
                raise ValueError(
                    f"Destination '{d.id}' with type='google_calendar' requires 'calendar_id'"
                )

            lookup[d.id.lower()] = d.id
            if d.label:
                lookup.setdefault(d.label.lower(), d.id)
            if d.name:
                lookup.setdefault(d.name.lower(), d.id)

        source_ids: set[str] = set()
        for s in self.sources:
            if s.id in source_ids:
                raise ValueError(f"Duplicate source id: {s.id!r}")
            source_ids.add(s.id)
            canonical = lookup.get(s.destination.strip().lower())
            if canonical is None:
                valid_refs = sorted({d.id for d in self.destinations} | {d.label or d.name for d in self.destinations})
                raise ValueError(
                    f"Source '{s.id}' references unknown destination '{s.destination}'. "
                    f"Defined destinations (id/label): {valid_refs}"
                )
            # Normalize source.destination to canonical destination id
            s.destination = canonical
        return self

    def get_destination(self, dest_ref: str) -> DestinationConfig:
        needle = dest_ref.strip().lower()
        for d in self.destinations:
            if d.id.lower() == needle or (d.label and d.label.lower() == needle) or d.name.lower() == needle:
                return d
        raise KeyError(f"Destination not found: {dest_ref}")

    def get_source(self, source_id: str) -> SourceConfig:
        for s in self.sources:
            if s.id == source_id:
                return s
        raise KeyError(f"Source not found: {source_id}")

    def effective_source_timezone(self, source: SourceConfig) -> str:
        if source.timezone:
            return source.timezone
        dest = self.get_destination(source.destination)
        if dest.timezone:
            return dest.timezone
        if self.destination_defaults.timezone:
            return self.destination_defaults.timezone
        return self.settings.default_timezone

    def effective_google_auth(self, dest: DestinationConfig) -> GoogleAuthConfig:
        return dest.google_auth or self.destination_defaults.google_auth or self.settings.google_auth

    def effective_transforms(self, source: SourceConfig) -> TransformConfig:
        """Compute effective transforms cascading destination_defaults -> destination.defaults -> source.transforms."""
        try:
            dest = self.get_destination(source.destination)
            dest_layer = dest.defaults
        except KeyError:
            dest_layer = TransformConfig()
        return merge_transforms(self.destination_defaults.defaults, dest_layer, source.transforms)


class ConfigStore:
    """Loads, validates, and safely persists config.yaml while preserving comments/formatting."""

    def __init__(self, path: str | Path, read_only_override: bool | None = None) -> None:
        self.path = Path(path)
        self._read_only_override = read_only_override
        self._yaml = YAML()
        self._yaml.preserve_quotes = True
        self._yaml.indent(mapping=2, sequence=4, offset=2)

    @property
    def is_read_only(self) -> bool:
        if self._read_only_override is True:
            return True
        env_ro = os.environ.get("CALWRANGLER_READ_ONLY_CONFIG", "").lower() in ("1", "true", "yes")
        if env_ro:
            return True
        if self.path.exists() and not os.access(self.path, os.W_OK):
            return True
        try:
            cfg = self.load()
            return cfg.settings.read_only_config
        except Exception:
            return False

    def load_raw_text(self) -> str:
        if not self.path.exists():
            return ""
        return self.path.read_text(encoding="utf-8")

    def load(self) -> AppConfig:
        if not self.path.exists():
            return AppConfig()
        raw_text = self.path.read_text(encoding="utf-8")
        data = self._yaml.load(raw_text) or {}
        expanded = resolve_env_vars(data)
        return AppConfig.model_validate(expanded)

    def validate_yaml_text(self, yaml_text: str) -> AppConfig:
        data = self._yaml.load(yaml_text)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ValueError("Top-level YAML document must be a mapping")
        expanded = resolve_env_vars(data)
        return AppConfig.model_validate(expanded)

    def save_raw_text(self, yaml_text: str) -> AppConfig:
        if self.is_read_only:
            raise PermissionError("Configuration is in read-only mode")
        validated = self.validate_yaml_text(yaml_text)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            backup = self.path.with_suffix(f"{self.path.suffix}.{ts}.bak")
            shutil.copy2(self.path, backup)
            # Keep only the 10 most recent backups
            backups = sorted(self.path.parent.glob(f"{self.path.name}.*.bak"))
            for old in backups[:-10]:
                old.unlink(missing_ok=True)
        tmp = self.path.with_suffix(f"{self.path.suffix}.tmp")
        tmp.write_text(yaml_text, encoding="utf-8")
        tmp.replace(self.path)
        return validated
