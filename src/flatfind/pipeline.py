"""The per-cycle pipeline: poll -> dedupe -> enrich -> filter -> score -> notify -> draft."""

from __future__ import annotations

import logging

from .commute import CommuteChecker
from .config import Config
from .discovery import EmailDiscovery
from .email_ingest import poll_alert_mailbox
from .filters import hard_filter
from .http import PoliteSession
from .llm import LLMClient
from .models import Listing
from .noise import RoadNoise
from .notify import Telegram, TelegramError
from .notion import NotionSync
from .portals.base import ParseError, adapter_for_url
from .store import Store

log = logging.getLogger("flatfind.pipeline")

# Warn about a broken adapter at most once per this many seconds.
ADAPTER_WARN_COOLDOWN = 6 * 3600


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        session: PoliteSession,
        telegram: Telegram | None,
    ):
        self.cfg = cfg
        self.store = store
        self.session = session
        self.telegram = telegram
        self.llm = LLMClient(cfg)
        self.commute = CommuteChecker(cfg)
        self.noise = RoadNoise(cfg)
        self.notion = NotionSync(cfg)
        self.discovery = EmailDiscovery(cfg, store, session)

    # -- cycle ------------------------------------------------------------

    def run_cycle(self) -> int:
        """One full poll of every search + the alert-mailbox canary.
        Returns the number of new listings processed."""
        from .chat import apply_overrides

        overrides = apply_overrides(self.cfg, self.store)
        if overrides:
            log.debug("Active chat overrides: %s", overrides)
        self._retry_undelivered()
        processed = 0
        for search in self.cfg.searches:
            processed += self._poll_search(search.url, search.label)
        processed += self._check_alert_mailbox()
        return processed

    def _retry_undelivered(self) -> None:
        """Re-attempt Telegram deliveries that failed in earlier cycles."""
        if not self.telegram:
            return
        for row in self.store.listings_with_status("notify_failed"):
            listing = Listing.from_json(row["data"])
            log.info("Retrying alert for %s", listing.uid)
            self._notify_and_draft(listing)
        for row in self.store.undelivered_drafts():
            listing = self.store.get_listing(row["listing_uid"])
            if listing is None:
                continue
            try:
                msg = self.telegram.send_draft_approval(
                    row["id"], listing, row["subject"], row["body"], row["to_email"]
                )
                self.store.update_draft(row["id"], tg_message_id=msg.get("message_id"))
                log.info("Re-sent draft card #%d", row["id"])
            except TelegramError as e:
                log.error("Draft card re-send failed (will retry next cycle): %s", e)

    def _poll_search(self, url: str, label: str) -> int:
        try:
            adapter = adapter_for_url(url)
        except ValueError as e:
            self._warn_once(f"config:{label or url}", f"⚠️ {e}")
            return 0
        if not adapter.pollable:
            log.debug("%s is email-alert-driven; skipping poll", adapter.name)
            return 0
        try:
            cards = adapter.poll(url, self.session)
        except ParseError as e:
            self.store.log("adapter_broken", detail={"search": label or url, "error": str(e)})
            self._warn_once(
                f"adapter:{adapter.name}",
                f"⚠️ The {adapter.name} adapter failed to parse its search page"
                f" ({e}). The page was saved to artifacts/ for debugging."
                " Email-alert backup (if configured) still covers you.",
            )
            return 0
        except Exception as e:
            log.warning("Poll failed for %s: %s", label or url, e)
            return 0

        new_uids = self.store.unseen([c.uid for c in cards])
        fresh = [c for c in cards if c.uid in new_uids]
        # Cards arrive newest-first; process oldest-first so alerts read chronologically.
        for card in reversed(fresh):
            try:
                self._process_new(card, adapter)
            except Exception:  # noqa: BLE001 — one bad listing must not kill the cycle
                log.exception("Processing %s failed; continuing", card.uid)
        if fresh:
            log.info("%s: %d new listing(s)", label or adapter.name, len(fresh))
        return len(fresh)

    # -- one listing ------------------------------------------------------

    def _process_new(self, listing: Listing, adapter) -> None:
        self.store.log("discovered", listing.uid, {"via": "poll"})

        # Pre-filter on card-level data before spending a detail-page fetch:
        # enrichment only adds fields, so a rejection on what the card already
        # shows (price, beds, let-agreed, an excluded keyword) is final. Some
        # portals (OpenRent) ignore URL filter params entirely, so most cards
        # can die here for free.
        ok, reasons = hard_filter(listing, self.cfg.filters)
        if not ok:
            self.store.upsert_listing(listing, status="filtered_out")
            self.store.log("filtered_out_precheck", listing.uid, "; ".join(reasons))
            return

        # Main-road noise check — card coordinates suffice, so listings that
        # sit ON an A-road die before costing a detail fetch.
        try:
            self.noise.annotate(listing)
        except Exception as e:  # noqa: BLE001 — annotation must never kill a listing
            log.warning("Road-noise annotation failed for %s: %s", listing.uid, e)
        close, why = self.noise.too_close(listing)
        if close:
            self.store.upsert_listing(listing, status="filtered_out")
            self.store.log("filtered_out_noise", listing.uid, why)
            return

        try:
            adapter.enrich(listing, self.session)
        except ParseError as e:
            self.store.log("enrich_failed", listing.uid, str(e))
            self._warn_once(
                f"enrich:{adapter.name}",
                f"⚠️ {adapter.name} detail pages stopped parsing ({e})."
                " Continuing with search-card data only.",
            )
        except Exception as e:
            log.warning("Enrich failed for %s: %s", listing.uid, e)

        ok, reasons = hard_filter(listing, self.cfg.filters)
        if ok:
            commute_ok, commute_reasons = self.commute.within_commute(listing.lat, listing.lng)
            if not commute_ok:
                ok, reasons = False, commute_reasons
        if not ok:
            self.store.upsert_listing(listing, status="filtered_out")
            self.store.log("filtered_out", listing.uid, "; ".join(reasons))
            return

        if listing.lat and listing.lng:
            listing.commute_minutes = self.commute.tfl_minutes(listing.lat, listing.lng)

        verdict = self.llm.score_listing(listing)
        if verdict:
            listing.score = verdict.get("score")
            red_flags = verdict.get("red_flags") or []
            listing.score_reasons = verdict.get("reasons", "") + (
                (" ⚠️ " + "; ".join(red_flags)) if red_flags else ""
            )
            if listing.score is not None and listing.score < self.cfg.llm.notify_min_score:
                self.store.upsert_listing(listing, status="filtered_out")
                self.store.log("scored_below_threshold", listing.uid, listing.score_reasons)
                return

        self._notify_and_draft(listing)

    def _notify_and_draft(self, listing: Listing) -> None:
        """Deliver the alert, THEN commit 'notified' — a failed delivery is stored
        as 'notify_failed' and retried at the start of every cycle, so a wifi blip
        or Telegram outage never silently swallows a matching flat."""
        if self.telegram:
            try:
                self.telegram.send_listing_alert(listing)
            except TelegramError as e:
                log.error("Telegram alert failed (will retry next cycle): %s", e)
                self.store.upsert_listing(listing, status="notify_failed")
                self.store.log("notify_failed", listing.uid, str(e))
                return
        self.store.upsert_listing(listing, status="notified")
        self.store.log("notified", listing.uid)
        self.notion.listing_new(listing)
        if self._should_draft(listing):
            self._draft_outreach(listing)

    def _should_draft(self, listing: Listing) -> bool:
        if not (self.cfg.outreach.enabled and self.telegram and self.llm.enabled):
            return False
        return listing.score is not None and listing.score >= self.cfg.llm.draft_min_score

    def _draft_outreach(self, listing: Listing) -> None:
        email, _source = self.discovery.discover(listing)
        draft = self.llm.draft_enquiry(listing)
        if not draft:
            return
        draft_id = self.store.create_draft(
            listing.uid, email, draft["subject"], draft["body"]
        )
        try:
            msg = self.telegram.send_draft_approval(
                draft_id, listing, draft["subject"], draft["body"], email
            )
            self.store.update_draft(draft_id, tg_message_id=msg.get("message_id"))
        except TelegramError as e:
            log.error("Telegram draft message failed: %s", e)
        self.store.set_status(listing.uid, "drafted")
        self.store.log("drafted", listing.uid, {"draft_id": draft_id, "to": email})

    # -- canary -----------------------------------------------------------

    def _check_alert_mailbox(self) -> int:
        found, ack = poll_alert_mailbox(self.cfg, self.store)
        processed = 0
        for portal, pid, url in found:
            uid = f"{portal}:{pid}"
            if self.store.is_seen(uid):
                continue
            try:
                adapter = adapter_for_url(url)
            except ValueError as e:
                log.warning("Alert email for unsupported portal: %s", e)
                continue
            if adapter.pollable:
                # A pollable portal's email beat the poller — that's the canary firing.
                self.store.log("canary_miss", uid)
                self._warn_once(
                    f"canary:{portal}",
                    f"🕊 Heads-up: the {portal} email alert had a listing polling never"
                    f" saw ({url}). The {portal} adapter may be missing results.",
                )
            else:
                # Email alerts ARE this portal's normal channel (e.g. Zoopla).
                self.store.log("discovered", uid, {"via": "email"})
            listing = Listing(portal=portal, pid=pid, url=url)
            try:
                self._process_new(listing, adapter)
                processed += 1
            except Exception as e:  # noqa: BLE001 — canary must not kill the loop
                log.warning("Email-sourced listing %s failed: %s", uid, e)
        if ack:
            ack()  # advance the mailbox ledger only after processing
        return processed

    # -- helpers ----------------------------------------------------------

    def _warn_once(self, key: str, text: str) -> None:
        """Telegram-warn with a cooldown so a broken adapter doesn't spam every cycle."""
        import time

        kv_key = f"warned:{key}"
        last = self.store.get_kv(kv_key)
        if last and time.time() - float(last) < ADAPTER_WARN_COOLDOWN:
            return
        self.store.set_kv(kv_key, str(time.time()))
        log.warning("%s", text)
        if self.telegram:
            try:
                self.telegram.send_text(text)
            except TelegramError:
                pass
