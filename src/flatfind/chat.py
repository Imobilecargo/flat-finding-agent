"""Natural-language + slash commands over Telegram.

Free text to the bot ("raise my max to £2,700", "anything good today?",
"pause until Monday") is interpreted by the small model into a fixed command
set; /status, /pause, /resume, /reset, /help work deterministically with no
API key. Filter changes are stored as OVERRIDES in SQLite — the user's
config.yaml is never rewritten — and applied at the start of every cycle.
Only the configured TELEGRAM_CHAT_ID ever gets a response (enforced upstream
in approvals._authorized).
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from datetime import datetime

from .config import Config
from .llm import LLMClient
from .notify import Telegram
from .store import Store

log = logging.getLogger("flatfind.chat")

OVERRIDE_PREFIX = "override:"
OVERRIDABLE = {
    "max_price_pcm": (100, 50_000),
    "min_price_pcm": (0, 50_000),
    "min_beds": (0, 10),
    "max_beds": (0, 10),
}
PAUSE_KEY = "paused_until"
MAX_PAUSE_HOURS = 24 * 30
PROFILE_MARKER = "## Notes added from Telegram"

HELP = (
    "<b>flatfind</b> — talk to me in plain English or use:\n"
    "/status — what I'm doing, active overrides, recent matches\n"
    "/pause [2h|1d] — stop polling (default 24h); buttons keep working\n"
    "/resume — start polling again\n"
    "/reset — clear filter overrides, back to config.yaml\n\n"
    "Things that work as plain text: \"raise my max rent to £2700\","
    " \"only 2 beds from now\", \"anything good today?\","
    " \"note: I hate ground-floor flats\", \"pause until tomorrow\"."
)

DURATION_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([hmd]?)$", re.I)


# -- overrides ------------------------------------------------------------


def apply_overrides(cfg: Config, store: Store) -> dict[str, int]:
    """Mutate cfg.filters from stored overrides; returns the active set."""
    active: dict[str, int] = {}
    for field in OVERRIDABLE:
        raw = store.get_kv(OVERRIDE_PREFIX + field)
        if raw is None:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        setattr(cfg.filters, field, value)
        active[field] = value
    return active


def set_override(cfg: Config, store: Store, field: str, value: int) -> str:
    if field not in OVERRIDABLE:
        return f"I can't change {field} from chat."
    lo, hi = OVERRIDABLE[field]
    if not (lo <= value <= hi):
        return f"{value} looks out of range for {field} ({lo}–{hi})."
    store.set_kv(OVERRIDE_PREFIX + field, str(int(value)))
    setattr(cfg.filters, field, int(value))
    store.log("override_set", None, {field: value})
    pretty = f"£{value:,}" if "price" in field else str(value)
    return (
        f"Done — {field.replace('_', ' ')} is now <b>{pretty}</b> (takes effect"
        " next cycle). This overrides config.yaml; /reset reverts."
    )


def clear_overrides(cfg: Config, store: Store) -> str:
    cleared = []
    for field in OVERRIDABLE:
        if store.get_kv(OVERRIDE_PREFIX + field) is not None:
            store.set_kv(OVERRIDE_PREFIX + field, None)
            cleared.append(field)
    if not cleared:
        return "No overrides were active — you're already on config.yaml values."
    store.log("overrides_cleared", None, {"fields": cleared})
    return (
        "Cleared: " + ", ".join(f.replace("_", " ") for f in cleared)
        + ". Back to config.yaml values from the next cycle (restart picks them up exactly)."
    )


# -- pause ----------------------------------------------------------------


def pause(store: Store, hours: float) -> str:
    hours = max(0.1, min(float(hours), MAX_PAUSE_HOURS))
    until = time.time() + hours * 3600
    store.set_kv(PAUSE_KEY, str(until))
    store.log("paused", None, {"hours": hours})
    stamp = datetime.fromtimestamp(until).strftime("%a %H:%M")
    return (
        f"⏸ Paused — no portal polling until <b>{stamp}</b> (or /resume)."
        " Draft buttons and chat keep working."
    )


def resume(store: Store) -> str:
    was = is_paused(store)
    store.set_kv(PAUSE_KEY, "")
    if was:
        store.log("resumed", None, None)
        return "▶️ Resumed — polling again from the next cycle."
    return "I wasn't paused, but good to know you're keen."


def is_paused(store: Store) -> bool:
    raw = store.get_kv(PAUSE_KEY)
    try:
        return bool(raw) and float(raw) > time.time()
    except ValueError:
        return False


# -- status / queries -----------------------------------------------------


def status_text(cfg: Config, store: Store) -> str:
    lines = []
    if is_paused(store):
        until = datetime.fromtimestamp(float(store.get_kv(PAUSE_KEY))).strftime("%a %H:%M")
        lines.append(f"⏸ <b>Paused</b> until {until} (/resume to restart)")
    else:
        lines.append(
            f"▶️ Watching {len(cfg.searches)} search(es),"
            f" polling every ~{cfg.schedule.poll_minutes} min"
        )
    overrides = {
        f: store.get_kv(OVERRIDE_PREFIX + f)
        for f in OVERRIDABLE
        if store.get_kv(OVERRIDE_PREFIX + f) is not None
    }
    if overrides:
        pretty = ", ".join(f"{k.replace('_', ' ')}={v}" for k, v in overrides.items())
        lines.append(f"Overrides: {pretty} (/reset clears)")
    day_ago = time.time() - 86400
    rows = store.recent_listings(200)
    fresh = [r for r in rows if r["first_seen"] >= day_ago]
    by_status: dict[str, int] = {}
    for r in fresh:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    lines.append(
        f"Last 24h: {len(fresh)} new listing(s) — "
        + (", ".join(f"{v} {k}" for k, v in sorted(by_status.items())) or "none")
    )
    pending = store.pending_drafts()
    if pending:
        lines.append(f"✍️ {len(pending)} draft(s) awaiting your decision")
    return "\n".join(lines)


def best_listings_text(store: Store, count: int = 5, min_score: int | None = None) -> str:
    day_ago = time.time() - 86400
    rows = [r for r in store.recent_listings(200) if r["first_seen"] >= day_ago]
    scored = []
    for r in rows:
        data = json.loads(r["data"])
        score = data.get("score")
        if min_score is not None and (score is None or score < min_score):
            continue
        if r["status"] == "filtered_out":
            continue
        scored.append((score if score is not None else -1, data))
    if not scored:
        return "Nothing from the last 24h clears that bar. I'll shout when something does."
    scored.sort(key=lambda t: t[0], reverse=True)
    lines = ["Best of the last 24h:"]
    for score, data in scored[: max(1, min(count, 10))]:
        badge = f"{score}/10" if score >= 0 else "unscored"
        price = f"£{data['price_pcm']:,} pcm" if data.get("price_pcm") else "?"
        lines.append(
            f"• <b>{badge}</b> — {price}, {data.get('beds', '?')} bed,"
            f" {html.escape(str(data.get('address') or ''))}\n  {html.escape(data['url'])}"
        )
    return "\n".join(lines)


def add_profile_note(cfg: Config, note: str) -> str:
    note = re.sub(r"\s+", " ", note).strip()[:300]
    if not note:
        return "That note came through empty — try again?"
    path = cfg.home / "profile.md"
    existing = path.read_text(encoding="utf-8-sig", errors="replace") if path.exists() else ""
    stamp = datetime.now().strftime("%Y-%m-%d")
    if PROFILE_MARKER not in existing:
        existing = existing.rstrip() + f"\n\n{PROFILE_MARKER}\n"
    updated = existing.rstrip() + f"\n- {note} <!-- {stamp} -->\n"
    path.write_text(updated, encoding="utf-8")
    cfg.profile_md = updated
    return (
        f"Noted for future scoring: <i>{html.escape(note)}</i>\n"
        "(Appended to profile.md — edit the file to remove it.)"
    )


# -- routing --------------------------------------------------------------


def _parse_duration(arg: str, default_hours: float = 24.0) -> float:
    m = DURATION_RE.match(arg.strip()) if arg.strip() else None
    if not m:
        return default_hours
    value, unit = float(m.group(1)), (m.group(2) or "h").lower()
    return value * {"m": 1 / 60, "h": 1.0, "d": 24.0}[unit]


def handle_text(
    cfg: Config,
    store: Store,
    telegram: Telegram,
    text: str,
    llm: LLMClient | None = None,
) -> None:
    """Route one authorized, non-edit-mode message and reply. Never raises
    upstream expectations: TelegramErrors propagate to process_updates' guard."""
    lower = text.lower()
    if lower.startswith("/help") or lower.startswith("/start"):
        telegram.send_text(HELP)
        return
    if lower.startswith("/status"):
        telegram.send_text(status_text(cfg, store))
        return
    if lower.startswith("/pause"):
        arg = text.split(maxsplit=1)[1] if len(text.split(maxsplit=1)) > 1 else ""
        telegram.send_text(pause(store, _parse_duration(arg)))
        return
    if lower.startswith("/resume"):
        telegram.send_text(resume(store))
        return
    if lower.startswith("/reset"):
        telegram.send_text(clear_overrides(cfg, store))
        return
    if lower.startswith("/"):
        telegram.send_text(HELP)
        return

    llm = llm or LLMClient(cfg)
    if not llm.enabled:
        telegram.send_text(
            "I can only do plain-English requests with an ANTHROPIC_API_KEY set."
            " The slash commands still work:\n\n" + HELP
        )
        return

    context = (
        f"paused={is_paused(store)}; searches={len(cfg.searches)};"
        f" filters: max_price_pcm={cfg.filters.max_price_pcm},"
        f" min_price_pcm={cfg.filters.min_price_pcm},"
        f" min_beds={cfg.filters.min_beds}, max_beds={cfg.filters.max_beds};"
        f" poll_minutes={cfg.schedule.poll_minutes}"
    )
    cmd = llm.interpret_command(text, context)
    if cmd is None:
        telegram.send_text("I couldn't reach the model just now — try /status or /help.")
        return

    action = cmd.get("command")
    if action == "set_filter" and cmd.get("field") and cmd.get("value") is not None:
        reply = set_override(cfg, store, cmd["field"], int(cmd["value"]))
    elif action == "clear_overrides":
        reply = clear_overrides(cfg, store)
    elif action == "pause":
        reply = pause(store, float(cmd.get("hours") or 24))
    elif action == "resume":
        reply = resume(store)
    elif action == "status":
        reply = status_text(cfg, store)
    elif action == "query_listings":
        reply = best_listings_text(
            store,
            count=int(cmd.get("count") or 5),
            min_score=int(cmd["min_score"]) if cmd.get("min_score") is not None else None,
        )
    elif action == "add_profile_note" and cmd.get("note"):
        reply = add_profile_note(cfg, cmd["note"])
    elif action == "reply" and cmd.get("text"):
        reply = html.escape(str(cmd["text"])[:1500])
    else:
        reply = "I didn't quite get that. " + HELP
    telegram.send_text(reply)
