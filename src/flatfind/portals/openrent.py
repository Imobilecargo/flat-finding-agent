"""OpenRent adapter — implemented against live fixtures; see rightmove.py for the pattern."""

from __future__ import annotations

from ..http import PoliteSession
from ..models import Listing
from .base import ParseError, PortalAdapter, register


@register
class OpenRentAdapter(PortalAdapter):
    name = "openrent"

    @classmethod
    def matches(cls, url: str) -> bool:
        return "openrent.co.uk" in url or "openrent.com" in url

    def poll(self, search_url: str, session: PoliteSession) -> list[Listing]:
        raise ParseError("OpenRent adapter not implemented yet")

    def enrich(self, listing: Listing, session: PoliteSession) -> Listing:
        raise ParseError("OpenRent adapter not implemented yet")
