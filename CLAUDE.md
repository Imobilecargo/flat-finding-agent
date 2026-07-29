# Flat-finding Agent (flatfind)

Public repo: https://github.com/Imobilecargo/flat-finding-agent · MIT
Package `flatfind`, CLI `flatfind` (init / run / run --once / doctor / status / test-telegram).
Python 3.10+, deps: requests, bs4, pyyaml, click, python-dotenv, anthropic. Dev: `pip install -e ".[dev]"`, `pytest` (35 tests), `ruff check src tests`.

## What it is

Background agent for UK flat hunting: polls the user's saved portal searches every ~10 min,
dedupes in SQLite, enriches new listings, hard-filters (price/beds/availability/commute
isochrone), LLM-scores vs `~/.flatfind/profile.md` (Haiku), alerts via Telegram, drafts
agency enquiries (Sonnet) sent from the user's own mailbox ONLY after a one-tap Telegram
approval. User config lives in `~/.flatfind/` (FLATFIND_HOME overrides; `flatfind init`
scaffolds from `src/flatfind/examples/`).

## Architecture decisions that matter

- **Hybrid discovery**: polling is primary (email alerts lag by minutes-to-hours and
  Zoopla's emails are incomplete); the alerts mailbox (IMAP, read-only, PEEK) is backup +
  canary — a listing seen by email but missed by polling ⇒ "adapter may be rotted" warning.
  Progress = last-processed IMAP UID in SQLite kv (keyed by UIDVALIDITY), committed only
  AFTER pipeline processing (crash-safe; listing-level dedup makes re-reads no-ops).
- **Portals**: Rightmove search = `__NEXT_DATA__` JSON; Rightmove detail = `window.__PAGE_MODEL`
  in devalue-flattened form (custom decoder in `portals/devalue.py` — int values are array
  indices; this CHANGED from plain JSON in 2026, guides are stale). OpenRent = JS data
  arrays + `a.pli` cards. Zoopla `pollable = False` (403s non-browsers; we don't evade) —
  email-alert-driven, enrichment via JSON-LD with a per-process backoff flag. Adapters
  raise ParseError + save artifacts to `~/.flatfind/artifacts/` on breakage. Fixtures are
  real gzipped pages from 2026-07 in `tests/fixtures/`.
- **Delivery reliability** (from the adversarial review): alert send happens BEFORE
  'notified' is committed; failures → 'notify_failed', retried each cycle via
  `_retry_undelivered()`, which also re-sends draft cards with NULL tg_message_id.
  All Telegram transport/JSON errors are translated to TelegramError (token redacted).
  Draft send path: 'sending' committed before SMTP (double-send guard on crash replay).
- **Commute**: TravelTime isochrone cached 7 days as GeoJSON + stdlib ray-casting
  point-in-polygon (`geo.py`, no shapely); optional TfL precision pass; postcodes.io geocoding.
- **Scheduler**: single-threaded loop; Telegram getUpdates long-poll doubles as the sleep
  (capped 10s on Windows for Ctrl-C). `--once` for cron/Task Scheduler. WAL + busy_timeout.
- **LLM**: plain Messages API, forced tool_use for structured output, prompt caching,
  no key ⇒ rule-based fallback (notify all hard-filter survivors). Listing text framed
  as untrusted (prompt-injection = scam signal).

## v0.2.0: Telegram natural-language control (2026-07-19)

`chat.py`: free text to the bot is interpreted (Haiku, forced tool choice,
`llm.interpret_command`) into set_filter / pause / resume / status /
query_listings / add_profile_note / reply. Filter changes are OVERRIDES in
SQLite kv (`override:<field>`) — config.yaml is never rewritten; applied by
`apply_overrides()` at every cycle start and immediately on the live Config.
Pause = kv `paused_until`, checked by scheduler (updates keep processing so
/resume works). Profile notes append to profile.md under a marker heading.
Slash commands (/status /pause /resume /reset /help) are deterministic, no key
needed. Chat-ID gating happens upstream in approvals._authorized.

## Known caveats / next steps

- **CI workflow not on GitHub**: `.github/workflows/ci.yml` exists locally but the gh
  OAuth token lacks `workflow` scope; it was stripped from history to allow the push.
  To add: `gh auth refresh -h github.com -s workflow`, then commit ci.yml and push.
- Zoopla email→enrich sometimes stays un-enriched (blocked) — cards then carry email-level
  data only; fine.
- Agency email discovery needs FIRECRAWL_API_KEY or SERPAPI_API_KEY; without one, drafts
  fall back to copy-paste + portal deep link.
- Not yet exercised end-to-end with real Telegram/SMTP credentials (Jasper's own setup) —
  `flatfind doctor` walks through it.

## History

Built 2026-07-19 in one session: 14-agent research workflow (portal access routes, prior
art, law) → design sign-off → build vs live fixtures → 30-agent adversarial review → fixed
22 confirmed findings → published + portfolio entry ("Flat-finding Agent", 06, on the
workshop site; images from `portfolio website/diagram-sources/flat-finding-agent*.html`).
