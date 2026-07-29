"""Chat command routing: overrides, pause/resume, profile notes, LLM interpretation."""

import time

from flatfind import chat
from flatfind.store import Store

from .test_pipeline import StubTelegram, card, make_cfg


class StubLLM:
    """Stands in for LLMClient: returns a canned interpretation."""

    def __init__(self, result):
        self.result = result
        self.asked: list[tuple[str, str]] = []
        self.enabled = True

    def interpret_command(self, text, context):
        self.asked.append((text, context))
        return self.result


def setup(tmp_path):
    cfg = make_cfg(tmp_path)
    store = Store(cfg.db_path)
    return cfg, store, StubTelegram()


def last_text(telegram) -> str:
    texts = [t for kind, t in telegram.sent if kind == "text"]
    assert texts, "no reply was sent"
    return texts[-1]


def test_override_set_apply_and_clear(tmp_path):
    cfg, store, tg = setup(tmp_path)
    assert cfg.filters.max_price_pcm == 2500

    reply = chat.set_override(cfg, store, "max_price_pcm", 2700)
    assert "2,700" in reply
    assert cfg.filters.max_price_pcm == 2700  # immediate

    # A fresh config (like a restarted process) picks the override up from the DB.
    cfg2 = make_cfg(tmp_path)
    active = chat.apply_overrides(cfg2, store)
    assert active == {"max_price_pcm": 2700}
    assert cfg2.filters.max_price_pcm == 2700

    reply = chat.clear_overrides(cfg2, store)
    assert "max price pcm" in reply
    assert chat.apply_overrides(make_cfg(tmp_path), store) == {}
    store.close()


def test_override_rejects_out_of_range(tmp_path):
    cfg, store, _ = setup(tmp_path)
    reply = chat.set_override(cfg, store, "max_price_pcm", 9)
    assert "out of range" in reply
    assert cfg.filters.max_price_pcm == 2500
    assert store.get_kv("override:max_price_pcm") is None
    store.close()


def test_pause_resume(tmp_path):
    cfg, store, _ = setup(tmp_path)
    assert not chat.is_paused(store)
    chat.pause(store, 2)
    assert chat.is_paused(store)
    until = float(store.get_kv("paused_until"))
    assert abs(until - (time.time() + 2 * 3600)) < 60
    chat.resume(store)
    assert not chat.is_paused(store)
    store.close()


def test_duration_parsing():
    assert chat._parse_duration("2h") == 2
    assert chat._parse_duration("30m") == 0.5
    assert chat._parse_duration("3d") == 72
    assert chat._parse_duration("") == 24  # default
    assert chat._parse_duration("nonsense") == 24


def test_slash_commands_work_without_llm(tmp_path):
    cfg, store, tg = setup(tmp_path)
    chat.handle_text(cfg, store, tg, "/status")
    assert "Watching 1 search(es)" in last_text(tg)
    chat.handle_text(cfg, store, tg, "/pause 2h")
    assert "Paused" in last_text(tg)
    chat.handle_text(cfg, store, tg, "/status")
    assert "Paused" in last_text(tg)
    chat.handle_text(cfg, store, tg, "/resume")
    assert "Resumed" in last_text(tg)
    chat.handle_text(cfg, store, tg, "/help")
    assert "/pause" in last_text(tg)
    store.close()


def test_free_text_without_llm_key_gets_fallback(tmp_path):
    cfg, store, tg = setup(tmp_path)

    class Disabled:
        enabled = False

    chat.handle_text(cfg, store, tg, "raise my max to 2700", llm=Disabled())
    assert "ANTHROPIC_API_KEY" in last_text(tg)
    assert cfg.filters.max_price_pcm == 2500
    store.close()


def test_free_text_set_filter_via_llm(tmp_path):
    cfg, store, tg = setup(tmp_path)
    llm = StubLLM({"command": "set_filter", "field": "max_price_pcm", "value": 2700})
    chat.handle_text(cfg, store, tg, "raise my max rent to £2.7k", llm=llm)
    assert cfg.filters.max_price_pcm == 2700
    assert store.get_kv("override:max_price_pcm") == "2700"
    assert "2,700" in last_text(tg)
    # The message and live config context reached the interpreter.
    assert "2.7k" in llm.asked[0][0]
    assert "max_price_pcm=2500" in llm.asked[0][1]
    store.close()


def test_free_text_query_listings(tmp_path):
    cfg, store, tg = setup(tmp_path)
    good = card("1", price=2100)
    good.score = 9
    store.upsert_listing(good, status="notified")
    bad = card("2", price=1900)
    bad.score = 3
    store.upsert_listing(bad, status="notified")
    hidden = card("3", price=1500)
    store.upsert_listing(hidden, status="filtered_out")

    llm = StubLLM({"command": "query_listings", "count": 5, "min_score": 6})
    chat.handle_text(cfg, store, tg, "anything good today?", llm=llm)
    reply = last_text(tg)
    assert "9/10" in reply and "stub/1" in reply  # the strong match shows
    assert "3/10" not in reply and "stub/2" not in reply  # below min_score
    store.close()


def test_profile_note_appends_and_updates_cfg(tmp_path):
    cfg, store, tg = setup(tmp_path)
    (tmp_path / "profile.md").write_text("# What I want\n- light\n", encoding="utf-8")
    llm = StubLLM({"command": "add_profile_note", "note": "I hate ground-floor flats"})
    chat.handle_text(cfg, store, tg, "note: no ground floor places", llm=llm)
    content = (tmp_path / "profile.md").read_text(encoding="utf-8")
    assert chat.PROFILE_MARKER in content
    assert "I hate ground-floor flats" in content
    assert "I hate ground-floor flats" in cfg.profile_md  # scoring sees it immediately
    # Second note doesn't duplicate the marker.
    chat.handle_text(cfg, store, tg, "note again", llm=StubLLM(
        {"command": "add_profile_note", "note": "second note"}
    ))
    assert (tmp_path / "profile.md").read_text(encoding="utf-8").count(chat.PROFILE_MARKER) == 1
    store.close()


def test_reply_command_is_escaped_and_capped(tmp_path):
    cfg, store, tg = setup(tmp_path)
    llm = StubLLM({"command": "reply", "text": "<b>hi</b> " + "x" * 3000})
    chat.handle_text(cfg, store, tg, "what can you do?", llm=llm)
    reply = last_text(tg)
    assert "&lt;b&gt;" in reply  # html escaped
    assert len(reply) <= 1600
    store.close()


def test_pipeline_applies_overrides_each_cycle(tmp_path):
    from flatfind.pipeline import Pipeline

    cfg, store, tg = setup(tmp_path)
    chat.set_override(cfg, store, "max_price_pcm", 1000)

    fresh_cfg = make_cfg(tmp_path)  # simulates restart: file config says 2500
    pipeline = Pipeline(fresh_cfg, store, session=None, telegram=tg)
    pipeline.run_cycle()  # the stub URL matches no adapter, so the cycle no-ops safely
    assert fresh_cfg.filters.max_price_pcm == 1000  # override applied at cycle start
    store.close()
