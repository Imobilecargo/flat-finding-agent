import gzip
from pathlib import Path

import pytest

from flatfind.models import Listing
from flatfind.portals.openrent import OpenRentAdapter
from flatfind.portals.zoopla import ZooplaAdapter

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    with gzip.open(FIXTURES / name, "rt", encoding="utf-8") as f:
        return f.read()


# -- OpenRent -------------------------------------------------------------


@pytest.fixture(scope="module")
def openrent_cards():
    return OpenRentAdapter().parse_search(load("openrent_search.html.gz"))


def test_openrent_search_parses_cards(openrent_cards):
    assert len(openrent_cards) == 20
    first = openrent_cards[0]
    assert first.pid == "2863385"
    assert first.url.endswith("/2863385")
    assert first.price_pcm == 3500
    assert first.beds == 2
    assert first.baths == 1
    assert first.property_type == "Terraced House"
    assert first.address == "Canonbury Square, N1"
    assert first.furnish_type == "Furnished"
    assert first.images and first.images[0].startswith("https://")
    assert first.uid == "openrent:2863385"


def test_openrent_search_has_coordinates(openrent_cards):
    with_coords = [c for c in openrent_cards if c.lat and c.lng]
    assert len(with_coords) >= 15  # the JS arrays cover the page of results
    assert all(50 < c.lat < 56 and -6 < c.lng < 2 for c in with_coords)


def test_openrent_detail_enrichment(openrent_cards):
    listing = openrent_cards[0]
    enriched = OpenRentAdapter().parse_detail(load("openrent_detail.html.gz"), listing)
    assert enriched.enriched
    assert enriched.price_pcm == 3500
    assert enriched.deposit == 805
    assert enriched.furnish_type == "Furnished"
    assert enriched.available_date  # "Today" -> today's date
    assert enriched.description and "MID LET" in enriched.description
    assert enriched.lat == pytest.approx(51.543045, abs=0.001)


def test_openrent_parse_error_on_garbage():
    from flatfind.portals.base import ParseError

    with pytest.raises(ParseError):
        OpenRentAdapter().parse_search("<html><body>nothing here</body></html>")


# -- Zoopla ---------------------------------------------------------------


def test_zoopla_detail_parses_json_ld():
    listing = Listing(
        portal="zoopla", pid="73662461",
        url="https://www.zoopla.co.uk/to-rent/details/73662461/",
    )
    enriched = ZooplaAdapter().parse_detail(load("zoopla_detail.html.gz"), listing)
    assert enriched.enriched
    assert enriched.price_pcm == 1850
    assert enriched.beds == 1
    assert enriched.baths == 1
    assert enriched.property_type == "Flat"
    assert enriched.address == "Camden Road, Islington, London N7"
    assert enriched.description and "Double bedroom" in enriched.description
    assert "<br>" not in enriched.description
    assert enriched.first_visible == "2026-07-08T13:34:17"
    assert enriched.images


def test_zoopla_is_not_pollable():
    from flatfind.portals.base import ParseError

    assert ZooplaAdapter.pollable is False
    with pytest.raises(ParseError):
        ZooplaAdapter().poll("https://www.zoopla.co.uk/to-rent/...", session=None)


def test_zoopla_enrich_backs_off_when_blocked():
    class Blocked403Session:
        def get(self, url, timeout=30):
            raise RuntimeError("HTTP 403")

    ZooplaAdapter._blocked = False
    listing = Listing(portal="zoopla", pid="1", url="https://www.zoopla.co.uk/x")
    adapter = ZooplaAdapter()
    out = adapter.enrich(listing, Blocked403Session())
    assert out is listing and not out.enriched
    assert ZooplaAdapter._blocked is True
    # second call never touches the session
    class ExplodingSession:
        def get(self, url, timeout=30):
            raise AssertionError("should not be called")

    adapter.enrich(listing, ExplodingSession())
    ZooplaAdapter._blocked = False  # reset for other tests
