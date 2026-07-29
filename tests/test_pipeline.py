"""Pipeline smoke test with a stub adapter, stub Telegram, and no network/LLM."""

import gzip
from pathlib import Path

from flatfind.config import (
    LLM,
    Commute,
    Config,
    Filters,
    Outreach,
    Schedule,
    Search,
    Secrets,
)
from flatfind.models import Listing
from flatfind.pipeline import Pipeline
from flatfind.portals.base import ParseError, PortalAdapter
from flatfind.portals.rightmove import RightmoveAdapter
from flatfind.store import Store

FIXTURES = Path(__file__).parent / "fixtures"


class StubAdapter(PortalAdapter):
    name = "stub"

    def __init__(self, cards):
        self.cards = cards
        self.enriched: list[str] = []

    @classmethod
    def matches(cls, url):
        return True

    def poll(self, search_url, session):
        return self.cards

    def enrich(self, listing, session):
        self.enriched.append(listing.pid)
        listing.enriched = True
        return listing


class StubTelegram:
    def __init__(self):
        self.sent: list[tuple] = []

    def send_listing_alert(self, listing):
        self.sent.append(("alert", listing.uid))
        return {"message_id": len(self.sent)}

    def send_draft_approval(self, draft_id, listing, subject, body, to_email):
        self.sent.append(("draft", draft_id))
        return {"message_id": len(self.sent)}

    def send_text(self, text, **kw):
        self.sent.append(("text", text))
        return {"message_id": len(self.sent)}


def make_cfg(tmp_path, **overrides) -> Config:
    defaults = dict(
        home=tmp_path,
        searches=[Search(url="https://stub", label="stub search")],
        filters=Filters(max_price_pcm=2500),
        commute=Commute(),
        llm=LLM(),
        outreach=Outreach(),
        schedule=Schedule(),
        secrets=Secrets(),
        profile_md="",
    )
    defaults.update(overrides)
    cfg = Config(**defaults)
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def card(pid: str, price: int = 2000) -> Listing:
    return Listing(
        portal="stub", pid=pid, url=f"https://stub/{pid}", price_pcm=price,
        beds=2, address=f"Flat {pid}, London",
    )


def run_pipeline_once(cfg, store, adapter, telegram):
    pipeline = Pipeline(cfg, store, session=None, telegram=telegram)
    # monkeypatch-free: substitute the adapter resolution
    pipeline._poll_search_orig = pipeline._poll_search

    def _poll(url, label):
        cards = adapter.poll(url, None)
        new = store.unseen([c.uid for c in cards])
        fresh = [c for c in cards if c.uid in new]
        for c in reversed(fresh):
            pipeline._process_new(c, adapter)
        return len(fresh)

    pipeline._poll_search = _poll
    return pipeline.run_cycle()


def test_pipeline_dedupes_and_notifies(tmp_path):
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    adapter = StubAdapter([card("1"), card("2", price=3000)])
    telegram = StubTelegram()

    count = run_pipeline_once(cfg, store, adapter, telegram)
    assert count == 2
    # card 2 is over budget: filtered, no alert
    alerts = [s for s in telegram.sent if s[0] == "alert"]
    assert alerts == [("alert", "stub:1")]
    assert store.get_listing("stub:1").enriched

    # second cycle: nothing new, nothing re-sent
    count = run_pipeline_once(cfg, store, adapter, telegram)
    assert count == 0
    assert len([s for s in telegram.sent if s[0] == "alert"]) == 1
    store.close()


def test_pipeline_survives_broken_adapter(tmp_path):
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)

    class BrokenAdapter(StubAdapter):
        def poll(self, search_url, session):
            raise ParseError("markup changed")

    class ArtifactSession:
        def save_artifact(self, name, content):
            return None

    telegram = StubTelegram()
    pipeline = Pipeline(cfg, store, session=ArtifactSession(), telegram=telegram)
    broken = BrokenAdapter([])

    import flatfind.pipeline as pmod
    orig = pmod.adapter_for_url
    pmod.adapter_for_url = lambda url: broken
    try:
        count = pipeline.run_cycle()
    finally:
        pmod.adapter_for_url = orig
    assert count == 0
    warnings = [s for s in telegram.sent if s[0] == "text"]
    assert warnings and "adapter" in warnings[0][1]
    # cooldown: second cycle doesn't re-warn
    pmod.adapter_for_url = lambda url: broken
    try:
        pipeline.run_cycle()
    finally:
        pmod.adapter_for_url = orig
    assert len([s for s in telegram.sent if s[0] == "text"]) == 1
    store.close()


def test_pipeline_enrich_failure_still_notifies(tmp_path):
    """A listing whose detail page breaks should still alert with card data."""
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)

    class EnrichFails(StubAdapter):
        def enrich(self, listing, session):
            raise ParseError("detail markup changed")

    class ArtifactSession:
        def save_artifact(self, name, content):
            return None

    adapter = EnrichFails([card("9")])
    telegram = StubTelegram()
    pipeline = Pipeline(cfg, store, session=ArtifactSession(), telegram=telegram)
    pipeline._process_new(card("9"), adapter)
    assert ("alert", "stub:9") in telegram.sent
    store.close()


def test_end_to_end_with_real_rightmove_fixture(tmp_path):
    """Full flow: real fixture HTML -> adapter -> filters -> store -> telegram."""
    cfg = make_cfg(tmp_path, filters=Filters(max_price_pcm=2500, min_beds=1))
    store = Store(cfg.db_path)
    telegram = StubTelegram()

    with gzip.open(FIXTURES / "rightmove_search.html.gz", "rt", encoding="utf-8") as f:
        cards = RightmoveAdapter().parse_search(f.read())

    pipeline = Pipeline(cfg, store, session=None, telegram=telegram)
    adapter = StubAdapter([])  # enrichment is a no-op stub
    new = store.unseen([c.uid for c in cards])
    for c in [c for c in cards if c.uid in new]:
        pipeline._process_new(c, adapter)

    alerts = [s for s in telegram.sent if s[0] == "alert"]
    assert len(alerts) > 0
    statuses = {r["status"] for r in store.recent_listings(30)}
    assert statuses <= {"notified", "filtered_out"}
    # every card over £2500 was filtered
    for row in store.recent_listings(30):
        listing = Listing.from_json(row["data"])
        if listing.price_pcm and listing.price_pcm > 2500:
            assert row["status"] == "filtered_out"
    store.close()


def test_failed_alert_is_retried_next_cycle(tmp_path):
    """Review fix: a Telegram outage must not silently swallow a matching flat."""
    from flatfind.notify import TelegramError

    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)

    class FlakyTelegram(StubTelegram):
        def __init__(self):
            super().__init__()
            self.fail = True

        def send_listing_alert(self, listing):
            if self.fail:
                raise TelegramError("sendMessage: ConnectionError")
            return super().send_listing_alert(listing)

    telegram = FlakyTelegram()
    pipeline = Pipeline(cfg, store, session=None, telegram=telegram)
    adapter = StubAdapter([])

    pipeline._process_new(card("7"), adapter)
    assert store.recent_listings(1)[0]["status"] == "notify_failed"
    assert not [s for s in telegram.sent if s[0] == "alert"]

    # network back: the retry pass at cycle start delivers and flips the status
    telegram.fail = False
    pipeline._retry_undelivered()
    assert ("alert", "stub:7") in telegram.sent
    assert store.recent_listings(1)[0]["status"] == "notified"
    store.close()


def test_undelivered_draft_card_is_resent(tmp_path):
    """Review fix: a draft whose approval card never reached Telegram is re-sent."""
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    listing = card("8")
    store.upsert_listing(listing, status="drafted")
    draft_id = store.create_draft(listing.uid, "a@b.com", "Subj", "Body")  # tg_message_id NULL

    telegram = StubTelegram()
    pipeline = Pipeline(cfg, store, session=None, telegram=telegram)
    pipeline._retry_undelivered()
    assert ("draft", draft_id) in telegram.sent
    assert store.get_draft(draft_id)["tg_message_id"] is not None
    # a second pass must not re-send it again
    pipeline._retry_undelivered()
    assert len([s for s in telegram.sent if s[0] == "draft"]) == 1
    store.close()


def test_email_sourced_zoopla_listing_is_not_a_canary_warning(tmp_path):
    """Review fix: Zoopla arriving by email is the normal channel, not adapter rot."""
    import flatfind.pipeline as pmod

    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    telegram = StubTelegram()
    pipeline = Pipeline(cfg, store, session=None, telegram=telegram)

    class EmailOnlyAdapter(StubAdapter):
        name = "zooplaish"
        pollable = False

    adapter = EmailOnlyAdapter([])
    orig_poll, orig_adapter = pmod.poll_alert_mailbox, pmod.adapter_for_url
    pmod.poll_alert_mailbox = lambda cfg_, store_: (
        [("zooplaish", "42", "https://z/42")], None,
    )
    pmod.adapter_for_url = lambda url: adapter
    try:
        count = pipeline._check_alert_mailbox()
    finally:
        pmod.poll_alert_mailbox, pmod.adapter_for_url = orig_poll, orig_adapter

    assert count == 1
    warnings = [s for s in telegram.sent if s[0] == "text"]
    assert warnings == []  # no false "adapter may be missing results"
    assert ("alert", "zooplaish:42") in telegram.sent
    store.close()


def test_card_level_rejection_skips_enrichment(tmp_path):
    """Over-budget cards must not cost a detail-page fetch (OpenRent ignores
    URL filter params, so most of its cards die at the pre-check)."""
    cfg = make_cfg(tmp_path)  # max_price_pcm=2500
    store = Store(cfg.db_path)
    pipeline = Pipeline(cfg, store, session=None, telegram=StubTelegram())
    adapter = StubAdapter([])
    over_budget = card("50", price=5500)
    pipeline._process_new(over_budget, adapter)
    assert adapter.enriched == []  # no fetch spent
    assert store.recent_listings(1)[0]["status"] == "filtered_out"
    store.close()


def test_get_updates_no_kwarg_collision(monkeypatch):
    """Regression: getUpdates passes `timeout` as a Telegram API param AND an
    HTTP timeout — the two must not collide (TypeError in production)."""
    import flatfind.notify as notify

    captured = {}

    def fake_post(url, json=None, timeout=None):
        captured["json"], captured["timeout"] = json, timeout

        class R:
            def json(self):
                return {"ok": True, "result": []}

        return R()

    monkeypatch.setattr(notify.requests, "post", fake_post)
    tg = notify.Telegram("tok", "42")
    assert tg.get_updates(offset=None, timeout=25) == []
    assert captured["json"]["timeout"] == 25   # Telegram long-poll param
    assert captured["timeout"] == 35           # HTTP timeout = long-poll + 10
