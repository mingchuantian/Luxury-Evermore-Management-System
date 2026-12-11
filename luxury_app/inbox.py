"""Customer-message inbox: storage layer and Instagram (Meta) intake.

Design (full write-up: INBOX_DESIGN.md)
---------------------------------------
Three collections, all written only by this module:

* ``inbox_events``        every payload we receive, stored verbatim before any parsing
                          (append-only; the source of truth that everything else can be
                          rebuilt from).
* ``inbox_messages``      one document per message, any channel.
* ``inbox_conversations`` one document per (channel, our account, customer).

Rules that keep old data readable forever (backups of v1 included):

1. Every document carries ``v`` – the schema version of the code that first wrote it.
2. Changes are additive only: fields are never renamed, removed or given a new type.
   A new meaning gets a new field. Readers treat any missing field as "unknown" and go
   through ``normalize_message`` / ``normalize_conversation``.
3. Raw first: the platform payload is stored before it is parsed; a newer parser can
   re-derive every parsed field from ``inbox_events`` (``reprocess_events``).
4. Deterministic ids (``ig:<account>:<message id>``): webhook retries, replays, a
   history import and a backup restore all merge instead of duplicating.
5. Derived data (AI, analytics) lives only under ``ann.<name>`` = {v, value, by, at}
   and never overwrites what the platform told us.
6. Times are naive UTC datetimes, like the rest of the database.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

import requests
from pymongo import ASCENDING, DESCENDING

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
PARSER_VERSION = 6          # 2: also reads "standby" deliveries; 3: WhatsApp Web capture; 4: bare WhatsApp Web ids; 5: WA dates from dividers + rebuilt conversation times; 6: WA name from the header (never its subtitle), quotes, file names, neighbour dates, mid-switch reads dropped

CHANNEL_INSTAGRAM = "instagram"
CHANNEL_WHATSAPP = "whatsapp"
CHANNEL_MESSENGER = "messenger"
CHANNEL_PREFIX = {CHANNEL_INSTAGRAM: "ig", CHANNEL_WHATSAPP: "wa", CHANNEL_MESSENGER: "fb"}

DIRECTION_IN = "in"
DIRECTION_OUT = "out"

# who produced a message
ORIGIN_CUSTOMER = "customer"
ORIGIN_BUSINESS_APP = "business_app"   # typed in the Instagram / WhatsApp app (or Meta Business Suite)
ORIGIN_SYSTEM = "system"               # sent through this system's API calls
ORIGIN_UNKNOWN = "unknown"             # outgoing, origin not known (history import)

# how we first learned about a message
SOURCE_WEBHOOK = "webhook"
SOURCE_BACKFILL = "backfill"
SOURCE_API = "api"
SOURCE_HISTORY_SYNC = "history_sync"

PREVIEW_CHARS = 200
PROFILE_MAX_AGE = timedelta(days=7)
MEDIA_MAX_BYTES = 50 * 1024 * 1024
GRAPH_TIMEOUT = 20
GRAPH_SLOW_TIMEOUT = 50          # Instagram conversation listings can take Meta a long time
BACKFILL_MESSAGES_PER_CONVERSATION = 20      # Meta only returns the newest 20 per conversation

SIGNATURE_HEADER = "X-Hub-Signature-256"
KEPT_HEADERS = ("User-Agent", "Content-Type", "X-Hub-Signature-256")


# ----------------------------------------------------------------------- basics
def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _from_ms(value) -> Optional[datetime]:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _from_iso(value) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if re.search(r"[+-]\d{4}$", text):          # Graph API: 2026-12-11T10:00:00+0000
        text = text[:-2] + ":" + text[-2:]
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _prefix(channel: str) -> str:
    return CHANNEL_PREFIX.get(channel, channel or "x")


def conversation_key(channel: str, account_id: str, customer_id: str) -> str:
    return f"{_prefix(channel)}:{account_id}:{customer_id}"


def message_key(channel: str, account_id: str, external_id: str) -> str:
    return f"{_prefix(channel)}:{account_id}:{external_id}"


class Collections:
    """The three inbox collections, passed around together."""

    def __init__(self, events, messages, conversations):
        self.events = events
        self.messages = messages
        self.conversations = conversations

    @classmethod
    def from_db(cls, db):
        return cls(db["inbox_events"], db["inbox_messages"], db["inbox_conversations"])


def ensure_indexes(colls: Collections) -> None:
    from .indexes import _safe_create_index

    try:
        _safe_create_index(colls.events, [("received_at", DESCENDING)])
        _safe_create_index(colls.events, [("parse.status", ASCENDING), ("received_at", ASCENDING)])
        _safe_create_index(colls.messages, [("conversation_id", ASCENDING), ("sent_at", ASCENDING)])
        _safe_create_index(colls.messages, [("channel", ASCENDING), ("sent_at", DESCENDING)])
        _safe_create_index(colls.messages, [("sent_at", DESCENDING)])
        _safe_create_index(colls.conversations, [("last_message_at", DESCENDING)])
        _safe_create_index(colls.conversations, [("channel", ASCENDING), ("last_message_at", DESCENDING)])
    except Exception:  # noqa: BLE001 – indexes help, they never block start-up
        logger.exception("Failed to ensure inbox indexes.")


# ----------------------------------------------------------------------- config
class Config:
    """Meta settings from the environment. Secrets never leave this object."""

    def __init__(self, env=os.environ):
        get = lambda name: (env.get(name) or "").strip()
        self.app_id = get("META_APP_ID")
        self.app_secret = get("META_APP_SECRET")
        self.verify_token = get("META_WEBHOOK_VERIFY_TOKEN")
        self.access_token = get("META_SYSTEM_TOKEN")
        self.page_access_token = get("META_PAGE_ACCESS_TOKEN")
        self.page_id = get("META_PAGE_ID")
        self.ig_account_id = get("META_IG_ACCOUNT_ID")
        self.graph_version = get("META_GRAPH_VERSION") or "v26.0"
        self.store_media = (get("INBOX_STORE_MEDIA") or "true").lower() not in ("0", "false", "no", "off")

    def status(self) -> Dict[str, bool]:
        """Which settings are present (never their values)."""
        return {
            "META_APP_ID": bool(self.app_id),
            "META_APP_SECRET": bool(self.app_secret),
            "META_WEBHOOK_VERIFY_TOKEN": bool(self.verify_token),
            "META_SYSTEM_TOKEN": bool(self.access_token or self.page_access_token),
            "META_PAGE_ID": bool(self.page_id),
            "META_IG_ACCOUNT_ID": bool(self.ig_account_id),
        }

    @property
    def graph_base(self) -> str:
        return f"https://graph.facebook.com/{self.graph_version}"


# ----------------------------------------------------------------- signatures
def verify_signature(app_secret: str, raw_body: bytes, header_value: str) -> bool:
    """Meta signs every webhook POST with the app secret (HMAC-SHA256 of the raw body)."""
    if not app_secret or not header_value or not header_value.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header_value.split("=", 1)[1].strip())


def verify_subscription(cfg: Config, mode: str, token: str, challenge: str) -> Optional[str]:
    """The GET handshake Meta does when the callback URL is saved."""
    if mode == "subscribe" and cfg.verify_token and token and hmac.compare_digest(cfg.verify_token, token):
        return challenge or ""
    return None


# ----------------------------------------------------------------------- events
def record_event(colls: Collections, *, provider: str, channel: str, kind: str, body: Any,
                 raw_size: int = 0, signature_ok: Optional[bool] = None,
                 headers: Optional[Dict[str, str]] = None, now: Optional[datetime] = None,
                 extra: Optional[Dict[str, Any]] = None) -> Any:
    """Store a payload exactly as received. Returns the event _id.

    ``extra`` adds top-level descriptive fields (e.g. ``device`` for browser capture);
    it can never replace the standard ones.
    """
    now = now or utc_now()
    doc = {
        "v": SCHEMA_VERSION,
        "provider": provider,
        "channel": channel,
        "kind": kind,
        "received_at": now,
        "signature_ok": signature_ok,
        "headers": {k: v for k, v in (headers or {}).items() if k in KEPT_HEADERS and k != SIGNATURE_HEADER},
        "raw_size": int(raw_size or 0),
        "body": body,
        "parse": {"status": "pending", "parser_version": PARSER_VERSION},
    }
    for name, value in (extra or {}).items():
        doc.setdefault(name, value)
    return colls.events.insert_one(doc).inserted_id


def channel_of(body: Any) -> str:
    obj = (body or {}).get("object") if isinstance(body, dict) else None
    return {"instagram": CHANNEL_INSTAGRAM, "page": CHANNEL_MESSENGER,
            "whatsapp_business_account": CHANNEL_WHATSAPP}.get(obj or "", "unknown")


def process_event(colls: Collections, event: Dict[str, Any], cfg: Optional[Config] = None,
                  now: Optional[datetime] = None) -> Dict[str, Any]:
    """Parse one stored event into messages / conversations. Safe to run again."""
    now = now or utc_now()
    result = {"messages": [], "conversations": [], "unhandled": []}
    try:
        kind = event.get("kind")
        body = event.get("body") or {}
        if kind == "webhook" and channel_of(body) == CHANNEL_INSTAGRAM:
            _process_instagram_webhook(colls, body, event["_id"], result, now)
            status = "ok"
        elif kind == SOURCE_BACKFILL and event.get("channel") == CHANNEL_INSTAGRAM:
            _process_instagram_backfill(colls, body, event["_id"], result, now,
                                        account_id=str(event.get("account_id") or ""))
            status = "ok"
        elif kind == "wa_web_capture":
            from . import inbox_wa_web
            inbox_wa_web.process_capture(colls, event, result, now)
            status = "ok"
        else:
            status = "ignored"
        parse = {"status": status, "parser_version": PARSER_VERSION, "at": now,
                 "messages": len(set(result["messages"])), "unhandled": sorted(set(result["unhandled"]))}
    except Exception as exc:  # noqa: BLE001 – the raw event stays; it can be reprocessed later
        logger.exception("Inbox event %s could not be parsed.", event.get("_id"))
        parse = {"status": "error", "parser_version": PARSER_VERSION, "at": now,
                 "error": f"{type(exc).__name__}: {exc}"[:500]}
    colls.events.update_one({"_id": event["_id"]}, {"$set": {"parse": parse}})
    result["status"] = parse["status"]
    return result


def reprocess_events(colls: Collections, *, only_unparsed: bool = True, limit: int = 500,
                     now: Optional[datetime] = None) -> Dict[str, int]:
    """Run the current parser over stored events (after a parser upgrade or a failure)."""
    query: Dict[str, Any] = {}
    if only_unparsed:
        query = {"$or": [{"parse.status": {"$in": ["pending", "error"]}},
                         {"parse.parser_version": {"$lt": PARSER_VERSION}}]}
    counts = {"events": 0, "ok": 0, "error": 0, "ignored": 0}
    for event in colls.events.find(query).sort("received_at", ASCENDING).limit(int(limit)):
        outcome = process_event(colls, event, now=now)
        counts["events"] += 1
        counts[outcome["status"]] = counts.get(outcome["status"], 0) + 1
    return counts


# ------------------------------------------------------------ instagram parsing
_ATTACHMENT_TYPES = {
    "image": "image", "video": "video", "audio": "audio", "file": "file",
    "share": "share", "story_mention": "story_mention", "reel": "reel", "ig_reel": "reel",
    "ig_post": "post", "template": "template", "fallback": "link", "location": "location",
}


def _ig_attachments(message: Dict[str, Any]) -> List[Dict[str, Any]]:
    found = []
    for att in message.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        payload = att.get("payload") or {}
        item = {"type": _ATTACHMENT_TYPES.get(att.get("type") or "", "other"),
                "provider_type": att.get("type"),
                "url": payload.get("url")}
        if payload.get("sticker_id"):
            item["type"] = "sticker"
            item["sticker_id"] = str(payload.get("sticker_id"))
        for name in ("title", "reel_video_id", "ig_post_media_id"):
            if payload.get(name):
                item[name] = payload.get(name)
        found.append(item)
    return found


def _ig_type(message: Dict[str, Any], attachments: List[Dict[str, Any]]) -> str:
    if message.get("is_unsupported"):
        return "unsupported"
    reply_to = message.get("reply_to") or {}
    if reply_to.get("story"):
        return "story_reply"
    if attachments:
        return attachments[0]["type"]
    if message.get("text"):
        return "text"
    return "other"


def _ig_message_fields(message: Dict[str, Any]) -> Dict[str, Any]:
    attachments = _ig_attachments(message)
    fields: Dict[str, Any] = {
        "type": _ig_type(message, attachments),
        "text": message.get("text"),
        "attachments": attachments,
        "unsupported": bool(message.get("is_unsupported")),
    }
    reply_to = message.get("reply_to") or {}
    if reply_to:
        fields["reply_to"] = {"message_id": reply_to.get("mid"),
                              "story": reply_to.get("story") or None}
    if message.get("quick_reply"):
        fields["quick_reply"] = message.get("quick_reply")
    if message.get("referral"):
        fields["referral"] = message.get("referral")
    return fields


def _process_instagram_webhook(colls, body, event_id, result, now) -> None:
    for entry in body.get("entry") or []:
        account_id = str(entry.get("id") or "")
        for item in entry.get("messaging") or []:
            _handle_ig_messaging(colls, account_id, item, event_id, result, now)
        # "standby": the conversation is handled by another app (e.g. Meta's AI agent in
        # Business Suite); we still receive every message, just not as the primary app.
        for item in entry.get("standby") or []:
            _handle_ig_messaging(colls, account_id, item, event_id, result, now)
        for change in entry.get("changes") or []:          # comments, mentions …: kept raw for now
            result["unhandled"].append(f"changes.{change.get('field')}")


def _handle_ig_messaging(colls, account_id, item, event_id, result, now) -> None:
    sender = str((item.get("sender") or {}).get("id") or "")
    recipient = str((item.get("recipient") or {}).get("id") or "")
    at = _from_ms(item.get("timestamp")) or now
    from_business = sender == account_id

    if "message" in item:
        message = item.get("message") or {}
        mid = message.get("mid")
        if not mid:
            result["unhandled"].append("message.no_mid")
            return
        is_out = bool(message.get("is_echo")) or from_business
        customer = recipient if is_out else sender
        key = message_key(CHANNEL_INSTAGRAM, account_id, mid)
        if message.get("is_deleted"):
            colls.messages.update_one({"_id": key}, {"$set": {"deleted": True, "deleted_at": at, "updated_at": now},
                                                     "$addToSet": {"event_ids": event_id}})
            result["messages"].append(key)
            return
        origin = ORIGIN_CUSTOMER
        if is_out:
            origin = ORIGIN_BUSINESS_APP
            app_id = str(message.get("app_id") or "")
            configured = (os.getenv("META_APP_ID") or "").strip()
            if app_id and configured and app_id == configured:
                origin = ORIGIN_SYSTEM
        upsert_message(colls, channel=CHANNEL_INSTAGRAM, account_id=account_id, customer_id=customer,
                       external_id=mid, direction=DIRECTION_OUT if is_out else DIRECTION_IN,
                       origin=origin, source=SOURCE_WEBHOOK, sender_id=sender, recipient_id=recipient,
                       sent_at=at, fields=_ig_message_fields(message), raw=message, event_id=event_id,
                       now=now, result=result)
        return

    customer = recipient if from_business else sender
    conv = conversation_key(CHANNEL_INSTAGRAM, account_id, customer)

    if "reaction" in item:
        reaction = item.get("reaction") or {}
        target = reaction.get("mid")
        if not target:
            result["unhandled"].append("reaction.no_mid")
            return
        key = message_key(CHANNEL_INSTAGRAM, account_id, target)
        by = "business" if from_business else "customer"
        colls.messages.update_one({"_id": key}, {"$pull": {"reactions": {"by": by}}})
        if (reaction.get("action") or "react") == "react":
            colls.messages.update_one({"_id": key}, {
                "$push": {"reactions": {"by": by, "reaction": reaction.get("reaction"),
                                        "emoji": reaction.get("emoji"), "at": at}},
                "$set": {"updated_at": now}, "$addToSet": {"event_ids": event_id}})
        result["messages"].append(key)
        return

    if "read" in item:
        read = item.get("read") or {}
        if read.get("mid"):
            key = message_key(CHANNEL_INSTAGRAM, account_id, read.get("mid"))
            colls.messages.update_one({"_id": key}, {"$set": {"status.read_at": at, "updated_at": now}})
            result["messages"].append(key)
        if not from_business:
            colls.conversations.update_one({"_id": conv}, {"$max": {"customer_read_at": at}})
        return

    if "message_edit" in item:
        edit = item.get("message_edit") or {}
        if edit.get("mid"):
            key = message_key(CHANNEL_INSTAGRAM, account_id, edit.get("mid"))
            colls.messages.update_one({"_id": key}, {
                "$set": {"text": edit.get("text"), "updated_at": now},
                "$push": {"edits": {"text": edit.get("text"), "num_edit": edit.get("num_edit"), "at": at}},
                "$addToSet": {"event_ids": event_id}})
            result["messages"].append(key)
        return

    if "postback" in item:
        postback = item.get("postback") or {}
        mid = postback.get("mid") or f"postback-{item.get('timestamp')}-{sender}"
        upsert_message(colls, channel=CHANNEL_INSTAGRAM, account_id=account_id, customer_id=customer,
                       external_id=mid, direction=DIRECTION_IN, origin=ORIGIN_CUSTOMER,
                       source=SOURCE_WEBHOOK, sender_id=sender, recipient_id=recipient, sent_at=at,
                       fields={"type": "postback", "text": postback.get("title"), "attachments": [],
                               "postback": {"title": postback.get("title"), "payload": postback.get("payload")}},
                       raw=postback, event_id=event_id, now=now, result=result)
        return

    if "referral" in item:
        colls.conversations.update_one({"_id": conv}, {"$set": {"last_referral": {
            **(item.get("referral") or {}), "at": at}, "updated_at": now}})
        result["conversations"].append(conv)
        return

    result["unhandled"].append("messaging." + ",".join(sorted(k for k in item if k not in (
        "sender", "recipient", "timestamp"))))   # e.g. pass/take_thread_control: kept raw


def _process_instagram_backfill(colls, body, event_id, result, now, account_id: str) -> None:
    """One Conversations API response: {id, participants, messages: {data: [...]}}."""
    participants = [p for p in ((body.get("participants") or {}).get("data") or []) if isinstance(p, dict)]
    customer = next((p for p in participants if str(p.get("id")) != account_id), None)
    if not account_id or not customer:
        result["unhandled"].append("backfill.participants")
        return
    customer_id = str(customer.get("id"))
    conv = conversation_key(CHANNEL_INSTAGRAM, account_id, customer_id)
    for message in ((body.get("messages") or {}).get("data") or []):
        if not isinstance(message, dict) or not message.get("id"):
            continue
        sender = str((message.get("from") or {}).get("id") or "")
        is_out = sender == account_id
        attachments = []
        for att in ((message.get("attachments") or {}).get("data") or []):
            image = att.get("image_data") or {}
            video = att.get("video_data") or {}
            kind = "image" if image else "video" if video else "file" if att.get("file_url") else "other"
            attachments.append({"type": kind, "provider_type": att.get("mime_type") or kind,
                                "url": image.get("url") or video.get("url") or att.get("file_url"),
                                "mime": att.get("mime_type"), "name": att.get("name"), "size": att.get("size")})
        for share in ((message.get("shares") or {}).get("data") or []):
            attachments.append({"type": "share", "provider_type": "share", "url": share.get("link"),
                                "title": share.get("name")})
        story = message.get("story") or {}
        if story.get("mention"):
            attachments.append({"type": "story_mention", "provider_type": "story_mention",
                                "url": (story.get("mention") or {}).get("link")})
        fields = {"text": message.get("message") or None, "attachments": attachments,
                  "unsupported": bool(message.get("is_unsupported"))}
        if story.get("reply_to"):
            fields["reply_to"] = {"message_id": None, "story": story.get("reply_to")}
            fields["type"] = "story_reply"
        else:
            fields["type"] = ("unsupported" if fields["unsupported"] else attachments[0]["type"] if attachments
                              else "text" if fields["text"] else "other")
        recipient = customer_id if is_out else account_id
        upsert_message(colls, channel=CHANNEL_INSTAGRAM, account_id=account_id, customer_id=customer_id,
                       external_id=str(message["id"]), direction=DIRECTION_OUT if is_out else DIRECTION_IN,
                       origin=ORIGIN_UNKNOWN if is_out else ORIGIN_CUSTOMER, source=SOURCE_BACKFILL,
                       sender_id=sender, recipient_id=recipient,
                       sent_at=_from_iso(message.get("created_time")) or now, fields=fields, raw=message,
                       event_id=event_id, now=now, result=result, replace_content=False)
    if customer.get("username"):      # after the messages, so the conversation exists
        colls.conversations.update_one({"_id": conv}, {"$set": {"customer.username": customer.get("username")}})


# ------------------------------------------------------------------- writing
def upsert_message(colls: Collections, *, channel: str, account_id: str, customer_id: str, external_id: str,
                   direction: str, origin: str, source: str, sender_id: str, recipient_id: str,
                   sent_at: datetime, fields: Dict[str, Any], raw: Any, event_id: Any, now: datetime,
                   result: Optional[Dict[str, list]] = None, replace_content: bool = True) -> Tuple[str, bool]:
    """Insert or update one message and keep its conversation current.

    ``replace_content=False`` (history import) only fills a message we have not seen;
    a webhook copy, which is richer, always wins.
    """
    key = message_key(channel, account_id, external_id)
    conv = conversation_key(channel, account_id, customer_id)
    first_seen = {
        "v": SCHEMA_VERSION, "channel": channel, "account_id": account_id, "conversation_id": conv,
        "external_id": external_id, "direction": direction, "origin": origin, "source": source,
        "sender_id": sender_id, "recipient_id": recipient_id, "received_at": now,
    }
    content = dict(fields)
    content["sent_at"] = sent_at
    content["raw"] = raw
    update: Dict[str, Any] = {"$addToSet": {"event_ids": event_id}, "$set": {"updated_at": now}}
    if replace_content:
        update["$setOnInsert"] = first_seen
        update["$set"].update(content)
    else:
        update["$setOnInsert"] = {**first_seen, **content}
    outcome = colls.messages.update_one({"_id": key}, update, upsert=True)
    is_new = outcome.upserted_id is not None
    if not is_new and origin != ORIGIN_UNKNOWN:   # history import first, webhook copy later
        colls.messages.update_one({"_id": key, "origin": ORIGIN_UNKNOWN}, {"$set": {"origin": origin}})
    touch_conversation(colls, conv, channel=channel, account_id=account_id, customer_id=customer_id,
                       message_id=key, direction=direction, sent_at=sent_at, type_=content.get("type"),
                       text=content.get("text"), is_new=is_new, now=now)
    if result is not None:
        result["messages"].append(key)
        result["conversations"].append(conv)
    return key, is_new


def touch_conversation(colls: Collections, conv: str, *, channel: str, account_id: str, customer_id: str,
                       message_id: str, direction: str, sent_at: datetime, type_: Optional[str],
                       text: Optional[str], is_new: bool, now: datetime) -> None:
    update: Dict[str, Any] = {
        "$setOnInsert": {"v": SCHEMA_VERSION, "channel": channel, "account_id": account_id,
                         "customer": {"id": customer_id}, "created_at": now},
        "$min": {"first_message_at": sent_at},
        "$max": {"last_message_at": sent_at,
                 ("last_inbound_at" if direction == DIRECTION_IN else "last_outbound_at"): sent_at},
        "$set": {"updated_at": now},
    }
    if is_new:
        update["$inc"] = {f"counts.{direction}": 1}
    colls.conversations.update_one({"_id": conv}, update, upsert=True)
    preview = {"id": message_id, "direction": direction, "type": type_,
               "text": (text or "")[:PREVIEW_CHARS] or None, "at": sent_at}
    colls.conversations.update_one(
        {"_id": conv, "$or": [{"last_message.at": {"$lte": sent_at}}, {"last_message": {"$exists": False}}]},
        {"$set": {"last_message": preview}})


# ------------------------------------------------------------------- reading
def normalize_message(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Fill defaults so readers work with any stored version (v1 backups included)."""
    if doc is None:
        return None
    out = dict(doc)
    out.setdefault("v", 1)
    out.setdefault("text", None)
    out.setdefault("attachments", [])
    out.setdefault("reactions", [])
    out.setdefault("edits", [])
    out.setdefault("status", {})
    out.setdefault("deleted", False)
    out.setdefault("unsupported", False)
    out.setdefault("origin", ORIGIN_UNKNOWN)
    out.setdefault("type", "text" if out.get("text") else "other")
    out.setdefault("ann", {})
    return out


def normalize_conversation(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if doc is None:
        return None
    out = dict(doc)
    out.setdefault("v", 1)
    customer = dict(out.get("customer") or {})
    customer.setdefault("id", None)
    customer.setdefault("username", None)
    customer.setdefault("name", None)
    out["customer"] = customer
    counts = dict(out.get("counts") or {})
    counts.setdefault("in", 0)
    counts.setdefault("out", 0)
    out["counts"] = counts
    out.setdefault("last_message", None)
    out.setdefault("ann", {})
    return out


def display_name(conversation: Dict[str, Any]) -> str:
    customer = (conversation or {}).get("customer") or {}
    if customer.get("username"):
        return "@" + customer["username"]
    return customer.get("name") or str(customer.get("id") or "?")


def recent_conversations(colls: Collections, limit: int = 30) -> List[Dict[str, Any]]:
    cursor = colls.conversations.find({}).sort("last_message_at", DESCENDING).limit(int(limit))
    return [normalize_conversation(doc) for doc in cursor]


def stats(colls: Collections) -> Dict[str, Any]:
    last_event = colls.events.find_one({}, sort=[("received_at", DESCENDING)])
    return {
        "events": colls.events.count_documents({}),
        "events_failed": colls.events.count_documents({"parse.status": "error"}),
        "messages": colls.messages.count_documents({}),
        "conversations": colls.conversations.count_documents({}),
        "last_event_at": (last_event or {}).get("received_at"),
    }


# ------------------------------------------------------------------ Graph API
class GraphError(Exception):
    def __init__(self, message: str, code: Any = None, subcode: Any = None, status: int = 0):
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.status = status


def graph(cfg: Config, method: str, path: str, token: str, params: Optional[Dict[str, Any]] = None,
          session=None, timeout: Optional[float] = None) -> Dict[str, Any]:
    if not token:
        raise GraphError("没有配置访问令牌（META_SYSTEM_TOKEN）")
    http = session or requests
    url = path if path.startswith("http") else f"{cfg.graph_base}/{path.lstrip('/')}"
    query = dict(params or {})
    query["access_token"] = token
    wait = timeout or GRAPH_TIMEOUT
    try:
        if method == "GET":
            response = http.get(url, params=query, timeout=wait)
        else:
            response = http.post(url, data=query, timeout=wait)
    except requests.Timeout:
        raise GraphError(f"Meta 在 {int(wait)} 秒内没有回应，稍后再试一次")
    try:
        data = response.json()
    except ValueError:
        raise GraphError(f"Meta 返回了无法解析的内容（HTTP {response.status_code}）", status=response.status_code)
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        raise GraphError(err.get("message") or "Meta API error", code=err.get("code"),
                         subcode=err.get("error_subcode"), status=response.status_code)
    return data


_page_token_cache: Dict[str, Tuple[str, datetime]] = {}
_page_token_lock = threading.Lock()


def page_token(cfg: Config, session=None) -> str:
    """Page access token (needed for Instagram messaging) derived from the system-user token."""
    if cfg.page_access_token:
        return cfg.page_access_token
    if not cfg.page_id:
        raise GraphError("没有配置 META_PAGE_ID")
    with _page_token_lock:
        cached = _page_token_cache.get(cfg.page_id)
        if cached and cached[1] > utc_now():
            return cached[0]
    data = graph(cfg, "GET", cfg.page_id, cfg.access_token, {"fields": "access_token"}, session=session)
    token = data.get("access_token")
    if not token:
        raise GraphError("拿不到主页令牌：系统用户可能没有被授权访问这个 Facebook 主页")
    with _page_token_lock:
        _page_token_cache[cfg.page_id] = (token, utc_now() + timedelta(hours=12))
    return token


def ig_account_id(cfg: Config, session=None) -> str:
    if cfg.ig_account_id:
        return cfg.ig_account_id
    data = graph(cfg, "GET", cfg.page_id, page_token(cfg, session),
                 {"fields": "instagram_business_account"}, session=session)
    return str((data.get("instagram_business_account") or {}).get("id") or "")


def explain_error(exc: Exception) -> str:
    """A plain-Chinese hint for the errors people actually hit."""
    text = str(exc)
    code = getattr(exc, "code", None)
    lower = text.lower()
    if "access to messages" in lower or "allow access" in lower or code == 230:
        return (text + "\n→ 需要在 Instagram App 里打开“允许访问消息”："
                "设置 → 消息和快拍回复 → 消息控制 → 已关联的工具；新版 App 也可能在 "
                "设置 → 商家工具和控制 / 创作者工具和控制 → 已关联的工具。")
    if code == 190:
        return text + "\n→ 令牌无效或已被撤销：在企业设置 → 系统用户里重新生成，并更新服务器 .env。"
    if code in (10, 200) or "permission" in lower:
        return text + "\n→ 权限不足：检查 App 的权限是否已添加，以及系统用户是否被授权访问主页。"
    return text


def check_connection(cfg: Config, session=None) -> List[Dict[str, Any]]:
    """Step-by-step health check for the Admin page. Never raises."""
    steps: List[Dict[str, Any]] = []

    def step(name, fn):
        try:
            detail = fn()
            steps.append({"name": name, "ok": True, "detail": detail})
            return True
        except Exception as exc:  # noqa: BLE001
            steps.append({"name": name, "ok": False, "detail": explain_error(exc)})
            return False

    missing = [k for k, ok in cfg.status().items() if not ok and k not in ("META_IG_ACCOUNT_ID", "META_APP_ID")]
    steps.append({"name": "服务器配置", "ok": not missing,
                  "detail": "齐全" if not missing else "缺少：" + ", ".join(missing)})
    if not (cfg.access_token or cfg.page_access_token) or not cfg.page_id:
        return steps
    if not step("主页令牌", lambda: "已取得" if page_token(cfg, session) else ""):
        return steps

    def page_info():
        data = graph(cfg, "GET", cfg.page_id, page_token(cfg, session),
                     {"fields": "name,instagram_business_account{id,username}"}, session=session)
        ig = data.get("instagram_business_account") or {}
        if not ig:
            raise GraphError("这个 Facebook 主页没有关联 Instagram 专业账号")
        return f"主页：{data.get('name')}；Instagram：@{ig.get('username')}（ID {ig.get('id')}）"

    if not step("主页与 Instagram 关联", page_info):
        return steps

    def conversations():
        data = graph(cfg, "GET", f"{cfg.page_id}/conversations", page_token(cfg, session),
                     {"platform": "instagram", "limit": 1, "fields": "id"}, session=session,
                     timeout=GRAPH_SLOW_TIMEOUT)
        return "可以读取私信" + ("（已有对话）" if data.get("data") else "（暂时没有对话）")

    step("读取 Instagram 私信", conversations)

    def subscription():
        data = graph(cfg, "GET", f"{cfg.page_id}/subscribed_apps", page_token(cfg, session), session=session)
        apps = data.get("data") or []
        mine = [a for a in apps if not cfg.app_id or str(a.get("id")) == cfg.app_id]
        if not mine:
            raise GraphError("主页还没有订阅本 App 的消息推送：点“订阅主页消息推送”")
        return "已订阅：" + ", ".join(mine[0].get("subscribed_fields") or []) if mine[0].get(
            "subscribed_fields") else "已订阅"

    step("主页消息推送订阅", subscription)
    return steps


SUBSCRIBE_FIELDS = ("messages", "messaging_postbacks", "message_reactions", "message_reads",
                    "message_echoes", "messaging_referrals")


def subscribe_page(cfg: Config, session=None) -> str:
    token = page_token(cfg, session)
    try:
        graph(cfg, "POST", f"{cfg.page_id}/subscribed_apps", token,
              {"subscribed_fields": ",".join(SUBSCRIBE_FIELDS)}, session=session)
        return ",".join(SUBSCRIBE_FIELDS)
    except GraphError:
        graph(cfg, "POST", f"{cfg.page_id}/subscribed_apps", token, {"subscribed_fields": "messages"},
              session=session)
        return "messages"


# ------------------------------------------------------------- history import
BACKFILL_FIELDS = ("messages.limit({n}){{id,created_time,from,to,message,is_unsupported,"
                   "attachments{{id,mime_type,name,size,image_data{{url,preview_url,width,height}},"
                   "video_data{{url,preview_url}},file_url}},shares{{link,name}},story}}")


def backfill_step(colls: Collections, cfg: Config, after: str = "", page_size: int = 2,
                  session=None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Import one page of Instagram conversations (newest 20 messages each).

    Stateless: the caller passes back ``next`` until it is empty, so it works with any
    number of web workers. Every response is stored as an event first.
    """
    token = page_token(cfg, session)
    account_id = ig_account_id(cfg, session)
    params = {"platform": "instagram", "fields": "id,updated_time,participants", "limit": int(page_size)}
    if after:
        params["after"] = after
    listing = graph(cfg, "GET", f"{cfg.page_id}/conversations", token, params, session=session,
                    timeout=GRAPH_SLOW_TIMEOUT)
    imported = {"conversations": 0, "messages": 0}
    for conv in listing.get("data") or []:
        fields = BACKFILL_FIELDS.format(n=BACKFILL_MESSAGES_PER_CONVERSATION)
        try:
            detail = graph(cfg, "GET", str(conv.get("id")), token, {"fields": f"participants,{fields}"},
                           session=session, timeout=GRAPH_SLOW_TIMEOUT)
        except GraphError:   # an unknown field on a newer Graph version: retry with the basics
            detail = graph(cfg, "GET", str(conv.get("id")), token, {
                "fields": f"participants,messages.limit({BACKFILL_MESSAGES_PER_CONVERSATION})"
                          "{id,created_time,from,to,message}"}, session=session, timeout=GRAPH_SLOW_TIMEOUT)
        event_id = record_event(colls, provider="meta", channel=CHANNEL_INSTAGRAM, kind=SOURCE_BACKFILL,
                                body=detail, raw_size=len(json.dumps(detail, default=str)), now=now)
        colls.events.update_one({"_id": event_id}, {"$set": {"account_id": account_id}})
        outcome = process_event(colls, colls.events.find_one({"_id": event_id}), now=now)
        imported["conversations"] += 1
        imported["messages"] += len(set(outcome["messages"]))
    paging = listing.get("paging") or {}
    next_cursor = (paging.get("cursors") or {}).get("after") if paging.get("next") else ""
    return {**imported, "next": next_cursor or ""}


# ------------------------------------------------------- follow-ups (background)
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="inbox")


def follow_up(colls: Collections, cfg: Config, result: Dict[str, Any], store=None) -> None:
    """After a webhook: fetch customer profiles and copy media to OSS, off the request thread."""
    conversations = sorted(set(result.get("conversations") or []))
    messages = sorted(set(result.get("messages") or []))
    if not conversations and not messages:
        return

    def run():
        for conv in conversations:
            try:
                refresh_profile(colls, cfg, conv)
            except Exception:  # noqa: BLE001
                logger.warning("Inbox profile refresh failed for %s", conv, exc_info=True)
        if store is not None and cfg.store_media:
            for key in messages:
                try:
                    store_media(colls, store, key)
                except Exception:  # noqa: BLE001
                    logger.warning("Inbox media copy failed for %s", key, exc_info=True)

    _executor.submit(run)


def refresh_profile(colls: Collections, cfg: Config, conv_key: str, session=None,
                    now: Optional[datetime] = None, force: bool = False) -> bool:
    now = now or utc_now()
    conv = colls.conversations.find_one({"_id": conv_key})
    if not conv or conv.get("channel") != CHANNEL_INSTAGRAM:
        return False
    customer = conv.get("customer") or {}
    fetched = customer.get("profile_fetched_at")
    if not force and fetched and fetched > now - PROFILE_MAX_AGE:
        return False
    if not (cfg.access_token or cfg.page_access_token) or not cfg.page_id:
        return False
    data = graph(cfg, "GET", str(customer.get("id")), page_token(cfg, session),
                 {"fields": "name,username,profile_pic,follower_count,is_verified_user,"
                            "is_user_follow_business,is_business_follow_user"}, session=session)
    update = {"customer.profile_fetched_at": now, "customer.profile_raw": data}
    for name in ("name", "username", "profile_pic", "follower_count", "is_verified_user",
                 "is_user_follow_business", "is_business_follow_user"):
        if name in data:
            update[f"customer.{name}"] = data[name]
    colls.conversations.update_one({"_id": conv_key}, {"$set": update})
    return True


_EXT_BY_MIME = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp",
                "video/mp4": ".mp4", "video/quicktime": ".mov", "audio/mpeg": ".mp3", "audio/mp4": ".m4a",
                "audio/aac": ".aac", "audio/ogg": ".ogg", "application/pdf": ".pdf"}
_STORABLE = {"image", "video", "audio", "file", "sticker"}


def media_key(message_id: str, index: int, mime: str, sent_at: Optional[datetime]) -> str:
    from . import media_store

    month = (sent_at or utc_now()).strftime("%Y%m")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", message_id)[-120:]
    ext = _EXT_BY_MIME.get((mime or "").split(";")[0].strip().lower(), ".bin")
    return f"{media_store.media_prefix()}_inbox/{month}/{safe}_{index}{ext}"


def store_media(colls: Collections, store, message_id: str, session=None, now: Optional[datetime] = None) -> int:
    """Copy a message's media from Meta's CDN (links expire) into OSS. Returns files copied."""
    now = now or utc_now()
    doc = colls.messages.find_one({"_id": message_id})
    if not doc:
        return 0
    http = session or requests
    copied = 0
    for index, att in enumerate(doc.get("attachments") or []):
        if att.get("storage") or not att.get("url") or att.get("type") not in _STORABLE:
            continue
        response = http.get(att["url"], timeout=60, stream=True)
        if getattr(response, "status_code", 200) != 200:
            continue
        mime = (response.headers.get("Content-Type") or att.get("mime") or "").split(";")[0].strip()
        data = b""
        for chunk in response.iter_content(1024 * 256):
            data += chunk
            if len(data) > MEDIA_MAX_BYTES:
                break
        if len(data) > MEDIA_MAX_BYTES or not data:
            continue
        key = media_key(message_id, index, mime, doc.get("sent_at"))
        store.put_bytes(key, data)
        colls.messages.update_one({"_id": message_id}, {"$set": {
            f"attachments.{index}.storage": {"key": key, "bytes": len(data), "mime": mime, "at": now}}})
        copied += 1
    return copied
