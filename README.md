# Flat-finding Agent

A local background agent that hunts for your next flat so you don't have to keep 14 tabs open.

It polls your saved searches on UK rental portals (Rightmove and OpenRent; Zoopla via its
email alerts) every few minutes, filters new listings against your budget, commute, and
preferences, pings you on Telegram with the good ones — and drafts a personalised enquiry
to the letting agent that you approve or reject with one tap. Nothing is ever sent without
your explicit approval.

```
portals ──poll──▶ dedupe ──▶ enrich ──▶ filter ──▶ score (LLM) ──▶ Telegram alert
                (SQLite)                 │                              │
                                  commute check                  draft enquiry
                                  (isochrone)                          │
                                                        ✅ approve → sent from YOUR mailbox
```

## Why it exists

In hot rental markets, speed wins: agent-side data shows the first enquirer gets the
viewing most of the time, and popular listings cap out on enquiries within days. This
agent watches the portals continuously, reacts in minutes, and has a personalised,
factual enquiry ready before you've seen the listing — while keeping a human (you)
on the send button.

## What it needs

- **Python 3.10+** on macOS or Windows (Linux works too)
- **A Telegram bot token** (free, 2 minutes: talk to [@BotFather](https://t.me/botfather))
- **An Anthropic API key** for listing scoring and enquiry drafting
  (a few pounds/month at default settings; optional — without it you get rule-based filtering only)
- Optional: **TravelTime API key** (free tier) for commute filtering,
  **TfL key** (free) for precise London journey times,
  **SMTP app password** for sending approved enquiries from your own mailbox,
  a **dedicated alerts mailbox** if you want the email-alert backup channel

## Install

With [uv](https://docs.astral.sh/uv/) (recommended — installs Python for you if needed):

```sh
# macOS
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install git+https://github.com/Imobilecargo/flat-finding-agent

# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
uv tool install git+https://github.com/Imobilecargo/flat-finding-agent
```

Or from a clone: `pip install .`

## Setup

```sh
flatfind init      # creates ~/.flatfind with example config, profile, and .env
```

Then edit three files in `~/.flatfind/`:

1. **`config.yaml`** — paste your portal search URLs (do a normal search on the portal,
   sorted by newest, copy the address bar), set hard filters and commute destinations.
2. **`profile.md`** — describe what you want in plain English. The scoring model reads
   this. Be opinionated: "no basement flats", "must have space for a desk", "period
   conversion > new build".
3. **`.env`** — your keys (Telegram, Anthropic, and any optional ones).

Check everything is wired up, then run:

```sh
flatfind doctor    # verifies config, keys, portal reachability, Telegram
flatfind run       # the agent loop (leave it running)
flatfind run --once  # single cycle, for cron/Task Scheduler
```

## Portals: what works how

| Portal | Discovery | Why |
|---|---|---|
| Rightmove | polling your search URL (minutes-level) + optional email alerts as backup | pages ship listing data in embedded JSON; polite polling works |
| OpenRent | polling your search URL | same |
| Zoopla | **email alerts only** — create a Zoopla alert to your alerts mailbox | Zoopla bot-blocks non-browser requests; this tool doesn't do CAPTCHA-evasion, so its own alerts are the channel |

The email-alert mailbox doubles as a **canary**: if a portal redesign silently breaks a
polling adapter, alert emails keep arriving, and the agent both processes those listings
and warns you that the adapter needs fixing — instead of going quietly blind.

## Keeping it running in the background

`flatfind run` is a plain long-running process — pick your favourite way to keep it alive:

- **macOS**: a `launchd` LaunchAgent with `KeepAlive`, or just a terminal tab / `tmux`
- **Windows**: Task Scheduler → "At log on" → `flatfind run` (or `flatfind run --once`
  every 10 minutes if you prefer scheduled single shots)
- **Anywhere**: `flatfind run --once` from cron / any scheduler on a machine with a
  persistent disk — state (dedup, drafts) lives in a local SQLite file, so repeated runs
  are idempotent. Ephemeral runners like GitHub Actions won't work out of the box: the
  state file would reset every run and re-alert everything.

## How outreach works (draft + approve)

When a listing scores above your `draft_min_score`, the agent:

1. Looks up the letting agency's real email address (cached after first discovery).
2. Drafts a short, factual enquiry referencing the actual listing — availability,
   your situation, a viewing request. No invented facts: it only uses what you put
   in `config.yaml` (`outreach.about_you`) and the listing itself.
3. Sends the draft to your Telegram with **✅ Send / ✏️ Edit / ⏭ Skip** buttons.
4. Only on ✅ does it send — from **your** mailbox via SMTP, so replies come to you
   and the email carries your name, not a bot's.

If no agency email can be found, you get the draft plus a deep link to the portal's
enquiry form to paste it into — still faster than typing.

## Talking to it

The Telegram bot understands plain English (routed through the small model), so you
can steer the agent without touching your machine:

- *"raise my max rent to £2,700"* / *"only 2-beds from now"* — adjusts filters.
  These are stored as **overrides** in the local database; your `config.yaml` is
  never rewritten, and `/reset` reverts to it.
- *"anything good today?"* — the best-scored listings from the last 24 h.
- *"note: I hate ground-floor flats"* — appends to `profile.md` so future scoring
  knows immediately.
- *"pause until tomorrow"* / *"ok start again"* — stops/starts portal polling
  (buttons and chat keep working while paused).

Deterministic slash commands work even without an Anthropic key:
`/status`, `/pause 2h`, `/resume`, `/reset`, `/help`.

Only the chat ID in your `.env` is ever answered — anyone else who finds the bot
gets silence.

## Honest notes on ToS and data

- The portals' terms prohibit automated access; there is no public listings API.
  This tool keeps its footprint deliberately small and human-like — it re-requests
  only the search pages *you* configured, at gentle jittered intervals, plus one
  detail-page fetch per genuinely new listing. No crawling, no republishing, no
  bulk collection. Run it for yourself; don't run it as a service for others.
- The optional email-alert channel (reading the portals' own alert emails from a
  dedicated mailbox **you** registered) is the most ToS-friendly source and doubles
  as a canary: if a portal redesign breaks a parser, the emails keep arriving and
  the agent warns you instead of going silently blind.
- Outreach is a genuine tenant enquiry about an advertised property — not marketing —
  and is only ever sent with your per-message approval, from your own address.
  Discovered agency contact details stay in your local SQLite database. The approval
  card shows exactly which address the enquiry will go to — glance at it before
  tapping ✅, since that address was discovered automatically from the web.
- Use a **dedicated** alerts mailbox (not your personal inbox): the agent reads it
  read-only, but anything that lands there claiming to be a portal alert will be
  parsed, so keep its address private.
- What talks to the network, in full: the portal pages you configured (+ one detail
  fetch per new listing), the Anthropic API (listing facts + your profile, for scoring
  and drafting), the Telegram Bot API (your alerts and buttons), and — only if you
  configured them — your alerts mailbox via IMAP, your SMTP server for approved sends,
  TravelTime/TfL/postcodes.io for commute lookups, and your chosen search provider
  (Firecrawl or SerpAPI) plus agency websites for email discovery. Nothing else,
  no telemetry.

## Development

```sh
git clone https://github.com/Imobilecargo/flat-finding-agent
cd flat-finding-agent
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest
```

Portal adapters live in `src/flatfind/portals/`, each preferring the structured data
the portal's own pages embed (Rightmove: JSON payloads; Zoopla: JSON-LD; OpenRent:
data arrays plus minimal markup parsing) over brittle CSS selectors. Tests run
against real captured pages in `tests/fixtures/`. When a portal changes its markup,
the adapter raises `ParseError` and saves the offending page to `~/.flatfind/artifacts/`
— PRs with a fresh fixture + fix are very welcome.

## License

MIT
