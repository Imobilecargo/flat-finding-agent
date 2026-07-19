"""LLM plumbing tests with a mocked Anthropic client (no network, no key)."""

from types import SimpleNamespace

from flatfind.config import LLM, Commute, Config, Filters, Outreach, Schedule, Search, Secrets
from flatfind.llm import DRAFT_TOOL, SCORE_TOOL, LLMClient, _listing_block
from flatfind.models import Listing


def make_cfg(tmp_path, **secrets_kw) -> Config:
    cfg = Config(
        home=tmp_path,
        searches=[Search(url="https://stub")],
        filters=Filters(),
        commute=Commute(),
        llm=LLM(),
        outreach=Outreach(enabled=True, your_name="Jas", about_you="Professional couple."),
        schedule=Schedule(),
        secrets=Secrets(**secrets_kw),
        profile_md="I want a balcony.",
    )
    return cfg


def listing() -> Listing:
    return Listing(
        portal="rightmove", pid="1", url="https://x/1", price_pcm=2000, beds=2,
        address="Test St, N1", description="Nice flat with balcony",
        key_features=["Balcony", "Dishwasher"],
        stations=[{"name": "Angel Station", "types": ["UNDERGROUND"], "miles": 0.3}],
    )


class FakeMessages:
    def __init__(self, tool_input):
        self.tool_input = tool_input
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", input=self.tool_input)]
        )


def test_disabled_without_key(tmp_path):
    client = LLMClient(make_cfg(tmp_path))
    assert not client.enabled
    assert client.score_listing(listing()) is None
    assert client.draft_enquiry(listing()) is None


def test_score_listing_plumbing(tmp_path):
    cfg = make_cfg(tmp_path, anthropic_api_key="sk-test")
    client = LLMClient(cfg)
    fake = FakeMessages({"score": 8, "reasons": "Has the balcony.", "red_flags": []})
    client.client = SimpleNamespace(messages=fake)

    verdict = client.score_listing(listing())
    assert verdict["score"] == 8
    call = fake.calls[0]
    assert call["model"] == cfg.llm.filter_model
    assert call["tool_choice"] == {"type": "tool", "name": SCORE_TOOL["name"]}
    # profile reaches the model, cache-marked
    profile_block = call["system"][1]
    assert "balcony" in profile_block["text"].lower()
    assert profile_block["cache_control"] == {"type": "ephemeral"}
    # listing facts reach the model
    assert "£2,000 pcm" in call["messages"][0]["content"]


def test_draft_enquiry_plumbing(tmp_path):
    cfg = make_cfg(tmp_path, anthropic_api_key="sk-test")
    client = LLMClient(cfg)
    fake = FakeMessages({"subject": "2-bed on Test St", "body": "Hello..."})
    client.client = SimpleNamespace(messages=fake)

    draft = client.draft_enquiry(listing())
    assert draft["subject"]
    call = fake.calls[0]
    assert call["model"] == cfg.llm.draft_model
    assert call["tool_choice"] == {"type": "tool", "name": DRAFT_TOOL["name"]}
    content = call["messages"][0]["content"]
    assert "Jas" in content and "Professional couple." in content


def test_listing_block_truncates_description():
    long_listing = listing()
    long_listing.description = "x" * 10_000
    block = _listing_block(long_listing)
    assert len(block) < 4000
