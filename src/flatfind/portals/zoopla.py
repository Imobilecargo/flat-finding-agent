"""Zoopla adapter.

Zoopla serves HTTP 403 + CAPTCHA to non-browser clients on both search and
detail pages (verified live 2026-07), and this tool deliberately does not
escalate to bot-detection evasion. So Zoopla is an EMAIL-ALERT-DRIVEN portal:
set up a Zoopla saved-search alert to your dedicated alerts mailbox and
listings flow in through the canary channel instead of polling.

Enrichment opportunistically tries one plain fetch per process — Zoopla detail
pages embed a schema.org RealEstateListing JSON-LD block (fixture-tested) — and
silently backs off for the rest of the run when blocked, leaving the email-card
data in place.
"""

from __future__ import annotations

import json
import re

from bs4 import BeautifulSoup

from ..http import PoliteSession
from ..models import Listing
from .base import ParseError, PortalAdapter, register

NAME_RE = re.compile(r"^(\d+)\s+bed\s+(.+?)\s+to\s+rent\s+(.+)$", re.I)


@register
class ZooplaAdapter(PortalAdapter):
    name = "zoopla"
    pollable = False

    #: Once a fetch comes back bot-blocked, stop trying for this process.
    _blocked = False

    @classmethod
    def matches(cls, url: str) -> bool:
        return "zoopla.co.uk" in url

    def poll(self, search_url: str, session: PoliteSession) -> list[Listing]:
        raise ParseError(
            "Zoopla blocks automated search polling. Create a Zoopla email alert"
            " to your alerts mailbox instead (see README) — listings then arrive"
            " via the email channel."
        )

    def enrich(self, listing: Listing, session: PoliteSession) -> Listing:
        if ZooplaAdapter._blocked:
            return listing
        try:
            resp = session.get(listing.url)
        except Exception:
            ZooplaAdapter._blocked = True
            return listing
        try:
            return self.parse_detail(resp.text, listing)
        except ParseError:
            ZooplaAdapter._blocked = True
            return listing

    def parse_detail(self, html: str, listing: Listing) -> Listing:
        data = _find_listing_ld(html)
        if data is None:
            raise ParseError("Zoopla detail page: no RealEstateListing JSON-LD found")

        name = data.get("name") or ""
        m = NAME_RE.match(name)
        if m:
            listing.beds = listing.beds or int(m.group(1))
            listing.property_type = listing.property_type or m.group(2).strip().capitalize()
            listing.address = listing.address or m.group(3).strip()

        description = data.get("description") or ""
        if description:
            listing.description = BeautifulSoup(description, "html.parser").get_text(
                "\n", strip=True
            )
        offers = data.get("offers") or {}
        if isinstance(offers, dict) and offers.get("price"):
            listing.price_pcm = listing.price_pcm or round(float(offers["price"]))
        for prop in data.get("additionalProperty") or []:
            if not isinstance(prop, dict):
                continue
            if prop.get("name") == "Bedrooms" and prop.get("value"):
                listing.beds = int(prop["value"])
            if prop.get("name") == "Bathrooms" and prop.get("value"):
                listing.baths = int(prop["value"])
        if data.get("image") and not listing.images:
            listing.images = [data["image"]]
        listing.first_visible = data.get("datePosted") or listing.first_visible
        listing.enriched = True
        return listing


def _find_listing_ld(html: str) -> dict | None:
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except json.JSONDecodeError:
            continue
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "RealEstateListing":
                return item
    return None
