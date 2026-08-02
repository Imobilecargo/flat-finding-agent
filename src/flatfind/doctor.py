"""`flatfind doctor` — verify config, keys, and connectivity before running."""

from __future__ import annotations

import click

from .config import ConfigError, load_config
from .portals.base import adapter_for_url


def _check(label: str, ok: bool | None, detail: str = "") -> bool:
    icon = {True: "✅", False: "❌", None: "➖"}[ok]
    click.echo(f"  {icon} {label}" + (f" — {detail}" if detail else ""))
    return ok is not False


def run_doctor() -> int:
    click.echo("flatfind doctor\n")
    ok = True

    try:
        cfg = load_config()
    except ConfigError as e:
        _check("config", False, str(e))
        return 1
    _check("config", True, f"{cfg.home}")

    click.echo("\nSearches:")
    for search in cfg.searches:
        label = search.label or search.url[:60]
        try:
            adapter = adapter_for_url(search.url)
            if adapter.pollable:
                _check(label, True, f"{adapter.name} adapter")
            else:
                _check(label, None,
                       f"{adapter.name} blocks polling — listings arrive via its"
                       " email alerts to your alerts mailbox")
        except ValueError as e:
            ok = _check(label, False, str(e)) and ok

    s = cfg.secrets
    click.echo("\nKeys and channels:")
    ok = _check(
        "Anthropic API key", bool(s.anthropic_api_key) or None,
        "" if s.anthropic_api_key else "not set — rule-based filtering only, no drafting",
    ) and ok

    if s.telegram_bot_token:
        from .notify import Telegram, TelegramError

        tg = Telegram(s.telegram_bot_token, s.telegram_chat_id)
        try:
            me = tg.api("getMe")
            detail = f"@{me.get('username')}"
            if s.telegram_chat_id:
                _check("Telegram", True, detail)
            else:
                _check("Telegram", False, f"{detail} but TELEGRAM_CHAT_ID not set"
                       " — run `flatfind test-telegram`")
                ok = False
        except (TelegramError, OSError) as e:
            ok = _check("Telegram", False, str(e)) and ok
    else:
        ok = _check("Telegram", False, "TELEGRAM_BOT_TOKEN not set") and ok

    from .commute import CommuteChecker
    commute = CommuteChecker(cfg)
    if cfg.commute.destinations:
        _check("Commute filtering", commute.enabled,
               "" if commute.enabled else "destinations configured but TravelTime keys missing")
        ok = ok and (commute.enabled or True)  # informational, not fatal
    else:
        _check("Commute filtering", None, "no destinations configured")

    from .sender import smtp_configured
    _check("SMTP sending", smtp_configured(cfg) or None,
           "" if smtp_configured(cfg) else "not set — approved drafts become copy-paste text")

    from .email_ingest import imap_configured
    _check("Alert-mailbox canary", imap_configured(cfg) or None,
           "" if imap_configured(cfg) else "not set — polling is the only discovery channel")

    from .discovery import EmailDiscovery
    from .http import PoliteSession
    from .store import Store
    store = Store(cfg.db_path)
    disco = EmailDiscovery(cfg, store, PoliteSession())
    _check("Agency-email discovery", disco.enabled or None,
           "" if disco.enabled else "no search key — drafts use portal deep-links")

    from .notion import NotionSync
    notion = NotionSync(cfg)
    _check("Notion pipeline sync", notion.enabled or None,
           "" if notion.enabled else "not set — no NOTION_API_KEY/NOTION_DATABASE_ID")

    click.echo("\nPortal reachability (one polite request each):")
    session = PoliteSession(artifacts_dir=cfg.artifacts_dir)
    tested: set[str] = set()
    for search in cfg.searches:
        try:
            adapter = adapter_for_url(search.url)
        except ValueError:
            continue
        if adapter.name in tested or not adapter.pollable:
            continue
        tested.add(adapter.name)
        try:
            cards = adapter.poll(search.url, session)
            ok = _check(adapter.name, True, f"{len(cards)} listings parsed") and ok
        except Exception as e:
            ok = _check(adapter.name, False, str(e)[:120]) and ok

    store.close()
    click.echo("\nAll good — run `flatfind run`." if ok else
               "\nFix the ❌ items above, then re-run `flatfind doctor`.")
    return 0 if ok else 1
