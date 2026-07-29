"""Rightmove adapter.

Search pages embed plain JSON in <script id="__NEXT_DATA__"> with 25 listing
cards under props.pageProps.searchResults.properties. Detail pages embed a
devalue-flattened payload in `window.__PAGE_MODEL = {...}` whose decoded root
has a `propertyData` object. Both verified live 2026-07 (see tests/fixtures).
"""

from __future__ import annotations

import json
import re

from ..http import PoliteSession
from ..models import Listing
from . import devalue
from .base import ParseError, PortalAdapter, register

BASE = "https://www.rightmove.co.uk"
NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S
)


def _price_to_pcm(price: dict | None) -> int | None:
    if not price or price.get("amount") is None:
        return None
    amount = price["amount"]
    freq = price.get("frequency", "monthly")
    if freq == "weekly":
        return round(amount * 52 / 12)
    if freq == "yearly":
        return round(amount / 12)
    return round(amount)


def _feature_texts(raw) -> list[str]:
    """Rightmove serves keyFeatures as plain strings on some searches and as
    {order, description, htmlDescription} dicts on others — normalize both."""
    out = []
    for item in raw or []:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, dict):
            text = item.get("description") or item.get("htmlDescription")
            if isinstance(text, str) and text.strip():
                out.append(text.strip())
    return out


def _iso_date(value: str | None) -> str | None:
    """Normalize '2026-09-10T00:00:00Z' or '10/09/2026' to '2026-09-10'."""
    if not value:
        return None
    value = value.strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", value)
    if m:
        return m.group(0)
    m = re.match(r"(\d{2})/(\d{2})/(\d{4})", value)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return None


@register
class RightmoveAdapter(PortalAdapter):
    name = "rightmove"

    @classmethod
    def matches(cls, url: str) -> bool:
        return "rightmove.co.uk" in url

    # -- search ----------------------------------------------------------

    def poll(self, search_url: str, session: PoliteSession) -> list[Listing]:
        resp = session.get(search_url)
        try:
            return self.parse_search(resp.text)
        except ParseError:
            session.save_artifact("rightmove_search", resp.text)
            raise

    def parse_search(self, html: str) -> list[Listing]:
        m = NEXT_DATA_RE.search(html)
        if not m:
            raise ParseError("Rightmove search page: __NEXT_DATA__ script not found")
        try:
            data = json.loads(m.group(1))
            props = data["props"]["pageProps"]["searchResults"]["properties"]
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            raise ParseError(f"Rightmove search page: unexpected __NEXT_DATA__ shape: {e}")
        listings = [self._card_to_listing(card) for card in props]
        if props and not listings:
            raise ParseError("Rightmove search page: cards present but none parseable")
        return listings

    def _card_to_listing(self, card: dict) -> Listing:
        customer = card.get("customer") or {}
        location = card.get("location") or {}
        update = card.get("listingUpdate") or {}
        images = [
            img.get("srcUrl") or img.get("url")
            for img in (card.get("images") or [])
            if isinstance(img, dict)
        ]
        branch_path = customer.get("branchLandingPageUrl")
        display_status = (card.get("displayStatus") or "").lower()
        return Listing(
            portal=self.name,
            pid=str(card["id"]),
            url=f"{BASE}/properties/{card['id']}",
            price_pcm=_price_to_pcm(card.get("price")),
            beds=card.get("bedrooms"),
            baths=card.get("bathrooms"),
            property_type=card.get("propertySubType"),
            address=card.get("displayAddress"),
            lat=location.get("latitude"),
            lng=location.get("longitude"),
            summary=card.get("summary"),
            key_features=_feature_texts(card.get("keyFeatures")),
            available_date=_iso_date(card.get("letAvailableDate")),
            agent_name=customer.get("brandTradingName"),
            agent_branch=customer.get("branchDisplayName"),
            agent_phone=customer.get("contactTelephone"),
            agent_branch_url=f"{BASE}{branch_path}" if branch_path else None,
            images=[i for i in images if i],
            first_visible=card.get("firstVisibleDate"),
            listing_reason=update.get("listingUpdateReason"),
            let_agreed="let agreed" in display_status,
        )

    # -- detail ----------------------------------------------------------

    def enrich(self, listing: Listing, session: PoliteSession) -> Listing:
        resp = session.get(listing.url)
        try:
            return self.parse_detail(resp.text, listing)
        except ParseError:
            session.save_artifact(f"rightmove_detail_{listing.pid}", resp.text)
            raise

    def parse_detail(self, html: str, listing: Listing) -> Listing:
        idx = html.find("window.__PAGE_MODEL")
        if idx == -1:
            raise ParseError("Rightmove detail page: window.__PAGE_MODEL not found")
        start = html.index("=", idx) + 1
        try:
            outer, _ = json.JSONDecoder().raw_decode(html[start:].lstrip())
            arr = json.loads(outer["data"])
            root = devalue.decode(arr)
            pd = root["propertyData"]
        except (json.JSONDecodeError, KeyError, TypeError, IndexError) as e:
            raise ParseError(f"Rightmove detail page: unexpected __PAGE_MODEL shape: {e}")

        address = pd.get("address") or {}
        location = pd.get("location") or {}
        lettings = pd.get("lettings") or {}
        customer = pd.get("customer") or {}
        text = pd.get("text") or {}
        prices = pd.get("prices") or {}
        sizings = pd.get("sizings") or []

        listing.address = address.get("displayAddress") or listing.address
        listing.outcode = address.get("outcode")
        listing.incode = address.get("incode")
        listing.lat = location.get("latitude", listing.lat)
        listing.lng = location.get("longitude", listing.lng)
        listing.description = _strip_html(text.get("description") or "")
        listing.key_features = _feature_texts(pd.get("keyFeatures")) or listing.key_features
        listing.furnish_type = lettings.get("furnishType")
        listing.available_date = _iso_date(lettings.get("letAvailableDate")) or listing.available_date
        listing.deposit = lettings.get("deposit")
        listing.let_type = lettings.get("letType")
        listing.property_type = pd.get("propertySubType") or listing.property_type
        listing.beds = pd.get("bedrooms", listing.beds)
        listing.baths = pd.get("bathrooms", listing.baths)
        if not listing.price_pcm:
            listing.price_pcm = _parse_display_price(prices.get("primaryPrice"))
        for s in sizings:
            if isinstance(s, dict) and s.get("unit") == "sqft" and s.get("minimumSize"):
                listing.size_sqft = round(s["minimumSize"])
        listing.agent_name = customer.get("companyName") or listing.agent_name
        listing.agent_branch = customer.get("branchDisplayName") or listing.agent_branch
        listing.stations = [
            {
                "name": st.get("name"),
                "types": st.get("types") or [],
                "miles": round(st["distance"], 2) if st.get("distance") is not None else None,
            }
            for st in (pd.get("nearestStations") or [])
            if isinstance(st, dict)
        ]
        images = [
            img.get("url") or img.get("resizedImageUrls", {}).get("size656x437")
            for img in (pd.get("images") or [])
            if isinstance(img, dict)
        ]
        if images:
            listing.images = [i for i in images if i]
        status = pd.get("status") or {}
        if isinstance(status, dict) and status.get("displayStatus"):
            listing.let_agreed = "let agreed" in str(status["displayStatus"]).lower()
        listing.enriched = True
        return listing


def _strip_html(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _parse_display_price(display: str | None) -> int | None:
    if not display:
        return None
    m = re.search(r"£([\d,]+)", display)
    if not m:
        return None
    amount = int(m.group(1).replace(",", ""))
    if "pw" in display.lower():
        return round(amount * 52 / 12)
    return amount


def listing_ids_from_email_html(html: str) -> list[str]:
    """Extract property ids from a Rightmove alert email (canary channel)."""
    return list(dict.fromkeys(re.findall(r"rightmove\.co\.uk/properties/(\d+)", html)))
