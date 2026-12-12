"""Remembered-device logins (used by the tools site).

A login on the tools site is tied to one browser on one device and lasts a fixed time
(TOOLS_LOGIN_DAYS, default 3 days) — it does not slide forward with use. Each login is a
document in `device_sessions`, so it can be listed and revoked ("log out that phone").

  _id           sha256 of the random token (the raw token only lives in the browser's cookie)
  site          "tools" (room for other sites later)
  user_id       str(users._id); username / role at login are kept for the device list
  created_at, last_used_at, expires_at, revoked_at, revoked_by
  user_agent, ip

The role is always re-read from `users` on every request, so changing or deleting an account
takes effect immediately.
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

from bson import ObjectId
from pymongo import DESCENDING

TOUCH_EVERY = timedelta(hours=1)      # last_used_at is refreshed at most this often


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class DeviceLogins:
    def __init__(self, collection, site: str, lifetime: timedelta, roles: Iterable[str]):
        self.collection = collection
        self.site = site
        self.lifetime = lifetime
        self.roles = tuple(roles)

    def start(self, user: Dict[str, Any], user_agent: str = "", ip: str = "",
              now: Optional[datetime] = None) -> str:
        """Create a login for this device; returns the raw token for the browser."""
        now = now or utc_now()
        token = secrets.token_urlsafe(32)
        self.collection.insert_one({
            "_id": _hash(token), "site": self.site, "user_id": str(user["_id"]),
            "username": user.get("username", ""), "role": user.get("role", ""),
            "created_at": now, "last_used_at": now, "expires_at": now + self.lifetime,
            "user_agent": (user_agent or "")[:300], "ip": (ip or "")[:64], "revoked_at": None,
        })
        return token

    def resolve(self, users, token: str, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
        """{"user": <users doc>, "session_id": <_id>} for a valid token, else None."""
        if not token:
            return None
        now = now or utc_now()
        doc = self.collection.find_one({"_id": _hash(token), "site": self.site})
        if not doc or doc.get("revoked_at") or (doc.get("expires_at") or now) <= now:
            return None
        try:
            user = users.find_one({"_id": ObjectId(doc["user_id"])})
        except Exception:  # noqa: BLE001
            user = None
        if not user or user.get("role") not in self.roles:
            return None
        if now - (doc.get("last_used_at") or now) >= TOUCH_EVERY:
            self.collection.update_one({"_id": doc["_id"]}, {"$set": {"last_used_at": now}})
        return {"user": user, "session_id": doc["_id"]}

    def revoke(self, session_id: str, by: str = "", now: Optional[datetime] = None) -> int:
        result = self.collection.update_one({"_id": session_id, "site": self.site, "revoked_at": None},
                                            {"$set": {"revoked_at": now or utc_now(), "revoked_by": by}})
        return result.modified_count

    def revoke_others(self, user_id: str, keep_session_id: str, by: str = "",
                      now: Optional[datetime] = None) -> int:
        result = self.collection.update_many(
            {"site": self.site, "user_id": user_id, "_id": {"$ne": keep_session_id}, "revoked_at": None},
            {"$set": {"revoked_at": now or utc_now(), "revoked_by": by}})
        return result.modified_count

    def active(self, user_id: Optional[str] = None, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Logins still valid, newest use first (all users when user_id is None)."""
        now = now or utc_now()
        query: Dict[str, Any] = {"site": self.site, "revoked_at": None, "expires_at": {"$gt": now}}
        if user_id is not None:
            query["user_id"] = user_id
        rows = []
        for doc in self.collection.find(query).sort("last_used_at", DESCENDING):
            rows.append({"id": doc["_id"][:12], "full_id": doc["_id"], "user_id": doc.get("user_id", ""),
                         "username": doc.get("username", ""), "user_agent": doc.get("user_agent", ""),
                         "ip": doc.get("ip", ""), "created_at": doc.get("created_at"),
                         "last_used_at": doc.get("last_used_at"), "expires_at": doc.get("expires_at")})
        return rows
