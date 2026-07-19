"""OpenRent adapter.

Search pages (plain HTTP, light anti-bot) render 20 `a.pli` listing cards with
price/beds/title/summary, plus JS arrays PROPERTYIDS / PROPERTYLISTLATITUDES /
PROPERTYLISTLONGITUDES for coordinates. Detail pages carry label/value tables
(`td.fw-medium` -> sibling td) for deposit/rent/availability/furnishing.
Verified live 2026-07 (see tests/fixtures). OpenRent is landlord-direct, so
"agent" here is the landlord and enquiries happen through OpenRent's own
messaging (login required) — drafts fall back to copy-paste + deep link.
"""

from __future__ import annotations

import re
from datetime import date

from bs4 import BeautifulSoup

from ..http import PoliteSession
from ..models import Listing
from .base import ParseError, PortalAdapter, register

BASE = "https://www.openrent.co.uk"

IDS_RE = re.compile(r"var PROPERTYIDS\s*=\s*\[([\d\s,]*)\]")
LATS_RE = re.compile(r"var PROPERTYLISTLATITUDES\s*=\s*\[([\d\s.,-]*)\]")
LNGS_RE = re.compile(r"var PROPERTYLISTLONGITUDES\s*=\s*\[([\d\s.,-]*)\]")
PRICE_RE = re.compile(r"£([\d,]+)")
TITLE_RE = re.compile(r"^(\d+)\s+Bed\s+(.+?),\s*(.+)$", re.I)
BATHS_RE = re.compile(r"(\d+)\s*Bath", re.I)


def _num_list(m: re.Match | None) -> list[str]:
    if not m or not m.group(1).strip():
        return []
    return [x.strip() for x in m.group(1).split(",") if x.strip()]


@register
class OpenRentAdapter(PortalAdapter):
    name = "openrent"

    @classmethod
    def matches(cls, url: str) -> bool:
        return "openrent.co.uk" in url or "openrent.com" in url

    # -- search ----------------------------------------------------------

    def poll(self, search_url: str, session: PoliteSession) -> list[Listing]:
        resp = session.get(search_url)
        try:
            return self.parse_search(resp.text)
        except ParseError:
            session.save_artifact("openrent_search", resp.text)
            raise

    def parse_search(self, html: str) -> list[Listing]:
        coords: dict[str, tuple[float, float]] = {}
        ids = _num_list(IDS_RE.search(html))
        lats = _num_list(LATS_RE.search(html))
        lngs = _num_list(LNGS_RE.search(html))
        if ids and len(ids) == len(lats) == len(lngs):
            coords = {pid: (float(lat), float(lng)) for pid, lat, lng in zip(ids, lats, lngs)}

        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select("a.pli")
        if not cards:
            raise ParseError("OpenRent search page: no a.pli listing cards found")
        listings = []
        for card in cards:
            listing = self._card_to_listing(card, coords)
            if listing:
                listings.append(listing)
        if not listings:
            raise ParseError("OpenRent search page: cards present but none parseable")
        return listings

    def _card_to_listing(self, card, coords) -> Listing | None:
        href = card.get("href") or ""
        m = re.search(r"/(\d+)$", href)
        if not m:
            return None
        pid = m.group(1)
        text = card.get_text("|", strip=True)

        price_pcm = None
        pm = PRICE_RE.search(text.split("per week")[0])
        if pm and "per month" in text:
            price_pcm = int(pm.group(1).replace(",", ""))

        img = card.select_one("img.propertyPic")
        title = (img.get("alt") if img else None) or ""
        beds = prop_type = address = None
        tm = TITLE_RE.match(title)
        if tm:
            beds = int(tm.group(1))
            prop_type = tm.group(2)
            address = tm.group(3)
        baths = None
        bm = BATHS_RE.search(text)
        if bm:
            baths = int(bm.group(1))

        lat, lng = coords.get(pid, (None, None))
        image_url = img.get("src") if img else None
        if image_url and image_url.startswith("//"):
            image_url = "https:" + image_url

        return Listing(
            portal=self.name,
            pid=pid,
            url=f"{BASE}{href}",
            price_pcm=price_pcm,
            beds=beds,
            baths=baths,
            property_type=prop_type,
            address=address,
            lat=lat,
            lng=lng,
            furnish_type="Furnished" if "|Furnished|" in f"|{text}|" else (
                "Unfurnished" if "|Unfurnished|" in f"|{text}|" else None
            ),
            images=[image_url] if image_url else [],
            landlord_name=None,
        )

    # -- detail ----------------------------------------------------------

    def enrich(self, listing: Listing, session: PoliteSession) -> Listing:
        resp = session.get(listing.url)
        try:
            return self.parse_detail(resp.text, listing)
        except ParseError:
            session.save_artifact(f"openrent_detail_{listing.pid}", resp.text)
            raise

    def parse_detail(self, html: str, listing: Listing) -> Listing:
        soup = BeautifulSoup(html, "html.parser")
        facts: dict[str, str] = {}
        for td in soup.select("td.fw-medium"):
            value_td = td.find_next_sibling("td")
            if value_td is None:
                continue
            label = td.get_text(" ", strip=True)
            svg = value_td.find("svg")
            if svg is not None:
                cls = " ".join(svg.get("class") or [])
                facts[label] = "yes" if "text-success" in cls else "no"
            else:
                facts[label] = value_td.get_text(" ", strip=True)
        if not facts:
            raise ParseError("OpenRent detail page: no fact tables found")

        rent = facts.get("Rent PCM")
        if rent:
            m = PRICE_RE.search(rent)
            if m:
                listing.price_pcm = int(m.group(1).replace(",", ""))
        deposit = facts.get("Deposit")
        if deposit:
            m = PRICE_RE.search(deposit)
            if m:
                listing.deposit = int(m.group(1).replace(",", ""))
        listing.furnish_type = facts.get("Furnishing") or listing.furnish_type
        available = facts.get("Available From")
        if available:
            listing.available_date = _parse_available(available)

        desc = soup.select_one("[class*=description]")
        if desc is not None:
            listing.description = desc.get_text("\n", strip=True)

        # data-lat/-lng attributes are on the map element
        map_el = soup.select_one("[data-lat]")
        if map_el is not None:
            try:
                listing.lat = float(map_el["data-lat"])
                listing.lng = float(map_el.get("data-lng") or map_el.get("data-lon"))
            except (TypeError, ValueError):
                pass
        listing.enriched = True
        return listing


def _parse_available(value: str) -> str | None:
    value = value.strip()
    if value.lower() == "today":
        return date.today().isoformat()
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", value)
    if m:
        return f"{m.group(3)}-{int(m.group(2)):02d}-{int(m.group(1)):02d}"
    m = re.match(r"(\d{1,2})\s+([A-Za-z]{3,})\s+(\d{4})", value)
    if m:
        months = ["jan", "feb", "mar", "apr", "may", "jun",
                  "jul", "aug", "sep", "oct", "nov", "dec"]
        try:
            month = months.index(m.group(2)[:3].lower()) + 1
            return f"{m.group(3)}-{month:02d}-{int(m.group(1)):02d}"
        except ValueError:
            return None
    return None
