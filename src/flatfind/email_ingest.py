"""Alert-mailbox ingestion (the canary channel).

Reads the portals' own alert emails from a dedicated IMAP mailbox the user
registered, extracts listing ids/urls, and feeds them to the pipeline. This is
the most ToS-defensible discovery route and doubles as breakage detection for
the polling adapters: emails keep arriving even when a parser rots.

Crash safety: the mailbox is opened read-only and progress is tracked as a
last-processed IMAP UID in the local store (keyed by UIDVALIDITY), committed by
the caller only AFTER the listings were processed — a crash mid-cycle means the
same emails are re-read next cycle and listing-level dedup makes that a no-op.
"""

from __future__ import annotations

import email
import email.policy
import imaplib
import logging
import re
from collections.abc import Callable
from datetime import date, timedelta

from .config import Config

log = logging.getLogger("flatfind.email_ingest")

IMAP_TIMEOUT = 30
MAX_EMAILS_PER_CYCLE = 50
FIRST_RUN_LOOKBACK_DAYS = 7
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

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


def _uidvalidity(imap: imaplib.IMAP4_SSL) -> str:
    try:
        _, vals = imap.response("UIDVALIDITY")
        return vals[0].decode() if vals and vals[0] else "0"
    except (imaplib.IMAP4.error, AttributeError):
        return "0"


def poll_alert_mailbox(
    cfg: Config, store
) -> tuple[list[tuple[str, str, str]], Callable[[], None] | None]:
    """Returns ([(portal, pid, url)], ack). Call ack() after the listings were
    processed to advance the mailbox ledger. Never raises."""
    if not imap_configured(cfg):
        return [], None
    s = cfg.secrets
    results: list[tuple[str, str, str]] = []
    ack: Callable[[], None] | None = None
    try:
        with imaplib.IMAP4_SSL(s.alerts_imap_host, timeout=IMAP_TIMEOUT) as imap:
            imap.login(s.alerts_imap_user, s.alerts_imap_password)
            imap.select("INBOX", readonly=True)
            key = f"imap_last_uid:{s.alerts_imap_user}:{_uidvalidity(imap)}"
            last = store.get_kv(key)
            if last is not None:
                _, data = imap.uid("search", None, f"UID {int(last) + 1}:*")
            else:
                since = date.today() - timedelta(days=FIRST_RUN_LOOKBACK_DAYS)
                # Manual month name — %b is locale-dependent, IMAP wants English.
                _, data = imap.uid(
                    "search", None,
                    f"SINCE {since.day:02d}-{_MONTHS[since.month - 1]}-{since.year}",
                )
            uids = data[0].split() if data and data[0] else []
            # "UID n:*" always matches the newest message even when its uid <= n.
            if last is not None:
                uids = [u for u in uids if int(u) > int(last)]
            uids = sorted(uids, key=int)[:MAX_EMAILS_PER_CYCLE]

            for uid in uids:
                _, fetched = imap.uid("fetch", uid, "(BODY.PEEK[])")
                if not fetched or not fetched[0] or not isinstance(fetched[0], tuple):
                    continue
                msg = email.message_from_bytes(fetched[0][1], policy=email.policy.default)
                sender = (msg.get("From") or "").lower()
                portal = next(
                    (p for frag, p in ALERT_SENDERS.items() if frag in sender), None
                )
                if portal is None:
                    continue
                for pid in extract_listing_refs(_html_body(msg), portal):
                    results.append((portal, pid, PORTAL_URLS[portal].format(pid=pid)))

            if uids:
                new_last = str(max(int(u) for u in uids))

                def ack(key=key, new_last=new_last):
                    store.set_kv(key, new_last)

    except (imaplib.IMAP4.error, OSError) as e:
        log.warning("Alert mailbox poll failed: %s", e)
        return list(dict.fromkeys(results)), None
    if results:
        log.info("Alert mailbox: %d listing ref(s)", len(results))
    return list(dict.fromkeys(results)), ack
