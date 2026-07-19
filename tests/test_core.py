"""Unit tests: store, hard filters, geo, email extraction, discovery helpers."""

from flatfind.config import Filters
from flatfind.discovery import decode_cf_email, extract_emails
from flatfind.email_ingest import extract_listing_refs
from flatfind.filters import hard_filter
from flatfind.geo import point_in_geojson
from flatfind.models import Listing
from flatfind.store import Store


def make_listing(**kw) -> Listing:
    base = dict(
        portal="rightmove",
        pid="1",
        url="https://www.rightmove.co.uk/properties/1",
        price_pcm=2000,
        beds=2,
        address="Test Street, London, N1",
    )
    base.update(kw)
    return Listing(**base)


# -- store ----------------------------------------------------------------


def test_store_dedup_and_status(tmp_path):
    store = Store(tmp_path / "test.db")
    listing = make_listing()
    assert store.unseen([listing.uid]) == {listing.uid}
    store.upsert_listing(listing, status="notified")
    assert store.is_seen(listing.uid)
    assert store.unseen([listing.uid, "rightmove:2"]) == {"rightmove:2"}

    store.set_status(listing.uid, "sent")
    row = store.recent_listings(1)[0]
    assert row["status"] == "sent"

    back = store.get_listing(listing.uid)
    assert back.price_pcm == 2000
    assert back.uid == listing.uid
    store.close()


def test_store_drafts_roundtrip(tmp_path):
    store = Store(tmp_path / "test.db")
    listing = make_listing()
    store.upsert_listing(listing)
    draft_id = store.create_draft(listing.uid, "a@b.com", "Subject", "Body")
    draft = store.get_draft(draft_id)
    assert draft["status"] == "pending"
    assert len(store.pending_drafts()) == 1
    store.update_draft(draft_id, status="sent", body="Edited")
    draft = store.get_draft(draft_id)
    assert draft["status"] == "sent"
    assert draft["body"] == "Edited"
    assert store.pending_drafts() == []
    store.close()


def test_store_agency_email_cache(tmp_path):
    store = Store(tmp_path / "test.db")
    assert store.get_agency_email("rightmove:x") is None
    store.save_agency_email("rightmove:x", "X Lettings", "info@x.co.uk", "https://x.co.uk")
    assert store.get_agency_email("rightmove:x") == "info@x.co.uk"
    store.save_agency_email("rightmove:y", "Y Lettings", "", None)  # cached negative
    assert store.get_agency_email("rightmove:y") == ""
    store.close()


# -- filters --------------------------------------------------------------


def test_hard_filter_price_and_beds():
    f = Filters(max_price_pcm=2500, min_price_pcm=1000, min_beds=1, max_beds=2)
    ok, _ = hard_filter(make_listing(), f)
    assert ok
    ok, reasons = hard_filter(make_listing(price_pcm=2600), f)
    assert not ok and "max" in reasons[0]
    ok, reasons = hard_filter(make_listing(price_pcm=500), f)
    assert not ok and "scam" in reasons[0]
    ok, _ = hard_filter(make_listing(beds=3), f)
    assert not ok


def test_hard_filter_let_agreed_and_keywords():
    f = Filters(exclude_keywords=["short let"])
    ok, _ = hard_filter(make_listing(let_agreed=True), f)
    assert not ok
    ok, reasons = hard_filter(
        make_listing(description="Fantastic SHORT LET opportunity"), f
    )
    assert not ok and "short let" in reasons[0]


def test_hard_filter_furnished_and_date():
    from datetime import date, timedelta

    f = Filters(furnished="furnished", available_within_days=30)
    soon = (date.today() + timedelta(days=10)).isoformat()
    far = (date.today() + timedelta(days=90)).isoformat()
    ok, _ = hard_filter(make_listing(furnish_type="Furnished", available_date=soon), f)
    assert ok
    ok, _ = hard_filter(make_listing(furnish_type="Unfurnished"), f)
    assert not ok
    ok, _ = hard_filter(make_listing(furnish_type="Furnished or unfurnished"), f)
    assert ok  # flexible listings pass either preference
    ok, reasons = hard_filter(make_listing(available_date=far), f)
    assert not ok and "not available until" in reasons[0]


# -- geo ------------------------------------------------------------------

SQUARE = {  # 1x1 degree square around (51.5, -0.1), with a hole in the middle
    "type": "Polygon",
    "coordinates": [
        [[-0.6, 51.0], [0.4, 51.0], [0.4, 52.0], [-0.6, 52.0], [-0.6, 51.0]],
        [[-0.2, 51.4], [0.0, 51.4], [0.0, 51.6], [-0.2, 51.6], [-0.2, 51.4]],
    ],
}


def test_point_in_polygon_with_hole():
    assert point_in_geojson(51.2, -0.3, SQUARE)  # inside outer ring
    assert not point_in_geojson(51.5, -0.1, SQUARE)  # inside the hole
    assert not point_in_geojson(53.0, -0.1, SQUARE)  # outside entirely


def test_point_in_feature_collection():
    fc = {"type": "FeatureCollection",
          "features": [{"type": "Feature", "geometry": SQUARE, "properties": {}}]}
    assert point_in_geojson(51.2, -0.3, fc)
    mp = {"type": "MultiPolygon", "coordinates": [SQUARE["coordinates"]]}
    assert point_in_geojson(51.2, -0.3, mp)
    assert not point_in_geojson(51.5, -0.1, mp)


# -- email ingest ---------------------------------------------------------


def test_extract_listing_refs():
    html = (
        '<a href="https://www.rightmove.co.uk/properties/90922536?utm=x">a</a>'
        '<a href="https://www.rightmove.co.uk/properties/90922536">dupe</a>'
    )
    assert extract_listing_refs(html, "rightmove") == ["90922536"]
    html = '<a href="https://www.zoopla.co.uk/to-rent/details/71495487/?src=alert">b</a>'
    assert extract_listing_refs(html, "zoopla") == ["71495487"]


# -- discovery ------------------------------------------------------------


def test_decode_cf_email():
    # "info@example.com" XORed with key 0x42, Cloudflare-style
    plain = "info@example.com"
    key = 0x42
    encoded = f"{key:02x}" + "".join(f"{ord(c) ^ key:02x}" for c in plain)
    assert decode_cf_email(encoded) == plain
    assert decode_cf_email("zz") is None


def test_extract_emails_prefers_clean_addresses():
    html = """
    <a href="mailto:lettings@acme.co.uk?subject=hi">Email us</a>
    <p>Or careers@acme.co.uk / noreply@acme.co.uk</p>
    <span>general enquiries: info@acme.co.uk</span>
    """
    emails = extract_emails(html)
    assert "lettings@acme.co.uk" in emails
    assert "info@acme.co.uk" in emails
    assert "noreply@acme.co.uk" not in emails
    assert "careers@acme.co.uk" not in emails
