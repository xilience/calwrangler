"""Abstract base class for destination calendar targets."""

from __future__ import annotations

from abc import ABC, abstractmethod

from calwrangler.models import CalendarEvent


class CalendarTarget(ABC):
    """Interface implemented by all calendar destination backends."""

    @abstractmethod
    def upsert_event(
        self,
        event: CalendarEvent,
        existing_external_id: str | None = None,
    ) -> str:
        """Create or update an event in the destination calendar and return its external ID."""

    @abstractmethod
    def delete_event(self, external_event_id: str) -> None:
        """Remove an event from the destination calendar by its external ID."""

    def find_existing_by_stable_key(self, stable_key: str) -> str | None:
        """Optional recovery hook to locate an existing remote event if local state was wiped."""
        return None
