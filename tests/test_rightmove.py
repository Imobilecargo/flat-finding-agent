import gzip
from pathlib import Path

import pytest

from flatfind.portals.rightmove import RightmoveAdapter, listing_ids_from_email_html

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    with gzip.open(FIXTURES / name, "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="module")
def search_listings():
    return RightmoveAdapter().parse_search(load("rightmove_search.html.gz"))


def test_search_parses_all_cards(search_listings):
    assert len(search_listings) == 25


def test_search_card_fields(search_listings):
    first = search_listings[0]
    assert first.pid == "90922536"
    assert first.url == "https://www.rightmove.co.uk/properties/90922536"
    assert first.price_pcm == 2450
    assert first.beds == 2
    assert first.baths == 1
    assert first.property_type == "Apartment"
    assert "Islington" in first.address
    assert first.lat == pytest.approx(51.539922)
    assert first.lng == pytest.approx(-0.121948)
    assert first.available_date == "2026-09-10"
    assert first.agent_name == "Savills Lettings"
    assert first.agent_branch == "Savills Lettings, Islington"
    assert first.listing_reason == "new"
    assert first.first_visible.startswith("2026-07-15")
    assert len(first.images) == 8
    assert not first.let_agreed
    assert first.uid == "rightmove:90922536"


def test_search_all_cards_have_core_fields(search_listings):
    for listing in search_listings:
        assert listing.pid
        assert listing.url
        assert listing.price_pcm and listing.price_pcm > 100
        assert listing.address


def test_detail_enrichment(search_listings):
    listing = search_listings[0]
    enriched = RightmoveAdapter().parse_detail(load("rightmove_detail.html.gz"), listing)
    assert enriched.enriched
    assert enriched.outcode == "N1"
    assert enriched.incode == "0AP"
    assert enriched.furnish_type == "Furnished"
    assert enriched.available_date == "2026-09-10"
    assert enriched.deposit == 2826
    assert enriched.let_type == "Long term"
    assert "Balcony" in enriched.key_features
    assert len(enriched.description) > 500
    assert "<" not in enriched.description  # html stripped
    assert enriched.stations
    assert enriched.stations[0]["name"].endswith("Station")
    assert enriched.agent_name == "Savills"


def test_parse_error_on_unexpected_page(search_listings):
    from flatfind.portals.base import ParseError

    with pytest.raises(ParseError):
        RightmoveAdapter().parse_search("<html><body>Access denied</body></html>")
    with pytest.raises(ParseError):
        RightmoveAdapter().parse_detail("<html><body>Access denied</body></html>", search_listings[1])


def test_email_id_extraction():
    html = (
        '<a href="https://www.rightmove.co.uk/properties/90922536?utm_source=alert">x</a>'
        '<a href="https://www.rightmove.co.uk/properties/12345678#/?channel=RES_LET">y</a>'
        '<a href="https://www.rightmove.co.uk/properties/90922536">dupe</a>'
    )
    assert listing_ids_from_email_html(html) == ["90922536", "12345678"]


def test_key_features_dict_shape_normalized():
    """Regression: live searches can serve keyFeatures as dicts, not strings."""
    from flatfind.portals.rightmove import _feature_texts

    assert _feature_texts(None) == []
    assert _feature_texts(["Balcony", " Bright "]) == ["Balcony", "Bright"]
    assert _feature_texts(
        [{"order": 1, "description": "Loft apartment", "htmlDescription": "x"},
         {"order": 2, "htmlDescription": "Sunlight"},
         {"order": 3}, "Garden", 42]
    ) == ["Loft apartment", "Sunlight", "Garden"]


def test_hard_filter_survives_dict_features():
    from flatfind.config import Filters
    from flatfind.filters import hard_filter
    from flatfind.models import Listing

    listing = Listing(portal="x", pid="1", url="u", price_pcm=1500, beds=1)
    listing.key_features = [{"description": "weird upstream data"}]
    ok, _ = hard_filter(listing, Filters(max_price_pcm=2000, exclude_keywords=["short let"]))
    assert ok
