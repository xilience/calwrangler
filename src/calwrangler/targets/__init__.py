"""Destination targets package."""

from calwrangler.targets.base import CalendarTarget
from calwrangler.targets.google_calendar import GoogleCalendarTarget, build_google_event_body
from calwrangler.targets.ics_export import IcsOnlyTarget, build_destination_ics

__all__ = [
    "CalendarTarget",
    "GoogleCalendarTarget",
    "IcsOnlyTarget",
    "build_destination_ics",
    "build_google_event_body",
]
