"""Google Calendar API v3 target supporting both Service Account and OAuth 2.0 credentials."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any, TypeVar

from google.auth.transport.requests import Request
from google.oauth2 import credentials as oauth_credentials
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from calwrangler.config import GoogleAuthConfig
from calwrangler.models import CalendarEvent
from calwrangler.state import StateStore
from calwrangler.targets.base import CalendarTarget

logger = logging.getLogger(__name__)

GOOGLE_CALENDAR_SCOPES = ["https://www.googleapis.com/auth/calendar"]
T = TypeVar("T")


def _with_backoff(fn: Callable[[], T], max_retries: int = 5) -> T:
    """Retry transient Google Calendar API rate-limit (403/429) and 5xx errors."""
    delay = 1.0
    for attempt in range(max_retries):
        try:
            return fn()
        except HttpError as exc:
            status = getattr(exc.resp, "status", None)
            retryable = status in (429, 500, 502, 503, 504) or (
                status == 403 and "rateLimitExceeded" in str(exc)
            )
            if not retryable or attempt == max_retries - 1:
                raise
            logger.warning("Google API HTTP %s; retrying in %.1fs...", status, delay)
            time.sleep(delay)
            delay = min(delay * 2.0, 30.0)
    raise RuntimeError("Unreachable backoff exit")


def build_google_event_body(event: CalendarEvent) -> dict[str, Any]:
    """Convert a normalized CalendarEvent into a Google Calendar API v3 event payload."""
    if event.all_day:
        start_d = event.start.date() if isinstance(event.start, datetime) else event.start
        end_d = event.end.date() if isinstance(event.end, datetime) else event.end
        assert isinstance(start_d, date) and isinstance(end_d, date)
        start_obj: dict[str, Any] = {"date": start_d.isoformat()}
        end_obj: dict[str, Any] = {"date": end_d.isoformat()}
    else:
        assert isinstance(event.start, datetime) and isinstance(event.end, datetime)
        start_obj = {"dateTime": event.start.isoformat(), "timeZone": event.timezone}
        end_obj = {"dateTime": event.end.isoformat(), "timeZone": event.timezone}

    body: dict[str, Any] = {
        "summary": event.summary,
        "description": event.description,
        "location": event.location,
        "start": start_obj,
        "end": end_obj,
        "status": event.status if event.status in ("confirmed", "tentative") else "confirmed",
        "extendedProperties": {
            "private": {
                "calwrangler_managed": "true",
                "calwrangler_source": event.source_id,
                "calwrangler_key": event.stable_key,
            }
        },
    }

    if event.color_id:
        body["colorId"] = str(event.color_id)
    if event.visibility:
        body["visibility"] = event.visibility

    if event.reminders:
        body["reminders"] = {
            "useDefault": False,
            "overrides": [
                {"method": r.method, "minutes": int(r.minutes)} for r in event.reminders[:5]
            ],
        }
    else:
        body["reminders"] = {"useDefault": False, "overrides": []}

    return body


class GoogleCalendarTarget(CalendarTarget):
    """Writes delta changes directly into a Google Calendar via API v3."""

    def __init__(
        self,
        calendar_id: str,
        auth_config: GoogleAuthConfig,
        state_store: StateStore,
        oauth_account_key: str = "google_default",
    ) -> None:
        self.calendar_id = calendar_id
        self.auth_config = auth_config
        self.state_store = state_store
        self.oauth_account_key = oauth_account_key
        self._service: Any = None

    def _get_credentials(self) -> Any:
        if self.auth_config.mode == "service_account":
            sa_file = self.auth_config.service_account_file
            if not sa_file:
                raise RuntimeError(
                    "Google Service Account mode requires `google_auth.service_account_file` "
                    "(or GOOGLE_SERVICE_ACCOUNT_FILE environment variable)."
                )
            path = Path(sa_file)
            if not path.exists():
                raise FileNotFoundError(f"Google Service Account JSON file not found: {path}")
            return service_account.Credentials.from_service_account_file(
                str(path), scopes=GOOGLE_CALENDAR_SCOPES
            )

        # OAuth 2.0 mode
        token_data = self.state_store.get_oauth_token(self.oauth_account_key)
        if not token_data:
            raise RuntimeError(
                "Google OAuth 2.0 is not authorized yet. Open the CalWrangler Web UI and click "
                "'Connect Google Account', or switch google_auth.mode to 'service_account'."
            )
        creds = oauth_credentials.Credentials.from_authorized_user_info(
            token_data, scopes=GOOGLE_CALENDAR_SCOPES
        )
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            self.state_store.save_oauth_token(
                self.oauth_account_key,
                {
                    "token": creds.token,
                    "refresh_token": creds.refresh_token,
                    "token_uri": creds.token_uri,
                    "client_id": creds.client_id,
                    "client_secret": creds.client_secret,
                    "scopes": list(creds.scopes or GOOGLE_CALENDAR_SCOPES),
                },
            )
        return creds

    @property
    def service(self) -> Any:
        if self._service is None:
            creds = self._get_credentials()
            self._service = build("calendar", "v3", credentials=creds, cache_discovery=False)
        return self._service

    def find_existing_by_stable_key(self, stable_key: str) -> str | None:
        resp = _with_backoff(
            lambda: self.service.events()
            .list(
                calendarId=self.calendar_id,
                privateExtendedProperty=f"calwrangler_key={stable_key}",
                showDeleted=False,
                maxResults=2,
            )
            .execute()
        )
        items = resp.get("items", [])
        return items[0]["id"] if items else None

    def upsert_event(
        self,
        event: CalendarEvent,
        existing_external_id: str | None = None,
    ) -> str:
        body = build_google_event_body(event)

        if existing_external_id:
            try:
                updated = _with_backoff(
                    lambda: self.service.events()
                    .update(
                        calendarId=self.calendar_id,
                        eventId=existing_external_id,
                        body=body,
                    )
                    .execute()
                )
                return updated["id"]
            except HttpError as exc:
                if getattr(exc.resp, "status", None) not in (404, 410):
                    raise
                logger.info(
                    "Google event %s no longer exists remotely; re-creating for %s",
                    existing_external_id,
                    event.stable_key,
                )

        # Before inserting, check if a tagged event already exists remotely (recovers from DB reset)
        recovered_id = self.find_existing_by_stable_key(event.stable_key)
        if recovered_id:
            updated = _with_backoff(
                lambda: self.service.events()
                .update(calendarId=self.calendar_id, eventId=recovered_id, body=body)
                .execute()
            )
            return updated["id"]

        created = _with_backoff(
            lambda: self.service.events()
            .insert(calendarId=self.calendar_id, body=body)
            .execute()
        )
        return created["id"]

    def delete_event(self, external_event_id: str) -> None:
        try:
            _with_backoff(
                lambda: self.service.events()
                .delete(calendarId=self.calendar_id, eventId=external_event_id)
                .execute()
            )
        except HttpError as exc:
            if getattr(exc.resp, "status", None) in (404, 410):
                return
            raise
