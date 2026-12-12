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
KIND_RESET = "wa_web_reset"         # marker: everything recorded before this was wiped
KIND_HEARTBEAT = "wa_web_heartbeat"
SOURCE_WEB_CAPTURE = "web_capture"
MAX_ITEMS = 500
MAX_TEXT = 20000

_DATA_ID = re.compile(r"^(true|false)_([^_]+@[a-z.]+)_([A-Za-z0-9]+)(?:_(.+))?$")
_BARE_ID = re.compile(r"^[A-Za-z0-9]{8,64}$")          # WhatsApp Web since Dec 2026: message id only
_PHONE = re.compile(r"^\+?[\d\s\-()]{7,}$")
# Lines WhatsApp Web shows UNDER a chat's name (extension 0.2–0.5 sometimes took them for the name).
_NOT_A_NAME = re.compile(
    r"^(click here for (contact|group) info|tap here for (contact|group) info|business account|message yourself|"
    r"online|typing…?|typing\.\.\.|recording audio…?|last seen.*|"
    r"点击.*(联系人|群组|群組).*信息|商业账号|商家帐号|商业帐户|给自己发消息|在线|正在输入.*|正在录音.*|最后上线.*)$|.*,\s*(you|你)$",
    re.IGNORECASE)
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


_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6,
    "星期一": 0, "星期二": 1, "星期三": 2, "星期四": 3, "星期五": 4, "星期六": 5, "星期日": 6, "星期天": 6,
    "周一": 0, "周二": 1, "周三": 2, "周四": 3, "周五": 4, "周六": 5, "周日": 6, "周天": 6,
}
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"])}
_MONTHS.update({m[:3]: i for m, i in list(_MONTHS.items())})


def parse_day_label(label: str, seen_at: datetime, tz_offset_min: int):
    """The chat's date divider ("TODAY", "Yesterday", "Monday", "10/12/2026", "12 December 2026",
    "2026年12月10日") → a local calendar date, or None."""
    from datetime import date

    text = re.sub(r"[\u200e\u200f\u202a-\u202e]", "", label or "").strip().lower()
    if not text or len(text) > 40:
        return None
    local_today = (seen_at - timedelta(minutes=int(tz_offset_min or 0))).date()
    if text in ("today", "今天"):
        return local_today
    if text in ("yesterday", "昨天"):
        return local_today - timedelta(days=1)
    if text in _WEEKDAYS:
        back = (local_today.weekday() - _WEEKDAYS[text]) % 7 or 7
        return local_today - timedelta(days=back)
    m = re.match(r"^(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.match(r"^(\d{1,4})[/.\-](\d{1,2})[/.\-](\d{1,4})$", text)
    if m:
        a, b, c = (int(x) for x in m.groups())
        candidates = [(a, b, c)] if a > 31 else [(c if c > 99 else 2000 + c, b, a), (c if c > 99 else 2000 + c, a, b)]
        best = None
        for y, mo, d in candidates:
            try:
                day = date(y, mo, d)
            except ValueError:
                continue
            if day > local_today + timedelta(days=1):
                continue
            if best is None or abs((local_today - day).days) < abs((local_today - best).days):
                best = day
        return best
    words = re.findall(r"[a-z]+|\d+", text)
    month = next((_MONTHS[w] for w in words if w in _MONTHS), None)
    numbers = [int(w) for w in words if w.isdigit()]
    if month and numbers:
        day_num = next((n for n in numbers if n <= 31), None)
        year = next((n for n in numbers if n > 31), local_today.year)
        try:
            day = date(year, month, day_num) if day_num else None
        except ValueError:
            return None
        if day and day > local_today + timedelta(days=1) and year == local_today.year and not any(n > 31 for n in numbers):
            day = date(year - 1, month, day_num)
        return day
    return None


def parse_clock(label: str):
    match = _LABEL.match(re.sub(r"[\u200e\u200f\u202a-\u202e]", "", label or ""))
    if not match:
        return None
    hour, minute, ampm = int(match.group(1)), int(match.group(2)), match.group(3)
    if ampm:
        hour = hour % 12 + (12 if ampm.lower().startswith("p") else 0)
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def dated_clock(day_label: str, time_label: str, seen_at: datetime, tz_offset_min: int) -> Optional[datetime]:
    """Date divider + bubble clock → UTC time (for photos / voice notes without the dated header)."""
    day = parse_day_label(day_label, seen_at, tz_offset_min)
    clock = parse_clock(time_label)
    if not day or not clock:
        return None
    local = datetime(day.year, day.month, day.day, clock[0], clock[1])
    return local + timedelta(minutes=int(tz_offset_min or 0))


# How sure we are of a message's time, worst to best (a better one replaces a worse one).
TIME_QUALITY = {"seen": 0, "clock_guess": 1, "day_label": 2, "neighbor": 3, "text": 4}


def _squash(text: Optional[str]) -> str:
    return re.sub(r"[\u200e\u200f\u202a-\u202e\s]", "", text or "").lower()


def neighbour_time(clock, before: Optional[datetime], after: Optional[datetime],
                   tz_offset_min: int) -> Optional[datetime]:
    """A bubble with only a clock (file, photo, voice note), dated from the messages drawn just
    above / below it in the same look at the chat (times are UTC; the clock is local)."""
    if not clock:
        return None
    offset = timedelta(minutes=int(tz_offset_min or 0))

    def on_day_of(anchor: datetime) -> datetime:
        local = anchor - offset
        return local.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0) + offset

    if before is not None:
        guess = on_day_of(before)
        if guess < before - timedelta(minutes=1):
            guess += timedelta(days=1)            # past midnight since the message above
        if after is None or guess <= after + timedelta(minutes=1):
            return guess
    if after is not None:
        guess = on_day_of(after)
        if guess > after + timedelta(minutes=1):
            guess -= timedelta(days=1)            # the day before the message below
        return guess
    return None


def _scan_notes(items: List[Any], received: datetime, tz_offset: int) -> Tuple[set, Dict[int, datetime]]:
    """Per look at a chat (same chat name + same seen_at): is it a half-drawn chat switch (the
    header already names the new chat, the bubbles are still the old chat's), and the dates of
    clock-only bubbles taken from their dated neighbours."""
    scans: Dict[Tuple[str, str], List[int]] = {}
    for pos, item in enumerate(items):
        if isinstance(item, dict) and item.get("kind") == "message":
            scans.setdefault((_clean_text(item.get("chat_title")) or "", str(item.get("seen_at") or "")), []).append(pos)
    stale: set = set()
    dated: Dict[int, datetime] = {}
    for (title, _), positions in scans.items():
        group = any(items[p].get("is_group") is True for p in positions)
        parsed = {}
        for p in positions:
            seen_at = inbox._from_iso(items[p].get("seen_at")) or received
            parsed[p] = parse_pre(items[p].get("pre") or "", seen_at, tz_offset)
        if title and not group and any(
                items[p].get("from_me") is False and parsed[p][1] and _squash(parsed[p][1]) != _squash(title)
                for p in positions):
            stale.update(positions)
            continue
        for i, p in enumerate(positions):
            if parsed[p][0] is not None:
                continue
            before = next((parsed[q][0] for q in reversed(positions[:i]) if parsed[q][0] is not None), None)
            after = next((parsed[q][0] for q in positions[i + 1:] if parsed[q][0] is not None), None)
            guess = neighbour_time(parse_clock(items[p].get("time_label") or ""), before, after, tz_offset)
            if guess is not None:
                dated[p] = guess
    return stale, dated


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
    touched = set()
    received = event.get("received_at") or now
    base_seq = int((received - datetime(1970, 1, 1)).total_seconds() * 1000) * 1000
    items = list((body.get("items") or [])[:MAX_ITEMS])
    stale, dated = _scan_notes(items, received, tz_offset)
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        if item.get("kind") != "message":
            result["unhandled"].append(str(item.get("kind") or "unknown"))
            continue
        data_id = str(item.get("data_id") or "").strip()
        ids = parse_data_id(data_id)
        title = _clean_text(item.get("chat_title"))
        group = item.get("is_group") is True
        if position in stale:
            result["unhandled"].append("stale_chat")     # caught mid chat-switch: the next look records it
            continue
        if (item.get("type") in (None, "other") and not _clean_text(item.get("text")) and not item.get("pre")
                and not item.get("time_label")):
            result["unhandled"].append("no_content")     # WhatsApp's own cards ("Not a contact"…), no clock
            continue
        if not title or _NOT_A_NAME.match(title):
            result["unhandled"].append("bad_title")      # can't tell whose chat this was: keep it raw only
            continue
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
        if from_me is None and author and title and not group:
            from_me = author.strip() != title.strip()    # in a 1:1 chat the customer's lines carry the chat's name
        if from_me is None:
            from_me = False
            result["unhandled"].append("direction_guessed")
        time_source = "text" if exact else None
        if sent_at is None:
            # Photos / voice notes without a caption: the chat's date divider + the bubble's clock;
            # otherwise keep what an earlier sighting knew (a reload must not move an old photo to "now").
            sent_at, time_source = dated.get(position), "neighbor"
            if sent_at is None:
                sent_at = dated_clock(item.get("day_label") or "", item.get("time_label") or "", seen_at, tz_offset)
                time_source = "day_label" if sent_at else None
            known = colls.messages.find_one(
                {"_id": inbox.message_key(inbox.CHANNEL_WHATSAPP, account_id, data_id)},
                {"sent_at": 1, "wa_web": 1})
            if known and known.get("sent_at"):
                known_web = known.get("wa_web") or {}
                known_source = known_web.get("time_source") or ("text" if known_web.get("date_from_text") else "seen")
                if TIME_QUALITY.get(known_source, 0) >= TIME_QUALITY.get(time_source or "seen", 0):
                    sent_at, time_source = known["sent_at"], known_source
            if sent_at is None:
                sent_at = parse_time_label(item.get("time_label") or "", seen_at, tz_offset)
                time_source = "clock_guess" if sent_at else "seen"
            if sent_at is None:
                sent_at = seen_at
        customer_id = jid_user(ids["chat_jid"]) if ids["chat_jid"] else customer_from_title(title)
        direction = inbox.DIRECTION_OUT if from_me else inbox.DIRECTION_IN
        msg_type = item.get("type") if item.get("type") in _TYPES else "other"
        text = _clean_text(item.get("text"))
        fields: Dict[str, Any] = {"type": msg_type, "wa_web": {
            "chat_jid": ids["chat_jid"], "participant": ids["participant"], "author": author,
            "date_from_text": exact, "time_source": time_source, "device": device, "is_group": group}}
        if text is not None:
            fields["text"] = text
        if msg_type not in ("text", "system", "other", "deleted"):
            attachment = {"type": msg_type}
            if _clean_text(item.get("file_name")):
                attachment["title"] = _clean_text(item.get("file_name"))[:300]
            fields["attachments"] = [attachment]
        quote = item.get("quote") if isinstance(item.get("quote"), dict) else None
        if quote and _clean_text(quote.get("text")):
            fields["reply_to"] = {"message_id": None, "story": None,
                                  "author": (_clean_text(quote.get("author")) or "")[:120] or None,
                                  "text": _clean_text(quote.get("text"))[:500]}
        if msg_type == "deleted":
            fields["deleted"] = True
        sender, recipient = (account_id, customer_id) if from_me else (
            jid_user(ids["participant"]) or customer_id, account_id)
        key, is_new = inbox.upsert_message(
            colls, channel=inbox.CHANNEL_WHATSAPP, account_id=account_id, customer_id=customer_id,
            external_id=data_id, direction=direction,
            origin=inbox.ORIGIN_BUSINESS_APP if from_me else inbox.ORIGIN_CUSTOMER,
            source=SOURCE_WEB_CAPTURE, sender_id=sender, recipient_id=recipient,
            sent_at=sent_at, fields=fields, raw=item, event_id=event["_id"], now=now,
            result=result, replace_content=True)
        # WhatsApp only gives minutes: the order on the page (latest look) breaks ties within a minute.
        colls.messages.update_one({"_id": key}, {"$set": {"capture_seq": base_seq + position}})
        conv = inbox.conversation_key(inbox.CHANNEL_WHATSAPP, account_id, customer_id)
        update: Dict[str, Any] = {}
        if ids["chat_jid"]:
            update["customer.wa_jid"] = ids["chat_jid"]
            update["customer.is_group"] = ids["chat_jid"].endswith("@g.us")
        if title:
            update["customer.name"] = title[:200]
        if not ids["chat_jid"]:
            update["customer.is_group"] = group
        if customer_id.isdigit():
            update["customer.phone"] = "+" + customer_id
        if update:
            colls.conversations.update_one({"_id": conv}, {"$set": update})
        touched.add(conv)
    for conv in touched:
        recompute_conversation(colls, conv)


def last_reset(colls: "inbox.Collections") -> Optional[datetime]:
    """When WhatsApp Web records were last wiped (None = never)."""
    doc = colls.events.find_one({"provider": PROVIDER, "kind": KIND_RESET}, {"received_at": 1},
                                sort=[("received_at", -1)])
    return doc.get("received_at") if doc else None


def drop_before_reset(items: List[Any], reset_at: Optional[datetime]) -> Tuple[List[Any], int]:
    """Items the computer looked at before the last wipe (still waiting in its upload queue) are
    not wanted any more."""
    if not reset_at:
        return list(items), 0
    kept = [i for i in items if not (isinstance(i, dict) and (inbox._from_iso(i.get("seen_at")) or reset_at) < reset_at)]
    return kept, len(items) - len(kept)


def wipe(colls: "inbox.Collections", by: str = "", now: Optional[datetime] = None) -> Dict[str, Any]:
    """Start WhatsApp Web recording from scratch: delete every message, conversation and raw upload
    that came from the browser extension, and note the time, so older uploads still queued on a
    computer are refused and the extension knows to record everything again. Heartbeats, device
    state, Instagram and official-API data are not touched."""
    now = now or inbox.utc_now()
    counts: Dict[str, Any] = {"messages_removed": colls.messages.delete_many({"source": SOURCE_WEB_CAPTURE}).deleted_count}
    convs = 0
    for conv in colls.conversations.find({"channel": inbox.CHANNEL_WHATSAPP}, {"_id": 1}):
        if not colls.messages.count_documents({"conversation_id": conv["_id"]}, limit=1):
            colls.conversations.delete_one({"_id": conv["_id"]})
            convs += 1
    counts["conversations_removed"] = convs
    counts["uploads_removed"] = colls.events.delete_many({"provider": PROVIDER, "kind": KIND_CAPTURE}).deleted_count
    event_id = inbox.record_event(colls, provider=PROVIDER, channel=inbox.CHANNEL_WHATSAPP, kind=KIND_RESET,
                                  body={"by": by, **counts}, now=now)
    colls.events.update_one({"_id": event_id}, {"$set": {"parse": {
        "status": "ignored", "parser_version": inbox.PARSER_VERSION, "at": now}}})
    counts["reset_at"] = now.isoformat() + "Z"
    return counts


def rebuild(colls: "inbox.Collections") -> Dict[str, int]:
    """Throw away everything parsed from WhatsApp Web captures and parse the raw batches again
    with the current parser. Raw batches (inbox_events) are never touched."""
    removed = colls.messages.delete_many({"source": SOURCE_WEB_CAPTURE}).deleted_count
    convs = 0
    for conv in colls.conversations.find({"channel": inbox.CHANNEL_WHATSAPP}, {"_id": 1}):
        if not colls.messages.count_documents({"conversation_id": conv["_id"]}, limit=1):
            colls.conversations.delete_one({"_id": conv["_id"]})
            convs += 1
    counts = {"messages_removed": removed, "conversations_removed": convs, "batches": 0, "messages": 0}
    for event in colls.events.find({"provider": PROVIDER, "kind": KIND_CAPTURE}).sort("received_at", 1):
        outcome = inbox.process_event(colls, event)
        counts["batches"] += 1
        counts["messages"] += len(set(outcome.get("messages") or []))
    counts["messages_now"] = colls.messages.count_documents({"source": SOURCE_WEB_CAPTURE})
    counts["conversations_now"] = colls.conversations.count_documents({"channel": inbox.CHANNEL_WHATSAPP})
    return counts


def recompute_conversation(colls: "inbox.Collections", conv: str) -> None:
    """Rebuild a conversation's times, counts and last-message preview from its messages, so a
    message whose time was first estimated and later read from the page moves to its real place."""
    docs = list(colls.messages.find({"conversation_id": conv},
                                    {"sent_at": 1, "direction": 1, "type": 1, "text": 1})
                .sort([("sent_at", 1), ("capture_seq", 1)]))
    if not docs:
        return
    inbound = [d["sent_at"] for d in docs if d.get("direction") == inbox.DIRECTION_IN and d.get("sent_at")]
    outbound = [d["sent_at"] for d in docs if d.get("direction") == inbox.DIRECTION_OUT and d.get("sent_at")]
    last = docs[-1]
    fields: Dict[str, Any] = {
        "first_message_at": docs[0].get("sent_at"), "last_message_at": last.get("sent_at"),
        "counts.in": len(inbound), "counts.out": len(outbound),
        "last_message": {"id": last["_id"], "direction": last.get("direction"), "type": last.get("type"),
                         "text": (last.get("text") or "")[:inbox.PREVIEW_CHARS] or None, "at": last.get("sent_at")},
    }
    if inbound:
        fields["last_inbound_at"] = max(inbound)
    if outbound:
        fields["last_outbound_at"] = max(outbound)
    colls.conversations.update_one({"_id": conv}, {"$set": fields})


# ------------------------------------------------------------ device health
# ``inbox_devices``: one small document per capture computer, the *current* picture
# (the raw heartbeats stay in ``inbox_events``)::
#
#   {_id: "shop-pc", v: 1, last_seen_at, last_capture_at, ext_version, account,
#    state: "ok" | "qr" | "other_window" | "phone_offline" | "loading" | "no_tab" | "unknown",
#    state_since, info: {...latest heartbeat details...},
#    alert: {key, since, sent_at} | null, updated_at,
#    alerts_off: true | absent, alerts_changed_at, alerts_changed_by}   (ntfy switch; absent = on)

STATE_LABELS = {
    "ok": "正常", "layout": "WhatsApp 网页改版了，插件读不懂", "qr": "需要扫码登录", "other_window": "WhatsApp 在其他窗口打开了", "phone_offline": "手机没联网",
    "loading": "一直在加载", "no_tab": "WhatsApp 网页没开", "unknown": "状态不明", "offline": "电脑没有联络",
}
BAD_STATES = {"qr", "other_window", "phone_offline", "loading", "no_tab", "layout"}
OFFLINE_AFTER = timedelta(minutes=15)
BAD_STATE_GRACE = timedelta(minutes=3)       # short blips (a reload, a phone reconnecting) are not alarms
REMIND_EVERY = timedelta(hours=2)
WATCH_EVERY_SECONDS = 120


def devices_collection(colls: "inbox.Collections"):
    return colls.events.database["inbox_devices"]


def page_state(body: Dict[str, Any]) -> Optional[str]:
    state = (body or {}).get("state")
    if not isinstance(state, dict):
        return None
    page = state.get("page")
    if page in STATE_LABELS:
        return page
    if state.get("logged_in") is True:
        return "ok"
    if state.get("logged_in") is False:
        return "unknown"
    return None


def record_device(colls: "inbox.Collections", device: str, body: Dict[str, Any], has_items: bool,
                  now: Optional[datetime] = None) -> None:
    """Keep the device's current picture up to date (called on every batch and heartbeat)."""
    now = now or inbox.utc_now()
    devices = devices_collection(colls)
    fields: Dict[str, Any] = {"last_seen_at": now, "updated_at": now,
                              "ext_version": str(body.get("ext_version") or "")[:20] or None}
    account = jid_user(((body.get("account") or {}).get("wid")))
    if account:
        fields["account"] = account
    if has_items:
        fields["last_capture_at"] = now
    if isinstance(body.get("state"), dict):
        fields["info"] = {k: v for k, v in body["state"].items() if isinstance(k, str)}
    devices.update_one({"_id": device}, {"$set": fields, "$setOnInsert": {"v": 1, "alert": None}}, upsert=True)
    state = page_state(body)
    if state:
        devices.update_one({"_id": device, "state": {"$ne": state}}, {"$set": {"state": state, "state_since": now}})


def problem_of(doc: Dict[str, Any], now: datetime) -> Optional[str]:
    last = doc.get("last_seen_at")
    if not last or now - last > OFFLINE_AFTER:
        return "offline"
    state = doc.get("state")
    since = doc.get("state_since") or last
    if state in BAD_STATES and now - since >= BAD_STATE_GRACE:
        return state
    return None


def ntfy_url(env=os.environ) -> str:
    return ((env.get("INBOX_NTFY_URL") or env.get("APPOINTMENT_NTFY_URL") or "").strip())


def watch_devices(colls: "inbox.Collections", notify, env=os.environ, now: Optional[datetime] = None) -> List[str]:
    """Alert once when a computer goes quiet or WhatsApp Web needs a person; again every 2 hours
    while it lasts; once more when it recovers. Safe with several workers (atomic claims)."""
    now = now or inbox.utc_now()
    devices = devices_collection(colls)
    sent = []
    for name in device_names(env):
        doc = devices.find_one({"_id": name})
        if not doc:
            continue
        if doc.get("alerts_off"):                     # switched off on the setup page: stay quiet
            if doc.get("alert"):
                devices.update_one({"_id": name}, {"$set": {"alert": None}})
            continue
        problem = problem_of(doc, now)
        alert = doc.get("alert") or None
        current = (alert or {}).get("key")
        label = STATE_LABELS.get(problem or "", problem or "")
        if problem and problem != current:
            claimed = devices.update_one({"_id": name, "alert": alert},
                                         {"$set": {"alert": {"key": problem, "since": now, "sent_at": now}}})
            if claimed.modified_count:
                notify(f"WhatsApp 记录：{name} {label}",
                       f"{name} 的 WhatsApp 网页需要处理：{label}。消息暂时没有记录进系统。", "warning", "high")
                sent.append(f"{name}:{problem}")
        elif problem and now - (alert.get("sent_at") or now) >= REMIND_EVERY:
            claimed = devices.update_one({"_id": name, "alert.sent_at": alert.get("sent_at")},
                                         {"$set": {"alert.sent_at": now}})
            if claimed.modified_count:
                notify(f"WhatsApp 记录：{name} 仍然{label}",
                       f"从 {inbox_local(alert.get('since'))} 开始：{label}。", "warning", "high")
                sent.append(f"{name}:{problem}:again")
        elif not problem and current:
            claimed = devices.update_one({"_id": name, "alert": alert}, {"$set": {"alert": None}})
            if claimed.modified_count:
                notify(f"WhatsApp 记录：{name} 已恢复", f"{name} 恢复正常，继续记录消息。", "white_check_mark", "default")
                sent.append(f"{name}:recovered")
    return sent


def set_alerts(colls: "inbox.Collections", device: str, on: bool, by: str = "", env=os.environ,
               now: Optional[datetime] = None) -> bool:
    """Switch the ntfy alerts for one capture computer on or off. Returns the new setting.
    Switching back on starts fresh: a problem that is still there is reported once, as new."""
    if device not in device_names(env):
        raise ValueError("unknown computer")
    now = now or inbox.utc_now()
    devices_collection(colls).update_one(
        {"_id": device},
        {"$set": {"alerts_off": not on, "alerts_changed_at": now, "alerts_changed_by": by, "alert": None},
         "$setOnInsert": {"v": 1}},
        upsert=True)
    return bool(on)


def inbox_local(dt: Optional[datetime]) -> str:
    if not dt:
        return "?"
    return (dt + timedelta(hours=8)).strftime("%m-%d %H:%M")


def make_notifier(env=os.environ):
    from . import appointments

    def send(title, message, tags="", priority="default"):
        url = ntfy_url(env)
        if url:
            appointments.notify(title, message, tags=tags, priority=priority, url=url)
    return send


_watch_thread = None


def start_watchdog(colls: "inbox.Collections") -> None:
    import logging
    import threading
    import time

    global _watch_thread
    if _watch_thread and _watch_thread.is_alive():
        return
    log = logging.getLogger(__name__)
    notifier = make_notifier()

    def loop():
        while True:
            try:
                if device_names():
                    watch_devices(colls, notifier)
            except Exception:  # noqa: BLE001 – the watchdog must never stop
                log.exception("WhatsApp capture watchdog tick failed")
            time.sleep(WATCH_EVERY_SECONDS)

    _watch_thread = threading.Thread(target=loop, name="wa-capture-watchdog", daemon=True)
    _watch_thread.start()


def devices_status(colls: "inbox.Collections", env=os.environ, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Each configured computer's current picture (for the setup page)."""
    now = now or inbox.utc_now()
    devices = devices_collection(colls)
    out = []
    for name in device_names(env):
        doc = devices.find_one({"_id": name}) or {}
        info = doc.get("info") or {}
        problem = problem_of(doc, now) if doc else None
        state = "offline" if problem == "offline" else doc.get("state")
        out.append({"name": name, "last_seen_at": doc.get("last_seen_at"),
                    "last_capture_at": doc.get("last_capture_at"), "ext_version": doc.get("ext_version"),
                    "state": state, "state_label": STATE_LABELS.get(state or "", "还没联络过" if not doc else "—"),
                    "state_ok": state == "ok", "state_since": doc.get("state_since"),
                    "alert": (doc.get("alert") or {}).get("key"),
                    "alerts_on": not doc.get("alerts_off"), "alerts_changed_at": doc.get("alerts_changed_at"),
                    "alerts_changed_by": doc.get("alerts_changed_by"),
                    "auto_open": info.get("auto_open"), "reloads_24h": info.get("reloads_24h"),
                    "last_reload_at": inbox._from_iso(info.get("last_reload_at")) if info.get("last_reload_at") else None,
                    "opened_24h": info.get("opened_24h")})
    return out
