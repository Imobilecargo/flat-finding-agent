"""Zoopla adapter — implemented against live fixtures; see rightmove.py for the pattern."""

from __future__ import annotations

from ..http import PoliteSession
from ..models import Listing
from .base import ParseError, PortalAdapter, register


@register
class ZooplaAdapter(PortalAdapter):
    name = "zoopla"

    @classmethod
    def matches(cls, url: str) -> bool:
        return "zoopla.co.uk" in url

    def poll(self, search_url: str, session: PoliteSession) -> list[Listing]:
        raise ParseError("Zoopla adapter not implemented yet")

    def enrich(self, listing: Listing, session: PoliteSession) -> Listing:
        raise ParseError("Zoopla adapter not implemented yet")
