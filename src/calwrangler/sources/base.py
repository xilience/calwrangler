"""Abstract base class for CalWrangler source adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from calwrangler.config import SourceConfig
from calwrangler.models import CalendarEvent


@dataclass(slots=True)
class FetchResult:
    events: list[CalendarEvent] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    prodid: str = ""
    calendar_name: str = ""


class SourceAdapter(ABC):
    """Base interface implemented by all calendar source adapters."""

    @abstractmethod
    async def fetch(
        self,
        source: SourceConfig,
        fallback_timezone: str,
    ) -> FetchResult:
        """Fetch and normalize events from a source into CalendarEvent instances."""
