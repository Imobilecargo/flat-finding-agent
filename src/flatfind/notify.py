"""Telegram notifications and approval keyboards, via the plain Bot API."""

from __future__ import annotations

import html
import logging
import time

import requests

from .models import Listing

log = logging.getLogger("flatfind.notify")

API = "https://api.telegram.org"

# Telegram allows ~1 msg/sec per chat; space sends so bursts don't 429.
SEND_SPACING = 0.7


class TelegramError(Exception):
    pass


class Telegram:
    def __init__(self, token: str, chat_id: str | None = None):
        self.token = token
        self.chat_id = chat_id
        self._last_send = 0.0

    def _redact(self, text: str) -> str:
        return text.replace(self.token, "***") if self.token else text

    def api(self, method: str, http_timeout: int = 35, **params) -> dict:
        # NB: named http_timeout because **params carries Telegram API fields,
        # and getUpdates has its own `timeout` long-poll parameter.
        if method.startswith(("send", "edit")):
            wait = SEND_SPACING - (time.monotonic() - self._last_send)
            if wait > 0:
                time.sleep(wait)
            self._last_send = time.monotonic()
        try:
            resp = requests.post(
                f"{API}/bot{self.token}/{method}", json=params, timeout=http_timeout
            )
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            # requests exceptions embed the URL (and thus the bot token) — redact.
            raise TelegramError(
                f"{method}: {type(e).__name__}: {self._redact(str(e))}"
            ) from e
        if not data.get("ok"):
            raise TelegramError(f"{method}: {data.get('description', resp.status_code)}")
        return data["result"]

    def get_updates(self, offset: int | None, timeout: int = 25) -> list[dict]:
        """Long-poll; doubles as the scheduler's sleep."""
        params: dict = {"timeout": timeout, "allowed_updates": ["callback_query", "message"]}
        if offset is not None:
            params["offset"] = offset
        return self.api("getUpdates", http_timeout=timeout + 10, **params)

    def send_text(self, text: str, reply_markup: dict | None = None,
                  chat_id: str | None = None) -> dict:
        params: dict = {
            "chat_id": chat_id or self.chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.api("sendMessage", **params)

    def send_listing_alert(self, listing: Listing) -> dict:
        caption = format_listing_caption(listing)
        if listing.images:
            try:
                return self.api(
                    "sendPhoto",
                    chat_id=self.chat_id,
                    photo=listing.images[0],
                    caption=caption[:1024],
                    parse_mode="HTML",
                )
            except TelegramError as e:
                log.warning("sendPhoto failed (%s), falling back to text", e)
        return self.send_text(caption)

    def send_draft_approval(
        self, draft_id: int, listing: Listing, subject: str, body: str, to_email: str | None
    ) -> dict:
        recipient = (
            f"to <b>{html.escape(to_email)}</b>"
            if to_email
            else "— <i>no agency email found; approve to get copy-paste text + portal link</i>"
        )
        text = (
            f"✍️ <b>Draft enquiry</b> {recipient}\n"
            f"for {html.escape(listing.one_line())}\n"
            f"{html.escape(listing.url)}\n\n"
            f"<b>Subject:</b> {html.escape(subject)}\n\n"
            f"{html.escape(body)}"
        )
        keyboard = {
            "inline_keyboard": [
                [
                    {"text": "✅ Send", "callback_data": f"draft:send:{draft_id}"},
                    {"text": "✏️ Edit", "callback_data": f"draft:edit:{draft_id}"},
                    {"text": "⏭ Skip", "callback_data": f"draft:skip:{draft_id}"},
                ]
            ]
        }
        return self.send_text(text, reply_markup=keyboard)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self.api("answerCallbackQuery", callback_query_id=callback_id, text=text[:200])
        except TelegramError:
            pass

    def edit_message_text(self, message_id: int, text: str) -> None:
        try:
            self.api(
                "editMessageText",
                chat_id=self.chat_id,
                message_id=message_id,
                text=text[:4096],
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except TelegramError as e:
            log.warning("editMessageText failed: %s", e)


def format_listing_caption(listing: Listing) -> str:
    e = html.escape
    lines = [f"🏠 <b>{e(listing.one_line())}</b>"]

    facts = []
    if listing.furnish_type:
        facts.append(e(listing.furnish_type))
    if listing.available_date:
        facts.append(f"available {e(listing.available_date)}")
    if listing.size_sqft:
        facts.append(f"{listing.size_sqft} sqft")
    if facts:
        lines.append(" · ".join(facts))

    if listing.nearest_road and listing.nearest_road.get("distance_m", 9999) < 150:
        r = listing.nearest_road
        lines.append(f"🔊 {e(r['name'])} ({e(r['label'])}) {r['distance_m']}m away")
    if listing.commute_minutes:
        lines.append(
            "🚇 " + " · ".join(f"{e(k)}: {v} min" for k, v in listing.commute_minutes.items())
        )
    elif listing.stations:
        nearest = listing.stations[0]
        if nearest.get("name"):
            lines.append(f"🚇 {e(nearest['name'])} ({nearest.get('miles', '?')} mi)")

    if listing.score is not None:
        stars = "★" * round(listing.score / 2) + "☆" * (5 - round(listing.score / 2))
        lines.append(f"🎯 <b>{listing.score}/10</b> {stars}")
    if listing.score_reasons:
        lines.append(e(listing.score_reasons))

    if listing.agent_branch or listing.agent_name:
        lines.append(f"🏢 {e(listing.agent_branch or listing.agent_name)}")
    lines.append(e(listing.url))
    return "\n".join(lines)
