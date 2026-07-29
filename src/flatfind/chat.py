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
import os
import re
import time
from datetime import datetime

from .config import Config
from .llm import LLMClient
from .notify import Telegram, TelegramError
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
HEADING_RE = re.compile(r"^#{1,6} ", re.M)


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# -- overrides ------------------------------------------------------------


def _baseline(cfg: Config) -> dict[str, int | None]:
    """The config.yaml values of the overridable fields, captured before any
    chat mutation of this Config instance so /reset can restore them."""
    snap = getattr(cfg, "_filters_baseline", None)
    if snap is None:
        snap = {f: getattr(cfg.filters, f) for f in OVERRIDABLE}
        cfg._filters_baseline = snap
    return snap


def apply_overrides(cfg: Config, store: Store) -> dict[str, int]:
    """Sync cfg.filters with stored overrides: overridden fields take the kv
    value, un-overridden fields are restored to the config.yaml baseline (so
    /reset genuinely reverts without a restart). Returns the active set."""
    baseline = _baseline(cfg)
    active: dict[str, int] = {}
    for field in OVERRIDABLE:
        raw = store.get_kv(OVERRIDE_PREFIX + field)
        value = _int(raw) if raw is not None else None
        if value is None:
            setattr(cfg.filters, field, baseline[field])
        else:
            setattr(cfg.filters, field, value)
            active[field] = value
    return active


def set_override(cfg: Config, store: Store, field, value) -> str:
    if field not in OVERRIDABLE:
        return f"I can't change {html.escape(str(field))} from chat."
    value = _int(value)
    if value is None:
        return "I couldn't read a number out of that — try e.g. \"max rent 2700\"."
    lo, hi = OVERRIDABLE[field]
    if not (lo <= value <= hi):
        return f"{value} looks out of range for {field.replace('_', ' ')} ({lo}–{hi})."
    _baseline(cfg)  # capture yaml values before the first mutation
    store.set_kv(OVERRIDE_PREFIX + field, str(value))
    setattr(cfg.filters, field, value)
    store.log("override_set", None, {field: value})
    pretty = f"£{value:,}" if "price" in field else str(value)
    return (
        f"Done — {field.replace('_', ' ')} is now <b>{pretty}</b> (takes effect"
        " next cycle). This overrides config.yaml; /reset reverts."
    )


def clear_overrides(cfg: Config, store: Store) -> str:
    baseline = _baseline(cfg)
    cleared = []
    for field in OVERRIDABLE:
        if store.get_kv(OVERRIDE_PREFIX + field) is not None:
            store.set_kv(OVERRIDE_PREFIX + field, None)
            cleared.append(field)
        setattr(cfg.filters, field, baseline[field])  # restore immediately
    if not cleared:
        return "No overrides were active — you're already on config.yaml values."
    store.log("overrides_cleared", None, {"fields": cleared})
    return (
        "Cleared: " + ", ".join(f.replace("_", " ") for f in cleared)
        + ". Back to config.yaml values."
    )


# -- pause ----------------------------------------------------------------


def _paused_until(store: Store) -> float | None:
    until = _float(store.get_kv(PAUSE_KEY))
    return until if until and until > time.time() else None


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
    return _paused_until(store) is not None


# -- status / queries -----------------------------------------------------


def status_text(cfg: Config, store: Store) -> str:
    lines = []
    until = _paused_until(store)
    if until is not None:
        stamp = datetime.fromtimestamp(until).strftime("%a %H:%M")
        lines.append(f"⏸ <b>Paused</b> until {stamp} (/resume to restart)")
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
        try:
            data = json.loads(r["data"])
        except (json.JSONDecodeError, TypeError):
            continue
        score = data.get("score")
        score = score if isinstance(score, int) and 0 <= score <= 10 else None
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
        price_pcm = _int(data.get("price_pcm"))
        price = f"£{price_pcm:,} pcm" if price_pcm else "price ?"
        beds = _int(data.get("beds"))
        lines.append(
            f"• <b>{badge}</b> — {price}, {beds if beds is not None else '?'} bed,"
            f" {html.escape(str(data.get('address') or ''))}\n"
            f"  {html.escape(str(data.get('url') or ''))}"
        )
    return "\n".join(lines)


def add_profile_note(cfg: Config, note: str) -> str:
    """Append a preference to profile.md without ever damaging user content:
    the file is only rewritten when it round-trips strict UTF-8; otherwise the
    note is appended in binary mode, leaving existing bytes untouched."""
    note = re.sub(r"\s+", " ", str(note)).strip()[:300]
    if not note:
        return "That note came through empty — try again?"
    path = cfg.home / "profile.md"
    stamp = datetime.now().strftime("%Y-%m-%d")
    entry = f"- {note} <!-- {stamp} -->"

    raw = path.read_bytes() if path.exists() else b""
    try:
        existing = raw.decode("utf-8-sig")
        decodable = True
    except UnicodeDecodeError:
        existing = raw.decode("utf-8-sig", errors="replace")
        decodable = False

    try:
        if not decodable:
            # Never write a lossy decode back — append raw bytes only.
            suffix = ""
            if PROFILE_MARKER not in existing:
                suffix += f"\n\n{PROFILE_MARKER}\n"
            suffix += f"{entry}\n"
            with open(path, "ab") as f:
                f.write(suffix.encode("utf-8"))
            updated = existing.rstrip() + suffix
        elif PROFILE_MARKER not in existing:
            updated = existing.rstrip() + f"\n\n{PROFILE_MARKER}\n{entry}\n"
            _atomic_write(path, updated)
        else:
            # Insert at the end of the marker's own section, not end-of-file,
            # so a later user-added heading doesn't swallow the note.
            section_start = existing.index(PROFILE_MARKER) + len(PROFILE_MARKER)
            next_heading = HEADING_RE.search(existing, section_start)
            insert_at = next_heading.start() if next_heading else len(existing)
            head = existing[:insert_at].rstrip("\n")
            tail = existing[insert_at:]
            updated = head + f"\n{entry}\n" + ("\n" + tail if tail else "")
            _atomic_write(path, updated)
    except OSError as e:
        log.error("profile.md write failed: %s", e)
        return "I couldn't write to profile.md — the note was NOT saved."

    cfg.profile_md = updated
    return (
        f"Noted for future scoring: <i>{html.escape(note)}</i>\n"
        "(Appended to profile.md — edit the file to remove it.)"
    )


def _atomic_write(path, text: str) -> None:
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# -- routing --------------------------------------------------------------


def _parse_duration(arg: str, default_hours: float = 24.0) -> float:
    m = DURATION_RE.match(arg.strip()) if arg.strip() else None
    if not m:
        return default_hours
    value, unit = float(m.group(1)), (m.group(2) or "h").lower()
    return value * {"m": 1 / 60, "h": 1.0, "d": 24.0}[unit]


def _dispatch(cfg: Config, store: Store, cmd: dict) -> str:
    action = cmd.get("command")
    if action == "set_filter":
        changes = cmd.get("changes")
        if not isinstance(changes, list):
            changes = [{"field": cmd.get("field"), "value": cmd.get("value")}]
        replies = [
            set_override(cfg, store, ch.get("field"), ch.get("value"))
            for ch in changes[:4]
            if isinstance(ch, dict)
        ]
        return "\n".join(replies) if replies else "I didn't quite get that. " + HELP
    if action == "clear_overrides":
        return clear_overrides(cfg, store)
    if action == "pause":
        return pause(store, _float(cmd.get("hours")) or 24.0)
    if action == "resume":
        return resume(store)
    if action == "status":
        return status_text(cfg, store)
    if action == "query_listings":
        min_score = _int(cmd.get("min_score"))
        return best_listings_text(store, count=_int(cmd.get("count")) or 5, min_score=min_score)
    if action == "add_profile_note" and cmd.get("note"):
        return add_profile_note(cfg, cmd["note"])
    if action == "reply" and cmd.get("text"):
        return html.escape(str(cmd["text"])[:1500])
    return "I didn't quite get that. " + HELP


def handle_text(
    cfg: Config,
    store: Store,
    telegram: Telegram,
    text: str,
    llm: LLMClient | None = None,
) -> None:
    """Route one authorized, non-edit-mode message and reply."""
    lower = text.lower()
    reply: str
    if lower.startswith(("/help", "/start")):
        reply = HELP
    elif lower.startswith("/status"):
        apply_overrides(cfg, store)
        reply = status_text(cfg, store)
    elif lower.startswith("/pause"):
        parts = text.split(maxsplit=1)
        reply = pause(store, _parse_duration(parts[1] if len(parts) > 1 else ""))
    elif lower.startswith("/resume"):
        reply = resume(store)
    elif lower.startswith("/reset"):
        reply = clear_overrides(cfg, store)
    elif lower.startswith("/"):
        reply = HELP
    else:
        llm = llm or LLMClient(cfg)
        if not llm.enabled:
            reply = (
                "I can only do plain-English requests with an ANTHROPIC_API_KEY set."
                " The slash commands still work:\n\n" + HELP
            )
        else:
            # Sync from stored overrides first so the context tells the truth
            # even before the first cycle of this process.
            apply_overrides(cfg, store)
            context = (
                f"paused={is_paused(store)}; searches={len(cfg.searches)};"
                f" filters: max_price_pcm={cfg.filters.max_price_pcm},"
                f" min_price_pcm={cfg.filters.min_price_pcm},"
                f" min_beds={cfg.filters.min_beds}, max_beds={cfg.filters.max_beds};"
                f" poll_minutes={cfg.schedule.poll_minutes}"
            )
            cmd = llm.interpret_command(text, context)
            if cmd is None:
                reply = "I couldn't reach the model just now — try /status or /help."
            else:
                try:
                    reply = _dispatch(cfg, store, cmd)
                except (TypeError, ValueError, KeyError) as e:
                    log.warning("Chat dispatch failed on %r: %s", cmd, e)
                    reply = "I didn't quite get that. " + HELP
    try:
        telegram.send_text(reply)
    except TelegramError as e:
        # Side effects (overrides, pause, notes) are already committed; make
        # the lost confirmation diagnosable instead of silent.
        log.error("Chat reply delivery failed (action already applied): %s", e)
        store.log("chat_reply_failed", None, {"text": text[:200]})
