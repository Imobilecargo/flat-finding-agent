"""Notion sync: create-once, advance-only-from-New, never touch user stages."""

import flatfind.notion as notion_mod
from flatfind.notion import NotionSync

from .test_pipeline import card, make_cfg


class FakeNotion:
    """Intercepts requests to api.notion.com and records calls."""

    def __init__(self, existing_status=None):
        self.existing_status = existing_status  # None = page doesn't exist
        self.created = []
        self.patched = []

    def install(self, monkeypatch):
        monkeypatch.setattr(notion_mod.requests, "post", self._post)
        monkeypatch.setattr(notion_mod.requests, "patch", self._patch)

    def _resp(self, payload):
        class R:
            def __init__(self, data):
                self._data = data

            def raise_for_status(self):
                pass

            def json(self):
                return self._data

        return R(payload)

    def _post(self, url, headers=None, json=None, timeout=None):
        if url.endswith("/query"):
            if self.existing_status is None:
                return self._resp({"results": []})
            return self._resp({
                "results": [{
                    "id": "page-1",
                    "properties": {"Status": {"select": {"name": self.existing_status}}},
                }]
            })
        self.created.append(json)
        return self._resp({"id": "new-page"})

    def _patch(self, url, headers=None, json=None, timeout=None):
        self.patched.append(json)
        return self._resp({})


def sync(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg.secrets.notion_api_key = "secret"
    cfg.secrets.notion_database_id = "db-1"
    return NotionSync(cfg)


def test_disabled_without_keys(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    s = NotionSync(cfg)
    assert not s.enabled
    fake = FakeNotion()
    fake.install(monkeypatch)
    s.listing_new(card("1"))  # must be a no-op, no requests
    assert fake.created == []


def test_creates_row_once(tmp_path, monkeypatch):
    s = sync(tmp_path)
    fake = FakeNotion(existing_status=None)
    fake.install(monkeypatch)
    listing = card("1", price=1800)
    listing.score = 8
    listing.score_reasons = "Great light."
    s.listing_new(listing)
    assert len(fake.created) == 1
    props = fake.created[0]["properties"]
    assert props["Status"]["select"]["name"] == "New"
    assert props["Listing UID"]["rich_text"][0]["text"]["content"] == "stub:1"
    assert "£1,800" in props["Flat"]["title"][0]["text"]["content"]

    # Already exists -> no duplicate row.
    fake2 = FakeNotion(existing_status="New")
    fake2.install(monkeypatch)
    s.listing_new(listing)
    assert fake2.created == []


def test_advances_only_from_new(tmp_path, monkeypatch):
    s = sync(tmp_path)
    fake = FakeNotion(existing_status="New")
    fake.install(monkeypatch)
    s.listing_outreach_sent("stub:1", "a@b.com")
    assert fake.patched[0]["properties"]["Status"]["select"]["name"] == "Outreach sent"
    assert fake.patched[0]["properties"]["Agent email"]["email"] == "a@b.com"


def test_never_touches_user_progressed_rows(tmp_path, monkeypatch):
    s = sync(tmp_path)
    for user_stage in ("Viewing scheduled", "Applied", "Closed", "Outreach sent"):
        fake = FakeNotion(existing_status=user_stage)
        fake.install(monkeypatch)
        s.listing_outreach_sent("stub:1", None)
        s.listing_closed("stub:1")
        assert fake.patched == [], f"must not touch a row at {user_stage!r}"


def test_notion_down_never_raises(tmp_path, monkeypatch):
    s = sync(tmp_path)

    def boom(*a, **kw):
        raise notion_mod.requests.ConnectionError("down")

    monkeypatch.setattr(notion_mod.requests, "post", boom)
    s.listing_new(card("9"))  # swallowed + logged
    s.listing_outreach_sent("stub:9", None)
