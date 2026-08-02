"""Handle Telegram updates: draft approval buttons and edit replies.

Flow: draft card arrives with ✅ Send / ✏️ Edit / ⏭ Skip.
- Send: email goes out via the user's SMTP (or, with no address/SMTP, the user
  gets copy-paste text + the portal link).
- Edit: the user's NEXT plain message becomes the new body, and a fresh
  approval card is sent.
- Skip: draft closed, listing marked skipped.
"""

from __future__ import annotations

import html
import logging
import time

from .config import Config
from .notify import Telegram, TelegramError
from .notion import NotionSync
from .sender import SendError, send_email, smtp_configured
from .store import Store

log = logging.getLogger("flatfind.approvals")


def process_updates(
    cfg: Config, store: Store, telegram: Telegram, timeout: int = 25, llm=None
) -> None:
    """One getUpdates long-poll; handles everything it returns. Never raises."""
    offset = store.get_kv("tg_offset")
    try:
        updates = telegram.get_updates(int(offset) if offset else None, timeout=timeout)
    except (TelegramError, ValueError, OSError) as e:
        log.warning("getUpdates failed: %s", e)
        # Fast-failing getUpdates would otherwise busy-spin the loop at 100% CPU.
        time.sleep(min(5, max(1, timeout)))
        return
    for update in updates:
        try:
            _handle_update(cfg, store, telegram, update, llm)
        except Exception as e:  # noqa: BLE001 — one bad update must not stall the queue
            log.error("Update %s failed: %s", update.get("update_id"), e)
        store.set_kv("tg_offset", str(update["update_id"] + 1))


def _handle_update(cfg: Config, store: Store, telegram: Telegram, update: dict, llm=None) -> None:
    if "callback_query" in update:
        _handle_callback(cfg, store, telegram, update["callback_query"])
    elif "message" in update:
        _handle_message(cfg, store, telegram, update["message"], llm)


def _authorized(cfg: Config, chat_id) -> bool:
    return str(chat_id) == str(cfg.secrets.telegram_chat_id)


def _handle_callback(cfg: Config, store: Store, telegram: Telegram, cq: dict) -> None:
    data = cq.get("data") or ""
    chat_id = (cq.get("message") or {}).get("chat", {}).get("id")
    if not _authorized(cfg, chat_id):
        telegram.answer_callback(cq["id"], "Not your agent.")
        return
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "draft":
        telegram.answer_callback(cq["id"])
        return
    _, action, draft_id_s = parts
    draft = store.get_draft(int(draft_id_s))
    if draft is None:
        telegram.answer_callback(cq["id"], "Draft not found.")
        return
    if draft["status"] == "sending":
        telegram.answer_callback(
            cq["id"], "A send was interrupted — check your mailbox's Sent folder first."
        )
        return
    if draft["status"] not in ("pending", "editing"):
        telegram.answer_callback(cq["id"], f"Already {draft['status']}.")
        return

    if action == "skip":
        store.update_draft(draft["id"], status="skipped")
        store.set_status(draft["listing_uid"], "skipped")
        store.log("draft_skipped", draft["listing_uid"], {"draft_id": draft["id"]})
        NotionSync(cfg).listing_closed(draft["listing_uid"])
        telegram.answer_callback(cq["id"], "Skipped.")
        _finalize_card(telegram, draft, "⏭ <b>Skipped</b>")
    elif action == "edit":
        store.update_draft(draft["id"], status="editing")
        store.set_kv("editing_draft", str(draft["id"]))
        telegram.answer_callback(cq["id"], "Reply with the new body text.")
        telegram.send_text(
            f"✏️ Editing draft #{draft['id']}. Send the replacement body text"
            " as your next message (subject stays the same)."
        )
    elif action == "send":
        _handle_send(cfg, store, telegram, cq, draft)


def _handle_send(cfg: Config, store: Store, telegram: Telegram, cq: dict, draft) -> None:
    listing = store.get_listing(draft["listing_uid"])
    if draft["to_email"] and smtp_configured(cfg):
        # 'sending' is committed BEFORE the SMTP call: if we crash mid-send, a
        # replayed button tap must not silently email the agency twice.
        store.update_draft(draft["id"], status="sending")
        try:
            send_email(cfg, draft["to_email"], draft["subject"], draft["body"])
        except SendError as e:
            store.update_draft(draft["id"], status="pending")  # safe: nothing left our machine
            telegram.answer_callback(cq["id"], "Send failed!")
            telegram.send_text(
                f"❌ Could not send draft #{draft['id']}: {html.escape(str(e))}\n"
                "The draft card's buttons still work — fix SMTP and tap Send again."
            )
            return
        store.update_draft(draft["id"], status="sent", sent_at=time.time())
        store.set_status(draft["listing_uid"], "sent")
        store.log("sent", draft["listing_uid"], {"draft_id": draft["id"], "to": draft["to_email"]})
        NotionSync(cfg).listing_outreach_sent(draft["listing_uid"], draft["to_email"])
        telegram.answer_callback(cq["id"], "Sent ✅")
        _finalize_card(telegram, draft, f"✅ <b>Sent</b> to {html.escape(draft['to_email'])}")
    else:
        # No email or no SMTP — hand the user everything for a 20-second manual
        # send. Deliver the copy-paste text FIRST; only then close the draft.
        reason = (
            "no agency email was found"
            if not draft["to_email"]
            else "SMTP isn't configured"
        )
        enquiry_url = listing.url if listing else ""
        try:
            telegram.send_text(
                f"📋 Approved, but {reason} — send it yourself:\n"
                f"1. Open the listing: {html.escape(enquiry_url)}\n"
                "2. Hit the portal's <i>Email agent</i> button\n"
                "3. Paste:\n\n"
                f"<b>Subject:</b> {html.escape(draft['subject'])}\n\n"
                f"<code>{html.escape(draft['body'])}</code>"
            )
        except TelegramError as e:
            log.error("Copy-paste delivery failed: %s", e)
            telegram.answer_callback(cq["id"], "Failed — tap Send again.")
            return  # draft stays pending; the button remains usable
        store.update_draft(draft["id"], status="manual")
        store.set_status(draft["listing_uid"], "sent")
        store.log("manual_send", draft["listing_uid"], {"draft_id": draft["id"]})
        NotionSync(cfg).listing_outreach_sent(draft["listing_uid"], draft["to_email"])
        telegram.answer_callback(cq["id"], "Copy-paste ready.")
        _finalize_card(telegram, draft, "📋 <b>Approved</b> (manual send)")


def _handle_message(
    cfg: Config, store: Store, telegram: Telegram, msg: dict, llm=None
) -> None:
    chat_id = (msg.get("chat") or {}).get("id")
    if not _authorized(cfg, chat_id):
        return
    text = (msg.get("text") or "").strip()
    if not text:
        return
    editing = store.get_kv("editing_draft")
    if editing:
        draft = store.get_draft(int(editing))
        store.set_kv("editing_draft", "")
        if draft and draft["status"] == "editing":
            if text.startswith("/"):
                # A command is never an email body — treat it as cancel.
                store.update_draft(draft["id"], status="pending")
                telegram.send_text(
                    "✏️ Edit cancelled — the original draft card's buttons still work."
                )
                return
            store.update_draft(draft["id"], body=text, status="pending")
            listing = store.get_listing(draft["listing_uid"])
            if listing:
                sent = telegram.send_draft_approval(
                    draft["id"], listing, draft["subject"], text, draft["to_email"]
                )
                store.update_draft(draft["id"], tg_message_id=sent.get("message_id"))
            return
    # Everything else — slash commands and plain English — goes to the chat router.
    from .chat import handle_text

    handle_text(cfg, store, telegram, text, llm)


def _finalize_card(telegram: Telegram, draft, status_line: str) -> None:
    """Replace the draft card's text so stale buttons disappear."""
    if draft["tg_message_id"]:
        telegram.edit_message_text(
            draft["tg_message_id"],
            f"{status_line}\n\n<b>Subject:</b> {html.escape(draft['subject'])}\n\n"
            f"{html.escape(draft['body'])}",
        )
