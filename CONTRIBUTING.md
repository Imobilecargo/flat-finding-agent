# Contributing

The most valuable contribution is **keeping portal adapters alive**. Portals redesign
their pages a few times a year; when they do, the adapter raises `ParseError` and saves
the offending page to `~/.flatfind/artifacts/`.

## Fixing a broken adapter

1. Grab the saved artifact page (or fetch a fresh one in your browser and save the HTML).
2. Gzip it into `tests/fixtures/` replacing the stale fixture.
3. Run `pytest tests/ -k <portal>` — fix the adapter until the tests pass against the
   new fixture. Prefer the page's embedded JSON payloads (`__NEXT_DATA__`,
   `window.__PAGE_MODEL`, JSON-LD) over CSS selectors; markup churns, data payloads
   drift far less.
4. PR with the new fixture + fix.

## Adding a portal

Subclass `PortalAdapter` in `src/flatfind/portals/`, register it, add fixtures + tests
mirroring `test_rightmove.py`. Rules of the house:

- Parse embedded JSON payloads, not CSS selectors, wherever possible.
- Raise `ParseError` loudly when the page shape changes — never return a silent
  partial parse.
- No CAPTCHA solving, no bot-detection evasion, no headless-browser dependencies.
  If a portal hard-blocks polite requests (like Zoopla), it becomes email-alert-driven
  (`pollable = False`).
- Respect the polite-session spacing; never poll more aggressively than the defaults.

## Dev setup

```sh
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest && ruff check src tests
```
