"""Source adapter registry."""

from __future__ import annotations

import httpx

from calwrangler.config import SourceConfig
from calwrangler.sources.base import FetchResult, SourceAdapter
from calwrangler.sources.google_embed import GoogleEmbedSourceAdapter
from calwrangler.sources.html_scraper import HtmlScraperSourceAdapter
from calwrangler.sources.ics import IcsSourceAdapter
from calwrangler.sources.json_api import JsonApiSourceAdapter


def get_source_adapter(
    source: SourceConfig,
    http_client: httpx.AsyncClient | None = None,
) -> SourceAdapter:
    """Return the appropriate adapter for a source configuration."""
    if source.type == "ics":
        return IcsSourceAdapter(http_client=http_client)
    if source.type == "google_embed":
        return GoogleEmbedSourceAdapter(http_client=http_client)
    if source.type == "json":
        return JsonApiSourceAdapter(http_client=http_client)
    if source.type == "html":
        return HtmlScraperSourceAdapter(http_client=http_client)
    raise ValueError(f"Unsupported source type: {source.type!r}")


__all__ = [
    "FetchResult",
    "GoogleEmbedSourceAdapter",
    "HtmlScraperSourceAdapter",
    "IcsSourceAdapter",
    "JsonApiSourceAdapter",
    "SourceAdapter",
    "get_source_adapter",
]
