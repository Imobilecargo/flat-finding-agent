"""Polite HTTP: browser-like headers, per-domain spacing with jitter, retries,
and failure artifacts so parser breakage is diagnosable after the fact.
"""

from __future__ import annotations

import logging
import random
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

log = logging.getLogger("flatfind.http")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
    " (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-GB,en;q=0.9",
}

# Minimum seconds between requests to the same domain (plus jitter on top).
MIN_DOMAIN_SPACING = 3.0
JITTER = 2.0
RETRIES = 3


class PoliteSession:
    def __init__(self, artifacts_dir: Path | None = None):
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        self.artifacts_dir = artifacts_dir
        self._last_request: dict[str, float] = {}

    def _wait_turn(self, url: str) -> None:
        domain = urlsplit(url).netloc
        last = self._last_request.get(domain)
        if last is not None:
            wait = MIN_DOMAIN_SPACING + random.uniform(0, JITTER) - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_request[domain] = time.time()

    def get(self, url: str, timeout: int = 30) -> requests.Response:
        last_error: Exception | None = None
        for attempt in range(RETRIES):
            self._wait_turn(url)
            try:
                resp = self.session.get(url, timeout=timeout)
            except requests.RequestException as e:
                last_error = e
                log.warning("GET %s failed (%s), attempt %d/%d", url, e, attempt + 1, RETRIES)
                time.sleep(2**attempt)
                continue
            if resp.status_code in (429, 500, 502, 503, 504):
                last_error = requests.HTTPError(f"HTTP {resp.status_code}")
                backoff = 2**attempt * (10 if resp.status_code == 429 else 2)
                log.warning("GET %s -> %d, backing off %ds", url, resp.status_code, backoff)
                time.sleep(backoff)
                continue
            resp.raise_for_status()
            return resp
        raise RuntimeError(f"GET {url} failed after {RETRIES} attempts: {last_error}")

    def save_artifact(self, name: str, content: str) -> Path | None:
        """Dump a page that failed to parse, for post-mortem debugging."""
        if not self.artifacts_dir:
            return None
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)[:120]
        path = self.artifacts_dir / f"{int(time.time())}_{safe}.html"
        path.write_text(content, encoding="utf-8")
        # Keep only the newest 50 artifacts.
        artifacts = sorted(self.artifacts_dir.glob("*.html"))
        for old in artifacts[:-50]:
            old.unlink(missing_ok=True)
        return path
