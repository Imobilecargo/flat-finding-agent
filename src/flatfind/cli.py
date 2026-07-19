"""The flatfind CLI: init, run, doctor, status, test-telegram."""

from __future__ import annotations

import importlib.resources
import logging
import shutil
import sys

import click

from . import __version__
from .config import ConfigError, home_dir, load_config
from .portals.base import load_adapters

log = logging.getLogger("flatfind")


def _setup_logging(verbose: bool) -> None:
    if sys.platform == "win32":
        # Emoji in output vs. legacy cp1252 consoles.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError):
                pass
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


@click.group()
@click.version_option(__version__)
@click.option("-v", "--verbose", is_flag=True, help="Debug logging.")
def main(verbose: bool) -> None:
    """Flat-finding Agent — watches UK rental portals, alerts you on Telegram,
    and drafts enquiries you approve before anything is sent."""
    _setup_logging(verbose)
    load_adapters()


@main.command()
def init() -> None:
    """Create ~/.flatfind with example config, profile and .env."""
    home = home_dir()
    home.mkdir(parents=True, exist_ok=True)
    examples = importlib.resources.files("flatfind") / "examples"
    created = []
    for src_name, dst_name in [
        ("config.example.yaml", "config.yaml"),
        ("profile.example.md", "profile.md"),
        ("env.example", ".env"),
    ]:
        dst = home / dst_name
        if dst.exists():
            continue
        with importlib.resources.as_file(examples / src_name) as src:
            shutil.copy(src, dst)
        created.append(dst_name)
    if created:
        click.echo(f"Created {', '.join(created)} in {home}")
    else:
        click.echo(f"{home} already set up — nothing overwritten.")
    click.echo(
        "\nNext steps:\n"
        f"  1. Edit {home}/config.yaml  — paste your portal search URLs\n"
        f"  2. Edit {home}/profile.md   — describe your ideal flat\n"
        f"  3. Edit {home}/.env         — add your keys (Telegram + Anthropic to start)\n"
        "  4. flatfind doctor\n"
        "  5. flatfind run"
    )


@main.command()
@click.option("--once", is_flag=True, help="One cycle then exit (for cron/Task Scheduler).")
def run(once: bool) -> None:
    """Run the agent (leave it running; Ctrl-C to stop)."""
    from .scheduler import run_loop, run_once

    try:
        cfg = load_config()
    except ConfigError as e:
        raise click.ClickException(str(e))
    if once:
        count = run_once(cfg)
        click.echo(f"Cycle complete: {count} new listing(s) processed.")
    else:
        run_loop(cfg)


@main.command()
def doctor() -> None:
    """Check config, keys, and connectivity."""
    from .doctor import run_doctor

    sys.exit(run_doctor())


@main.command()
def status() -> None:
    """Show recent listings and pending drafts."""
    import datetime as dt

    from .models import Listing
    from .store import Store

    try:
        cfg = load_config()
    except ConfigError as e:
        raise click.ClickException(str(e))
    store = Store(cfg.db_path)
    rows = store.recent_listings(15)
    if not rows:
        click.echo("No listings seen yet.")
        return
    click.echo(f"{'when':<12} {'status':<13} {'score':<6} listing")
    for r in rows:
        listing = Listing.from_json(r["data"])
        when = dt.datetime.fromtimestamp(r["first_seen"]).strftime("%d %b %H:%M")
        score = r["score"] if r["score"] is not None else "-"
        click.echo(f"{when:<12} {r['status']:<13} {score!s:<6} {listing.one_line()[:80]}")
    pending = store.pending_drafts()
    if pending:
        click.echo(f"\n{len(pending)} draft(s) awaiting your approval in Telegram.")
    store.close()


@main.command("test-telegram")
def test_telegram() -> None:
    """Send a test message to your Telegram."""
    from .notify import Telegram, TelegramError

    try:
        cfg = load_config()
    except ConfigError as e:
        raise click.ClickException(str(e))
    s = cfg.secrets
    if not s.telegram_bot_token:
        raise click.ClickException("TELEGRAM_BOT_TOKEN is not set in .env")
    tg = Telegram(s.telegram_bot_token, s.telegram_chat_id)
    if not s.telegram_chat_id:
        click.echo("TELEGRAM_CHAT_ID not set. Message your bot on Telegram, then re-run:")
        try:
            updates = tg.get_updates(None, timeout=0)
        except TelegramError as e:
            raise click.ClickException(f"Telegram API error: {e}")
        chats = {
            str(u["message"]["chat"]["id"]): u["message"]["chat"].get(
                "first_name", u["message"]["chat"].get("title", "?")
            )
            for u in updates
            if "message" in u
        }
        if chats:
            for cid, name in chats.items():
                click.echo(f"  seen chat: {name} → TELEGRAM_CHAT_ID={cid}")
        else:
            click.echo("  (no messages seen yet — send your bot a 'hi' first)")
        return
    try:
        tg.send_text("👋 flatfind is connected. You'll get new matches here.")
    except TelegramError as e:
        raise click.ClickException(f"Telegram API error: {e}")
    click.echo("Sent — check your Telegram.")


if __name__ == "__main__":
    main()
