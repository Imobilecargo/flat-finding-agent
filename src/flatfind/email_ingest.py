"""Alert-mailbox ingestion (the canary channel).

Reads the portals' own alert emails from a dedicated IMAP mailbox the user
registered, extracts listing ids/urls, and marks messages seen. This is the
most ToS-defensible discovery route and doubles as breakage detection for the
polling adapters: emails keep arriving even when a parser rots.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import re

from .config import Config

log = logging.getLogger("flatfind.email_ingest")

# sender-domain fragment -> portal name
ALERT_SENDERS = {
    "alert.rightmove.co.uk": "rightmove",
    "rightmove.co.uk": "rightmove",
    "zoopla.co.uk": "zoopla",
    "openrent.co.uk": "openrent",
    "openrent.com": "openrent",
}

RIGHTMOVE_ID_RE = re.compile(r"rightmove\.co\.uk/properties/(\d+)")
ZOOPLA_ID_RE = re.compile(r"zoopla\.co\.uk/to-rent/details/(?:contact/)?(\d+)")
OPENRENT_ID_RE = re.compile(r"openrent\.co(?:m|\.uk)/(?:property-to-rent/[^\s\"'<>]*?|)(\d{6,})")

PORTAL_URLS = {
    "rightmove": "https://www.rightmove.co.uk/properties/{pid}",
    "zoopla": "https://www.zoopla.co.uk/to-rent/details/{pid}/",
    "openrent": "https://www.openrent.co.uk/{pid}",
}


def imap_configured(cfg: Config) -> bool:
    s = cfg.secrets
    return bool(s.alerts_imap_host and s.alerts_imap_user and s.alerts_imap_password)


def extract_listing_refs(html: str, portal: str) -> list[str]:
    if portal == "rightmove":
        ids = RIGHTMOVE_ID_RE.findall(html)
    elif portal == "zoopla":
        ids = ZOOPLA_ID_RE.findall(html)
    elif portal == "openrent":
        ids = OPENRENT_ID_RE.findall(html)
    else:
        ids = []
    return list(dict.fromkeys(ids))


def _html_body(msg: email.message.EmailMessage) -> str:
    """Prefer the HTML part — portals wrap plain-text links in tracking redirects."""
    part = msg.get_body(preferencelist=("html", "plain"))
    if part is None:
        return ""
    try:
        return part.get_content()
    except (KeyError, LookupError):
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", errors="replace") if payload else ""


def poll_alert_mailbox(cfg: Config) -> list[tuple[str, str, str]]:
    """Returns [(portal, pid, url)] from unseen alert emails. Never raises."""
    if not imap_configured(cfg):
        return []
    s = cfg.secrets
    results: list[tuple[str, str, str]] = []
    try:
        with imaplib.IMAP4_SSL(s.alerts_imap_host) as imap:
            imap.login(s.alerts_imap_user, s.alerts_imap_password)
            imap.select("INBOX")
            _, data = imap.search(None, "UNSEEN")
            uids = data[0].split() if data and data[0] else []
            for uid in uids[:50]:
                _, fetched = imap.fetch(uid, "(RFC822)")
                if not fetched or not fetched[0]:
                    continue
                msg = email.message_from_bytes(
                    fetched[0][1], policy=email.policy.default
                )
                sender = (msg.get("From") or "").lower()
                portal = next(
                    (p for frag, p in ALERT_SENDERS.items() if frag in sender), None
                )
                if portal is None:
                    continue
                body = _html_body(msg)
                for pid in extract_listing_refs(body, portal):
                    results.append((portal, pid, PORTAL_URLS[portal].format(pid=pid)))
                # fetch already marked it \Seen; nothing else to do
    except (imaplib.IMAP4.error, OSError) as e:
        log.warning("Alert mailbox poll failed: %s", e)
        return results
    if results:
        log.info("Alert mailbox: %d listing ref(s)", len(results))
    return list(dict.fromkeys(results))
