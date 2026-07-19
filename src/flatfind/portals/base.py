"""Portal adapter interface and registry.

Each adapter knows how to (a) poll a user-supplied search-results URL for listing
cards and (b) enrich a listing from its detail page. Adapters parse the JSON
payloads pages ship with, not CSS selectors, and must raise ParseError (after
saving an artifact) when a page no longer matches expectations — silent partial
parses are how scrapers rot unnoticed.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from ..http import PoliteSession
from ..models import Listing


class ParseError(Exception):
    """Page fetched fine but no longer matches the expected structure."""


class PortalAdapter(ABC):
    name: str = ""
    #: False when the portal bot-blocks polite search polling; discovery then
    #: happens via the portal's email alerts (the canary channel) instead.
    pollable: bool = True

    @classmethod
    @abstractmethod
    def matches(cls, url: str) -> bool:
        """Does this adapter handle the given search URL?"""

    @abstractmethod
    def poll(self, search_url: str, session: PoliteSession) -> list[Listing]:
        """Fetch one search-results page, return listing cards (newest first)."""

    @abstractmethod
    def enrich(self, listing: Listing, session: PoliteSession) -> Listing:
        """Fetch the listing's detail page and fill in the full record."""


_ADAPTERS: list[type[PortalAdapter]] = []


def register(cls: type[PortalAdapter]) -> type[PortalAdapter]:
    _ADAPTERS.append(cls)
    return cls


def adapter_for_url(url: str) -> PortalAdapter:
    for cls in _ADAPTERS:
        if cls.matches(url):
            return cls()
    supported = ", ".join(c.name for c in _ADAPTERS)
    raise ValueError(f"No adapter for URL: {url} (supported: {supported})")


def load_adapters() -> None:
    """Import adapter modules so they self-register."""
    from . import openrent, rightmove, zoopla  # noqa: F401
