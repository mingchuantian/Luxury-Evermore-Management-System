"""WhatsApp Web capture: messages read by the "LE WhatsApp 记录" browser extension.

The extension runs on a computer that keeps https://web.whatsapp.com open. It only
reads what WhatsApp Web already shows on screen (no automation, nothing is sent)
and posts batches to ``/inbox/capture/wa-web``. Each batch is stored verbatim in
``inbox_events`` (provider ``wa_web_ext``) and then parsed into the same
``inbox_messages`` / ``inbox_conversations`` documents as every other channel.

Identifiers
-----------
WhatsApp Web marks each message row with ``data-id``. Until late 2026 it was
``<fromMe true|false>_<chat jid>_<message id>[_<participant jid>]``; since Dec 2026 it is the
bare message id, so the extension also sends ``from_me`` (read from the bubble) and the chat
title, and a chat without a visible number is keyed ``name:<contact name>``. Either way the
``data-id`` is the message ``external_id``: replays, re-renders and two computers watching the
same number all merge.

Batch format (``v`` 1)::

    {"v": 1, "ext_version": "0.1.0", "device": "shop-pc",
     "account": {"wid": "6591234567:12@c.us"}, "tz_offset_min": -480,
     "items": [
       {"kind": "message", "data_id": "...", "chat_title": "Alice", "pre": "[10:21 pm, 11/12/2026] Alice: ",
        "text": "hi", "type": "text", "icons": ["..."], "seen_at": "2026-12-11T14:21:30.000Z"},
       {"kind": "chat_preview", "chat_title": "Alice", "preview": "hi", "time_label": "10:21 pm",
        "unread": 1, "seen_at": "..."}
     ]}

Chat previews are kept in the raw event only (they have no message id); a message is
recorded once the chat is opened on that computer.
"""

import hmac
import os
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from . import inbox

PROVIDER = "wa_web_ext"
KIND_CAPTURE = "wa_web_capture"
KIND_HEARTBEAT = "wa_web_heartbeat"
SOURCE_WEB_CAPTURE = "web_capture"
MAX_ITEMS = 500
MAX_TEXT = 20000

_DATA_ID = re.compile(r"^(true|false)_([^_]+@[a-z.]+)_([A-Za-z0-9]+)(?:_(.+))?$")
_BARE_ID = re.compile(r"^[A-Za-z0-9]{8,64}$")          # WhatsApp Web since Dec 2026: message id only
_PHONE = re.compile(r"^\+?[\d\s\-()]{7,}$")
_PRE = re.compile(
    r"^\s*\[\s*(\d{1,2})[:.](\d{2})(?:[:.]\d{2})?\s*([ap]\.?\s?m\.?)?\s*,\s*"
    r"(\d{1,4})[/.\-](\d{1,2})[/.\-](\d{1,4})\s*\]\s*(.*?)\s*:?\s*$",
    re.IGNORECASE)
_LABEL = re.compile(r"^\s*(\d{1,2})[:.](\d{2})\s*([ap]\.?\s?m\.?)?\s*$", re.IGNORECASE)
_TYPES = {"text", "image", "video", "audio", "voice", "file", "sticker", "location", "contact",
          "poll", "deleted", "system", "other"}


# ------------------------------------------------------------------ settings
def capture_tokens(env=os.environ) -> Dict[str, str]:
    """``INBOX_CAPTURE_TOKENS="shop-pc:<long random>,office:<long random>"`` → {token: device}."""
    tokens: Dict[str, str] = {}
    for part in (env.get("INBOX_CAPTURE_TOKENS") or "").split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, token = part.partition(":")
        if not sep:
            name, token = "device", name
        token = token.strip()
        if len(token) >= 16:
            tokens[token] = name.strip() or "device"
    return tokens


def device_for(auth_header: str, env=os.environ) -> Optional[str]:
    """Which configured device a ``Bearer <token>`` header belongs to (constant-time compare)."""
    if not auth_header or not auth_header.lower().startswith("bearer "):
        return None
    given = auth_header[7:].strip()
    found = None
    for token, name in capture_tokens(env).items():
        if hmac.compare_digest(token.encode("utf-8"), given.encode("utf-8")):
            found = name
    return found


def device_names(env=os.environ) -> List[str]:
    return sorted(set(capture_tokens(env).values()))


# ------------------------------------------------------------------- parsing
def parse_data_id(data_id: str) -> Optional[Dict[str, Any]]:
    match = _DATA_ID.match((data_id or "").strip())
    if not match:
        return None
    from_me, chat, msg_id, participant = match.groups()
    return {"from_me": from_me == "true", "chat_jid": chat, "msg_id": msg_id, "participant": participant}


def customer_from_title(title: Optional[str]) -> str:
    """Chat key when WhatsApp Web no longer shows the chat's number: the phone if the title is
    one, else the contact name as saved on the phone (``name:<title>``)."""
    title = (title or "").strip()
    if not title:
        return "unknown"
    if _PHONE.match(title):
        return re.sub(r"\D", "", title)
    return "name:" + title[:120]


def jid_user(jid: Optional[str]) -> str:
    """``6591234567:12@c.us`` → ``6591234567``; other jids (groups, @lid) stay whole."""
    jid = (jid or "").strip().strip('"')
    if not jid:
        return ""
    user, _, domain = jid.partition("@")
    user = user.split(":", 1)[0]
    return user if domain in ("c.us", "s.whatsapp.net", "") else f"{user}@{domain}"


def parse_pre(pre: str, seen_at: datetime, tz_offset_min: int) -> Tuple[Optional[datetime], Optional[str]]:
    """``[10:21 pm, 11/12/2026] Alice: `` → (UTC time, author).

    WhatsApp writes the date in the computer's locale (d/m/y or m/d/y, sometimes y-m-d),
    so every reading is tried and the one closest to when it was seen wins.
    """
    match = _PRE.match(pre or "")
    if not match:
        return None, None
    hour, minute, ampm, a, b, c, author = match.groups()
    hour, minute = int(hour), int(minute)
    if ampm:
        pm = ampm.lower().startswith("p")
        hour = hour % 12 + (12 if pm else 0)
    a, b, c = int(a), int(b), int(c)
    candidates = []
    if a > 31:                       # y-m-d
        candidates.append((a, b, c))
    else:
        year = c if c > 99 else 2000 + c
        candidates += [(year, b, a), (year, a, b)]   # d/m/y, m/d/y
    best = None
    for year, month, day in candidates:
        try:
            local = datetime(year, month, day, hour, minute)
        except ValueError:
            continue
        utc = local + timedelta(minutes=int(tz_offset_min or 0))
        if utc > seen_at + timedelta(days=1):      # phone and computer clocks can disagree a little
            continue
        if best is None or abs((seen_at - utc).total_seconds()) < abs((seen_at - best).total_seconds()):
            best = utc
    return best, (author or None)


def parse_time_label(label: str, seen_at: datetime, tz_offset_min: int) -> Optional[datetime]:
    """The bubble's clock (``10:21 pm``) on the day it was seen; a time later than that means yesterday."""
    match = _LABEL.match(label or "")
    if not match:
        return None
    hour, minute, ampm = int(match.group(1)), int(match.group(2)), match.group(3)
    if ampm:
        hour = hour % 12 + (12 if ampm.lower().startswith("p") else 0)
    if hour > 23 or minute > 59:
        return None
    offset = timedelta(minutes=int(tz_offset_min or 0))
    local_seen = seen_at - offset
    guess = local_seen.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if guess > local_seen + timedelta(minutes=5):
        guess -= timedelta(days=1)
    return guess + offset


def _clean_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:MAX_TEXT] or None


def own_account(body: Dict[str, Any], device: str) -> str:
    account = jid_user(((body or {}).get("account") or {}).get("wid"))
    return account or f"web:{device or 'device'}"


def process_capture(colls: "inbox.Collections", event: Dict[str, Any], result: Dict[str, list],
                    now: datetime) -> None:
    body = event.get("body") or {}
    device = event.get("device") or body.get("device") or "device"
    account_id = own_account(body, device)
    tz_offset = body.get("tz_offset_min") or 0
    for item in (body.get("items") or [])[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        if item.get("kind") != "message":
            result["unhandled"].append(str(item.get("kind") or "unknown"))
            continue
        data_id = str(item.get("data_id") or "").strip()
        ids = parse_data_id(data_id)
        title = _clean_text(item.get("chat_title"))
        if not ids and _BARE_ID.match(data_id):
            ids = {"from_me": None, "chat_jid": None, "msg_id": data_id, "participant": None}
        if not ids:
            result["unhandled"].append("message_without_id")
            continue
        seen_at = inbox._from_iso(item.get("seen_at")) or event.get("received_at") or now
        sent_at, author = parse_pre(item.get("pre") or "", seen_at, tz_offset)
        exact = sent_at is not None
        from_me = ids["from_me"]
        if from_me is None:
            from_me = item.get("from_me") if isinstance(item.get("from_me"), bool) else None
        if from_me is None and author and title:
            from_me = author.strip() != title.strip()    # in a 1:1 chat the customer's lines carry the chat's name
        if from_me is None:
            from_me = False
            result["unhandled"].append("direction_guessed")
        if sent_at is None:
            # Photos without a caption carry no date: keep the time from the first sighting
            # (a page reload must not move an old photo to "now").
            known = colls.messages.find_one(
                {"_id": inbox.message_key(inbox.CHANNEL_WHATSAPP, account_id, data_id)},
                {"sent_at": 1})
            sent_at = (known or {}).get("sent_at") or parse_time_label(item.get("time_label") or "", seen_at,
                                                                       tz_offset) or seen_at
        customer_id = jid_user(ids["chat_jid"]) if ids["chat_jid"] else customer_from_title(title)
        direction = inbox.DIRECTION_OUT if from_me else inbox.DIRECTION_IN
        msg_type = item.get("type") if item.get("type") in _TYPES else "other"
        text = _clean_text(item.get("text"))
        fields: Dict[str, Any] = {"type": msg_type, "wa_web": {
            "chat_jid": ids["chat_jid"], "participant": ids["participant"], "author": author,
            "date_from_text": exact, "device": device}}
        if text is not None:
            fields["text"] = text
        if msg_type not in ("text", "system", "other", "deleted"):
            fields["attachments"] = [{"type": msg_type}]
        if msg_type == "deleted":
            fields["deleted"] = True
        sender, recipient = (account_id, customer_id) if from_me else (
            jid_user(ids["participant"]) or customer_id, account_id)
        key, _ = inbox.upsert_message(
            colls, channel=inbox.CHANNEL_WHATSAPP, account_id=account_id, customer_id=customer_id,
            external_id=data_id, direction=direction,
            origin=inbox.ORIGIN_BUSINESS_APP if from_me else inbox.ORIGIN_CUSTOMER,
            source=SOURCE_WEB_CAPTURE, sender_id=sender, recipient_id=recipient,
            sent_at=sent_at, fields=fields, raw=item, event_id=event["_id"], now=now,
            result=result, replace_content=True)
        conv = inbox.conversation_key(inbox.CHANNEL_WHATSAPP, account_id, customer_id)
        update: Dict[str, Any] = {}
        if ids["chat_jid"]:
            update["customer.wa_jid"] = ids["chat_jid"]
            update["customer.is_group"] = ids["chat_jid"].endswith("@g.us")
        if title:
            update["customer.name"] = title[:200]
        if customer_id.isdigit():
            update["customer.phone"] = "+" + customer_id
        if update:
            colls.conversations.update_one({"_id": conv}, {"$set": update})


def devices_status(colls: "inbox.Collections", env=os.environ) -> List[Dict[str, Any]]:
    """Last batch / heartbeat seen from each configured computer (for the setup page)."""
    out = []
    for name in device_names(env):
        last_beat = colls.events.find_one({"provider": PROVIDER, "device": name}, sort=[("received_at", -1)])
        last_msg = colls.events.find_one({"provider": PROVIDER, "device": name, "kind": KIND_CAPTURE},
                                         sort=[("received_at", -1)])
        state = ((last_beat or {}).get("body") or {}).get("state") or {}
        out.append({"name": name, "last_seen_at": (last_beat or {}).get("received_at"),
                    "last_capture_at": (last_msg or {}).get("received_at"),
                    "logged_in": state.get("logged_in"),
                    "ext_version": ((last_beat or {}).get("body") or {}).get("ext_version")})
    return out
