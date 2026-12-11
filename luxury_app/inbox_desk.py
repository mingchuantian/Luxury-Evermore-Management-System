"""Customer-message desk (客服工作台): long-lived device logins and read models.

Logins
------
The desk (``/inbox``) has its own "remember this device for 30 days" login, separate from the
main system's 20-minute session: a stolen phone that is still signed in to the desk cannot open
inventory, sales or settings.

``inbox_sessions`` — one document per remembered device::

    {_id: sha256(token), v: 1, user_id, username, created_at, last_used_at, expires_at,
     user_agent, ip, revoked_at: null | datetime}

The browser keeps the random token in an HttpOnly cookie (path ``/inbox``); only its hash is
stored, so a database copy cannot be used to sign in. ``expires_at`` slides: every use pushes it
to 30 days later. Access is re-checked against ``users`` on every request (still exists, still
Admin), so demoting or deleting a user ends their desk access at once.
"""

import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from bson import ObjectId
from pymongo import DESCENDING

from . import inbox

COOKIE_NAME = "le_inbox"
COOKIE_PATH = "/inbox"
LIFETIME = timedelta(days=30)
TOUCH_EVERY = timedelta(hours=1)          # how often last_used_at / expires_at are refreshed
DESK_ROLES = ("Admin",)
CONVERSATIONS_PAGE = 60
MESSAGES_PAGE = 120


def sessions_collection(colls: "inbox.Collections"):
    return colls.events.database["inbox_sessions"]


def ensure_indexes(colls: "inbox.Collections") -> None:
    from .indexes import _safe_create_index

    try:
        _safe_create_index(sessions_collection(colls), [("user_id", 1), ("expires_at", -1)])
    except Exception:  # noqa: BLE001
        pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def start_session(colls, user: Dict[str, Any], user_agent: str = "", ip: str = "",
                  now: Optional[datetime] = None) -> str:
    """Create a remembered-device login; returns the raw token for the cookie."""
    now = now or inbox.utc_now()
    token = secrets.token_urlsafe(32)
    sessions_collection(colls).insert_one({
        "_id": _hash(token), "v": 1, "user_id": str(user["_id"]), "username": user.get("username", ""),
        "created_at": now, "last_used_at": now, "expires_at": now + LIFETIME,
        "user_agent": (user_agent or "")[:300], "ip": (ip or "")[:64], "revoked_at": None,
    })
    return token


def resolve(colls, users, token: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """The desk user for a cookie token, or None. Slides the expiry forward on use."""
    if not token:
        return None
    now = now or inbox.utc_now()
    sessions = sessions_collection(colls)
    doc = sessions.find_one({"_id": _hash(token)})
    if not doc or doc.get("revoked_at") or not doc.get("expires_at") or doc["expires_at"] <= now:
        return None
    try:
        user = users.find_one({"_id": ObjectId(doc["user_id"])})
    except Exception:  # noqa: BLE001
        user = None
    if not user or user.get("role") not in DESK_ROLES:
        return None
    if now - (doc.get("last_used_at") or now) >= TOUCH_EVERY:
        sessions.update_one({"_id": doc["_id"]}, {"$set": {"last_used_at": now, "expires_at": now + LIFETIME}})
    return {"user": user, "session_id": doc["_id"]}


def revoke(colls, session_id: str, now: Optional[datetime] = None) -> None:
    sessions_collection(colls).update_one({"_id": session_id, "revoked_at": None},
                                          {"$set": {"revoked_at": now or inbox.utc_now()}})


def revoke_others(colls, user_id: str, keep_session_id: str, now: Optional[datetime] = None) -> int:
    result = sessions_collection(colls).update_many(
        {"user_id": user_id, "_id": {"$ne": keep_session_id}, "revoked_at": None},
        {"$set": {"revoked_at": now or inbox.utc_now()}})
    return result.modified_count


def active_sessions(colls, user_id: str, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or inbox.utc_now()
    cursor = sessions_collection(colls).find(
        {"user_id": user_id, "revoked_at": None, "expires_at": {"$gt": now}}).sort("last_used_at", DESCENDING)
    return [{"id": d["_id"][:12], "full_id": d["_id"], "created_at": d.get("created_at"),
             "last_used_at": d.get("last_used_at"), "user_agent": d.get("user_agent") or ""} for d in cursor]


# ---------------------------------------------------------------- read models
def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if isinstance(dt, datetime) else None


def _from_iso(value: str) -> Optional[datetime]:
    return inbox._from_iso(value) if value else None


def conversation_view(doc: Dict[str, Any]) -> Dict[str, Any]:
    conv = inbox.normalize_conversation(doc)
    customer = conv["customer"]
    last = conv.get("last_message") or {}
    sub = None
    if conv.get("channel") == inbox.CHANNEL_INSTAGRAM and customer.get("username") and customer.get("name"):
        sub = customer["name"]
    elif customer.get("phone"):
        sub = customer["phone"]
    return {
        "id": conv["_id"], "channel": conv.get("channel"), "name": inbox.display_name(conv), "sub": sub,
        "picture": customer.get("profile_pic") if isinstance(customer.get("profile_pic"), str) else None,
        "last_message_at": _iso(conv.get("last_message_at")),
        "last_inbound_at": _iso(conv.get("last_inbound_at")),
        "last": {"direction": last.get("direction"), "type": last.get("type"), "text": last.get("text")},
        "counts": conv["counts"],
    }


def list_conversations(colls, q: str = "", channel: str = "", before: str = "",
                       limit: int = CONVERSATIONS_PAGE) -> Dict[str, Any]:
    import re

    query: Dict[str, Any] = {"last_message_at": {"$ne": None}}
    if channel in (inbox.CHANNEL_INSTAGRAM, inbox.CHANNEL_WHATSAPP, inbox.CHANNEL_MESSENGER):
        query["channel"] = channel
    q = (q or "").strip()[:80]
    if q:
        pattern = re.compile(re.escape(q), re.IGNORECASE)
        query["$or"] = [{"customer.name": pattern}, {"customer.username": pattern}, {"customer.phone": pattern},
                        {"last_message.text": pattern}]
    cutoff = _from_iso(before)
    if cutoff:
        query["last_message_at"] = {"$lt": cutoff}
    docs = list(colls.conversations.find(query).sort("last_message_at", DESCENDING).limit(int(limit) + 1))
    more = len(docs) > limit
    docs = docs[:limit]
    return {"conversations": [conversation_view(d) for d in docs], "more": more,
            "next_before": _iso(docs[-1].get("last_message_at")) if more and docs else None}


def message_view(doc: Dict[str, Any]) -> Dict[str, Any]:
    msg = inbox.normalize_message(doc)
    web = msg.get("wa_web") or {}
    source = web.get("time_source") or ("text" if web.get("date_from_text") else None)
    estimated = msg.get("channel") == inbox.CHANNEL_WHATSAPP and source not in ("text", "day_label", "neighbor")
    return {
        "id": msg["_id"], "direction": msg.get("direction"), "origin": msg.get("origin"), "type": msg.get("type"),
        "text": msg.get("text"), "sent_at": _iso(msg.get("sent_at")), "estimated": bool(estimated),
        "deleted": bool(msg.get("deleted")), "unsupported": bool(msg.get("unsupported")),
        "attachments": [{"type": a.get("type"), "title": a.get("title")} for a in msg.get("attachments") or []
                        if isinstance(a, dict)],
        "reply_to": ({"author": (msg.get("reply_to") or {}).get("author"), "text": (msg.get("reply_to") or {}).get("text")}
                     if (msg.get("reply_to") or {}).get("text") else None),
        "author": web.get("author") if web.get("is_group") else None,
        "reactions": len(msg.get("reactions") or []),
    }


def list_messages(colls, conversation_id: str, before: str = "", after: str = "",
                  limit: int = MESSAGES_PAGE) -> Dict[str, Any]:
    conv = colls.conversations.find_one({"_id": conversation_id})
    if not conv:
        return {"conversation": None, "messages": [], "more": False}
    query: Dict[str, Any] = {"conversation_id": conversation_id}
    cutoff, since = _from_iso(before), _from_iso(after)
    if since:
        query["sent_at"] = {"$gte": since}
        docs = list(colls.messages.find(query).sort([("sent_at", 1), ("capture_seq", 1)]).limit(int(limit)))
        more = False
    else:
        if cutoff:
            query["sent_at"] = {"$lt": cutoff}
        docs = list(colls.messages.find(query).sort([("sent_at", DESCENDING), ("capture_seq", DESCENDING)])
                    .limit(int(limit) + 1))
        more = len(docs) > limit
        docs = list(reversed(docs[:limit]))
    return {"conversation": conversation_view(conv), "messages": [message_view(d) for d in docs], "more": more}
