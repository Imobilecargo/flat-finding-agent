"""Best-effort sync to a Notion pipeline database.

The agent owns exactly two transitions: creating a row when a listing is
notified ("New") and advancing New -> "Outreach sent" when an enquiry goes
out (or closing New rows the user Skips). Everything the user does by hand
— later stages, manually added rows (no Listing UID), edits — is never
touched: the sync reads the current status first and only ever acts on
rows still sitting at "New". Every failure is logged and swallowed; Notion
being down must never cost an alert.

Needs NOTION_API_KEY (an internal-integration token the user creates and
connects to the database) and NOTION_DATABASE_ID in .env.
"""

from __future__ import annotations

import logging
import time

import requests

from .config import Config
from .models import Listing

log = logging.getLogger("flatfind.notion")

API = "https://api.notion.com/v1"
VERSION = "2022-06-28"
TIMEOUT = 15

ADVANCEABLE = "New"  # the only status the agent will ever overwrite


class NotionSync:
    def __init__(self, cfg: Config):
        self.token = cfg.secrets.notion_api_key
        self.database_id = cfg.secrets.notion_database_id
        self._warned = False

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.database_id)

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": VERSION,
            "Content-Type": "application/json",
        }

    def _find_page(self, uid: str) -> dict | None:
        resp = requests.post(
            f"{API}/databases/{self.database_id}/query",
            headers=self._headers(),
            json={
                "filter": {"property": "Listing UID", "rich_text": {"equals": uid}},
                "page_size": 1,
            },
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
        return results[0] if results else None

    @staticmethod
    def _page_status(page: dict) -> str | None:
        sel = page.get("properties", {}).get("Status", {}).get("select")
        return sel.get("name") if sel else None

    def _properties(self, listing: Listing) -> dict:
        price = f"£{listing.price_pcm:,}" if listing.price_pcm else "£?"
        title = f"{price} · {listing.beds or '?'}-bed · {listing.address or listing.url}"
        props: dict = {
            "Flat": {"title": [{"text": {"content": title[:200]}}]},
            "Source": {"select": {"name": "Agent"}},
            "Portal": {
                "select": {
                    "name": listing.portal
                    if listing.portal in ("rightmove", "openrent", "zoopla")
                    else "other"
                }
            },
            "URL": {"url": listing.url},
            "Listing UID": {"rich_text": [{"text": {"content": listing.uid}}]},
        }
        if listing.price_pcm:
            props["Price pcm"] = {"number": listing.price_pcm}
        if listing.score is not None:
            props["Score"] = {"number": listing.score}
        if listing.available_date:
            props["Available from"] = {"date": {"start": listing.available_date}}
        agent = listing.agent_branch or listing.agent_name or listing.landlord_name
        if agent:
            props["Agent / landlord"] = {"rich_text": [{"text": {"content": agent[:200]}}]}
        if listing.commute_minutes:
            props["Commute (min)"] = {"number": min(listing.commute_minutes.values())}
        if listing.nearest_road:
            r = listing.nearest_road
            props["Nearest main road"] = {
                "rich_text": [
                    {"text": {"content": f"{r['name']} ({r['label']}) {r['distance_m']}m"}}
                ]
            }
        return props

    # -- public API (all best-effort, never raise) ------------------------

    def listing_new(self, listing: Listing) -> None:
        """Create the row when a listing is notified (idempotent)."""
        self._safely("create", self._listing_new, listing)

    def listing_outreach_sent(self, listing_uid: str, to_email: str | None) -> None:
        """Advance New -> Outreach sent after an enquiry actually went out."""
        self._safely("advance", self._advance, listing_uid, "Outreach sent", to_email)

    def listing_closed(self, listing_uid: str) -> None:
        """User skipped the draft — close the row, but only from New."""
        self._safely("close", self._advance, listing_uid, "Closed", None)

    def _safely(self, what: str, fn, *args) -> None:
        if not self.enabled:
            return
        try:
            fn(*args)
        except (requests.RequestException, KeyError, ValueError) as e:
            # Exception text can embed URLs; ours contain only the database id.
            if not self._warned:
                log.warning("Notion sync %s failed (%s) — continuing without it", what, e)
                self._warned = True

    def _listing_new(self, listing: Listing) -> None:
        if self._find_page(listing.uid) is not None:
            return
        payload: dict = {
            "parent": {"database_id": self.database_id},
            "properties": {
                **self._properties(listing),
                "Status": {"select": {"name": "New"}},
                "Added": {"date": {"start": time.strftime("%Y-%m-%d")}},
            },
        }
        if listing.score_reasons:
            payload["children"] = [
                {
                    "object": "block",
                    "type": "paragraph",
                    "paragraph": {
                        "rich_text": [
                            {"text": {"content": f"Agent's scoring: {listing.score_reasons[:1800]}"}}
                        ]
                    },
                }
            ]
        resp = requests.post(
            f"{API}/pages", headers=self._headers(), json=payload, timeout=TIMEOUT
        )
        resp.raise_for_status()
        log.info("Notion: added %s", listing.uid)

    def _advance(self, uid: str, new_status: str, to_email: str | None) -> None:
        page = self._find_page(uid)
        if page is None:
            return
        if self._page_status(page) != ADVANCEABLE:
            return  # the user moved it on — their board, their call
        props: dict = {"Status": {"select": {"name": new_status}}}
        if to_email:
            props["Agent email"] = {"email": to_email}
        resp = requests.patch(
            f"{API}/pages/{page['id']}",
            headers=self._headers(),
            json={"properties": props},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        log.info("Notion: %s -> %s", uid, new_status)
