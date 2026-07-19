"""Agency email discovery.

Portals never expose the letting agency's email (contact is funnelled through
their own lead forms), so: branch name -> web search (Firecrawl or SerpAPI,
optional BYO key) -> agency website -> contact-page email extraction, including
Cloudflare's XOR email obfuscation. Results are cached in SQLite; with no
search key configured, discovery quietly returns None and drafts fall back to
a copy-paste + portal-link flow.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from .config import Config
from .http import PoliteSession
from .models import Listing
from .store import Store

log = logging.getLogger("flatfind.discovery")

EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
CF_EMAIL_RE = re.compile(r'data-cfemail="([0-9a-fA-F]+)"')

# Domains that can never be an agency's own site.
DOMAIN_BLOCKLIST = (
    "rightmove", "zoopla", "openrent", "onthemarket", "spareroom", "primelocation",
    "facebook", "instagram", "linkedin", "twitter", "x.com", "youtube", "tiktok",
    "google", "wikipedia", "yell.com", "trustpilot", "allagents", "getagent",
    "reviews.co.uk", "checkatrade",
)

# Prefer inboxes that look like a lettings/branch mailbox.
GOOD_PREFIXES = ("lettings", "rent", "info", "enquiries", "hello", "contact", "office")
BAD_PREFIXES = ("noreply", "no-reply", "donotreply", "press", "careers", "jobs",
                "privacy", "complaints", "marketing")

CONTACT_PATHS = ("", "/contact", "/contact-us", "/contactus", "/about", "/about-us")


def decode_cf_email(hexstr: str) -> str | None:
    try:
        data = bytes.fromhex(hexstr)
        key = data[0]
        return bytes(b ^ key for b in data[1:]).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def extract_emails(html: str) -> list[str]:
    emails: list[str] = []
    for hexstr in CF_EMAIL_RE.findall(html):
        decoded = decode_cf_email(hexstr)
        if decoded:
            emails.append(decoded)
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.select('a[href^="mailto:"]'):
        addr = a["href"][7:].split("?")[0].strip()
        if addr:
            emails.append(addr)
    emails.extend(EMAIL_RE.findall(soup.get_text(" ")))
    seen: dict[str, None] = {}
    for e in emails:
        e = e.strip().strip(".").lower()
        if EMAIL_RE.fullmatch(e) and not any(e.startswith(p) for p in BAD_PREFIXES):
            seen.setdefault(e, None)
    return list(seen)


def _rank_email(email: str, agency_domain: str | None) -> tuple:
    prefix = email.split("@")[0]
    domain = email.split("@")[1]
    return (
        0 if agency_domain and domain.endswith(agency_domain) else 1,
        GOOD_PREFIXES.index(prefix) if prefix in GOOD_PREFIXES else len(GOOD_PREFIXES),
    )


class EmailDiscovery:
    def __init__(self, cfg: Config, store: Store, session: PoliteSession):
        self.cfg = cfg
        self.store = store
        self.session = session

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.secrets.firecrawl_api_key or self.cfg.secrets.serpapi_api_key)

    def _search(self, query: str) -> list[str] | None:
        """Candidate result URLs from whichever provider is configured.
        Returns None when every configured provider FAILED (vs. [] for a
        successful search with no results) — callers must not negative-cache
        a transient API failure. Logs exception type names only: requests
        errors embed the URL, which can carry the API key."""
        if self.cfg.secrets.firecrawl_api_key:
            try:
                resp = requests.post(
                    "https://api.firecrawl.dev/v1/search",
                    json={"query": query, "limit": 5},
                    headers={"Authorization": f"Bearer {self.cfg.secrets.firecrawl_api_key}"},
                    timeout=30,
                )
                data = resp.json()
                items = data.get("data") or []
                return [i.get("url") for i in items if isinstance(i, dict) and i.get("url")]
            except (requests.RequestException, ValueError) as e:
                log.warning("Firecrawl search failed: %s", type(e).__name__)
        if self.cfg.secrets.serpapi_api_key:
            try:
                resp = requests.get(
                    "https://serpapi.com/search.json",
                    params={"q": query, "api_key": self.cfg.secrets.serpapi_api_key,
                            "num": 5, "gl": "uk"},
                    timeout=30,
                )
                organic = resp.json().get("organic_results") or []
                return [r.get("link") for r in organic if r.get("link")]
            except (requests.RequestException, ValueError) as e:
                log.warning("SerpAPI search failed: %s", type(e).__name__)
        return None

    def discover(self, listing: Listing) -> tuple[str | None, str | None]:
        """Returns (email, source_url). Cached per branch."""
        branch = listing.agent_branch or listing.agent_name or listing.landlord_name
        if not branch:
            return None, None
        # Branch names come from scraped pages — flatten whitespace and cap
        # length before they drive a web-search query.
        branch = re.sub(r"\s+", " ", branch).strip()[:80]
        if not branch:
            return None, None
        branch_key = f"{listing.portal}:{branch.lower()}"
        cached = self.store.get_agency_email(branch_key)
        if cached is not None:
            return (cached or None), None  # empty string = cached "not found"
        if not self.enabled:
            return None, None

        email, source, search_worked = self._discover_uncached(branch)
        if search_worked:  # never cache a transient search-API failure
            self.store.save_agency_email(branch_key, branch, email or "", source)
        return email, source

    def _discover_uncached(self, branch: str) -> tuple[str | None, str | None, bool]:
        query = f"{branch} letting agent contact"
        urls = self._search(query)
        if urls is None:
            return None, None, False
        candidates = []
        for url in urls:
            domain = urlsplit(url).netloc.lower().removeprefix("www.")
            if not domain or any(b in domain for b in DOMAIN_BLOCKLIST):
                continue
            candidates.append((url, domain))
        for url, domain in candidates[:2]:
            emails: list[str] = []
            base = f"https://{domain}"
            for path in CONTACT_PATHS:
                try:
                    resp = self.session.get(base + path)
                except Exception:
                    continue
                emails = extract_emails(resp.text)
                if emails:
                    emails.sort(key=lambda e: _rank_email(e, domain))
                    log.info("Discovered %s for %r via %s", emails[0], branch, base + path)
                    return emails[0], base + path, True
        log.info("No email discovered for %r", branch)
        return None, None, True
