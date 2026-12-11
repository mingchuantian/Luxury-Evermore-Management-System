"""Customer appointments: a shared schedule opened through a secret link (no login),
with phone notifications through ntfy.

Collection "appointments":
  * one document per appointment (kind = "appointment")
  * one settings document, _id = "settings": the secret link token and the date of
    the last nightly summary.

Times are Singapore time (UTC+8, no daylight saving) on screen; stored as naive UTC
like the rest of the database.

Notifications (all in English):
  * created, changed, cancelled, deleted — straight away;
  * 22:00 every evening — tomorrow's appointments (only if there are any);
  * 2 hours and 30 minutes before each booked appointment.
Each reminder is claimed in the database before it is sent, so a restart or a second
worker never sends it twice; when the time of an appointment changes, its reminders
are re-armed for the new time.
"""

import hmac
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from bson import ObjectId

logger = logging.getLogger(__name__)

SGT = timezone(timedelta(hours=8))
KIND = "appointment"
SETTINGS_ID = "settings"
HOSTS = ("Miffy", "Yen", "Other")
STATUSES = ("booked", "cancelled")
TEXT_LIMITS = {"customer": 120, "contact": 120, "bags": 1000, "host_other": 60, "notes": 2000, "by": 40}
REMINDERS = (("2h", timedelta(hours=2)), ("30m", timedelta(minutes=30)))
REMINDER_GRACE = timedelta(minutes=15)   # a reminder missed by more than this (server down) is skipped
SUMMARY_HOUR = 22
TICK_SECONDS = 60


# --------------------------------------------------------------------- time
def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_sgt(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc).astimezone(SGT)


def from_sgt(day: str, clock: str) -> datetime:
    local = datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M").replace(tzinfo=SGT)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def nice_time(value: datetime) -> str:
    """'Sat 6 Dec, 3:00 PM' (Singapore time)."""
    local = to_sgt(value)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%a')} {local.day} {local.strftime('%b')}, {hour}:{local.strftime('%M %p')}"


def nice_clock(value: datetime) -> str:
    local = to_sgt(value)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{hour}:{local.strftime('%M %p')}"


# -------------------------------------------------------------------- link
def get_token(coll) -> str:
    doc = coll.find_one({"_id": SETTINGS_ID}) or {}
    token = doc.get("token")
    if not token:
        token = secrets.token_urlsafe(32)
        coll.update_one({"_id": SETTINGS_ID, "token": {"$exists": False}}, {"$set": {"token": token}}, upsert=True)
        token = (coll.find_one({"_id": SETTINGS_ID}) or {}).get("token") or token
    return token


def new_token(coll) -> str:
    token = secrets.token_urlsafe(32)
    coll.update_one({"_id": SETTINGS_ID}, {"$set": {"token": token}}, upsert=True)
    return token


def token_ok(coll, given: str) -> bool:
    expected = (coll.find_one({"_id": SETTINGS_ID}) or {}).get("token")
    return bool(expected and given and hmac.compare_digest(str(given), str(expected)))


# ------------------------------------------------------------ notifications
def ntfy_url() -> str:
    return (os.getenv("APPOINTMENT_NTFY_URL") or "").strip()


def notify(title: str, message: str, tags: str = "", priority: str = "default", sync: bool = False,
           url: str = "") -> None:
    """Send to the ntfy topic (in the background unless sync). ``url`` overrides the appointment topic."""
    url = (url or "").strip() or ntfy_url()
    if not url:
        return
    if "://" not in url:
        url = "https://" + url

    def send():
        try:
            headers = {"Title": title.encode("utf-8"), "Priority": priority}
            if tags:
                headers["Tags"] = tags
            response = requests.post(url, data=message.encode("utf-8"), headers=headers, timeout=15)
            if response.status_code >= 300:
                logger.warning("ntfy returned %s: %s", response.status_code, response.text[:200])
        except Exception:  # noqa: BLE001 - a lost notification must never break the schedule
            logger.warning("ntfy send failed", exc_info=True)

    if sync:
        send()
    else:
        threading.Thread(target=send, daemon=True).start()


def host_label(doc: Dict[str, Any]) -> str:
    if doc.get("host") == "Other":
        return (doc.get("host_other") or "").strip() or "Other"
    return doc.get("host") or ""


def describe(doc: Dict[str, Any], with_time: bool = True) -> str:
    lines = []
    if with_time:
        lines.append(f"🕒 {nice_time(doc['starts_at'])}")
    if doc.get("customer"):
        lines.append(f"👤 {doc['customer']}" + (f" ({doc['contact']})" if doc.get("contact") else ""))
    elif doc.get("contact"):
        lines.append(f"👤 {doc['contact']}")
    if host_label(doc):
        lines.append(f"🙋 Host: {host_label(doc)}")
    if doc.get("bags"):
        lines.append(f"👜 {doc['bags']}")
    if doc.get("notes"):
        lines.append(f"📝 {doc['notes']}")
    return "\n".join(lines)


def _by(by: str) -> str:
    return f" by {by}" if by else ""


# ------------------------------------------------------------------- data
FIELDS = ("customer", "contact", "bags", "host", "host_other", "notes")


class AppointmentError(ValueError):
    pass


def clean(payload: Dict[str, Any]) -> Dict[str, Any]:
    day = str(payload.get("date") or "").strip()
    clock = str(payload.get("time") or "").strip()
    if not day or not clock:
        raise AppointmentError("Date and time are required.")
    try:
        starts_at = from_sgt(day, clock)
    except ValueError:
        raise AppointmentError("Date or time is not valid.")
    data: Dict[str, Any] = {"starts_at": starts_at}
    for field in FIELDS:
        value = " ".join(str(payload.get(field) or "").split()) if field not in ("bags", "notes") \
            else str(payload.get(field) or "").strip()
        data[field] = value[:TEXT_LIMITS.get(field, 200)]
    if data["host"] not in HOSTS:
        data["host"] = ""
    if data["host"] != "Other":
        data["host_other"] = ""
    status = str(payload.get("status") or "booked")
    data["status"] = status if status in STATUSES else "booked"
    return data


def by_of(payload: Dict[str, Any]) -> str:
    return " ".join(str(payload.get("by") or "").split())[:TEXT_LIMITS["by"]]


def public(doc: Dict[str, Any], store=None) -> Dict[str, Any]:
    local = to_sgt(doc["starts_at"])
    out = {k: doc.get(k, "") for k in FIELDS}
    out.update({
        "id": str(doc["_id"]),
        "date": local.strftime("%Y-%m-%d"),
        "time": local.strftime("%H:%M"),
        "when": nice_time(doc["starts_at"]),
        "clock": nice_clock(doc["starts_at"]),
        "status": doc.get("status", "booked"),
        "host_label": host_label(doc),
        "updated_by": doc.get("updated_by", ""),
        "updated_at": nice_time(doc["updated_at"]) if doc.get("updated_at") else "",
        "created_by": doc.get("created_by", ""),
        "photos": photo_links(store, doc),
    })
    return out


def list_appointments(coll, past: bool = False, now: Optional[datetime] = None, store=None) -> List[Dict[str, Any]]:
    now = now or utc_now()
    # "Upcoming" keeps today's earlier appointments on screen until the day is over.
    start_of_today = datetime.combine(to_sgt(now).date(), datetime.min.time()).replace(tzinfo=SGT)
    cut = start_of_today.astimezone(timezone.utc).replace(tzinfo=None)
    if past:
        cursor = coll.find({"kind": KIND, "starts_at": {"$lt": cut}}).sort("starts_at", -1).limit(200)
    else:
        cursor = coll.find({"kind": KIND, "starts_at": {"$gte": cut}}).sort("starts_at", 1)
    return [public(doc, store) for doc in cursor]


def create(coll, payload: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or utc_now()
    data = clean(payload)
    by = by_of(payload)
    doc = dict(data, kind=KIND, created_at=now, created_by=by, updated_at=now, updated_by=by, reminded={})
    doc["_id"] = coll.insert_one(doc).inserted_id
    if doc["status"] == "booked":
        notify(f"New appointment{_by(by)}", describe(doc), tags="calendar,new")
    return public(doc)


def _changes(old: Dict[str, Any], new: Dict[str, Any]) -> List[str]:
    out = []
    if old.get("starts_at") != new["starts_at"]:
        out.append(f"Time: {nice_time(old['starts_at'])} → {nice_time(new['starts_at'])}")
    if old.get("status", "booked") != new["status"]:
        out.append("Status: " + ("CANCELLED" if new["status"] == "cancelled" else "booked again"))
    labels = {"customer": "Customer", "contact": "Contact", "bags": "Bags", "notes": "Notes"}
    for field, label in labels.items():
        if (old.get(field) or "") != new[field]:
            out.append(f"{label}: {new[field] or '(removed)'}")
    if host_label(old) != host_label(new):
        out.append(f"Host: {host_label(new) or '(none)'}")
    return out


def update(coll, appointment_id: str, payload: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or utc_now()
    old = _get(coll, appointment_id)
    if not payload.get("status"):
        payload = dict(payload, status=old.get("status", "booked"))   # unchanged unless asked
    data = clean(payload)
    by = by_of(payload)
    changes = _changes(old, data)
    if not changes:
        return public(old)
    sets = dict(data, updated_at=now, updated_by=by)
    if old.get("starts_at") != data["starts_at"] or old.get("status") != data["status"]:
        sets["reminded"] = {}                       # reminders follow the new time
    coll.update_one({"_id": old["_id"]}, {"$set": sets})
    new = dict(old, **sets)
    if data["status"] == "cancelled" and old.get("status", "booked") != "cancelled":
        title, tags = f"Appointment CANCELLED{_by(by)}", "x,calendar"
    elif old.get("starts_at") != data["starts_at"]:
        title, tags = f"Appointment moved{_by(by)}", "calendar,arrows_counterclockwise"
    else:
        title, tags = f"Appointment updated{_by(by)}", "calendar,pencil2"
    notify(title, describe(new) + "\n\nChanged:\n" + "\n".join("• " + c for c in changes), tags=tags)
    return public(new)


def delete(coll, appointment_id: str, by: str = "", store=None) -> None:
    old = _get(coll, appointment_id)
    coll.delete_one({"_id": old["_id"]})
    if store is not None:
        for photo in old.get("photos") or []:
            try:
                store.delete(photo["key"])
            except Exception:  # noqa: BLE001 - the appointment is gone either way
                logger.warning("Deleting appointment photo failed: %s", photo.get("key"), exc_info=True)
    was = "" if old.get("status", "booked") == "booked" else "\n(It was already cancelled.)"
    notify(f"Appointment DELETED{_by(by)}", describe(old) + was, tags="wastebasket,calendar")


def _get(coll, appointment_id: str) -> Dict[str, Any]:
    try:
        oid = ObjectId(appointment_id)
    except Exception:
        raise AppointmentError("Appointment not found.")
    doc = coll.find_one({"_id": oid, "kind": KIND})
    if not doc:
        raise AppointmentError("Appointment not found (it may have been deleted).")
    return doc


# ------------------------------------------------------------------ photos
# Stored in OSS next to the item photos: item-media/_appointments/<appointment id>/…
# (the RAM policy already allows item-media/*). The appointment keeps the list of keys.
MAX_PHOTOS = 30
MAX_PHOTO_BYTES = 24 * 1024 * 1024        # one signed upload, no multipart needed
PHOTO_EXTS = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".gif")


def photo_prefix(appointment_id: str) -> str:
    from .media_store import media_prefix
    return f"{media_prefix()}_appointments/{appointment_id}/"


def photo_links(store, doc: Dict[str, Any]) -> List[Dict[str, str]]:
    if store is None:
        return []
    from .media_store import PREVIEW_PROCESS, THUMB_PROCESS
    out = []
    for photo in doc.get("photos") or []:
        try:
            out.append({"key": photo["key"], "thumb": store.get_url(photo["key"], THUMB_PROCESS),
                        "preview": store.get_url(photo["key"], PREVIEW_PROCESS), "original": store.get_url(photo["key"]),
                        "by": photo.get("by", "")})
        except Exception:  # noqa: BLE001
            logger.warning("Signing appointment photo failed", exc_info=True)
    return out


def plan_photo(coll, store, appointment_id: str, name: str, content_type: str, size: int) -> Dict[str, Any]:
    import os.path
    import secrets as _secrets
    from .media_store import safe_filename
    doc = _get(coll, appointment_id)
    content_type = (content_type or "").strip().lower() or "application/octet-stream"
    ext = os.path.splitext(name or "")[1].lower()
    if not (content_type.startswith("image/") or ext in PHOTO_EXTS):
        raise AppointmentError("Only photos can be added.")
    if not size or size > MAX_PHOTO_BYTES:
        raise AppointmentError("This photo is too big (24 MB at most).")
    if len(doc.get("photos") or []) >= MAX_PHOTOS:
        raise AppointmentError(f"An appointment can have {MAX_PHOTOS} photos at most.")
    stamp = to_sgt(utc_now()).strftime("%Y%m%d-%H%M%S")
    key = f"{photo_prefix(str(doc['_id']))}{stamp}-{_secrets.token_hex(3)}-{safe_filename(name, content_type)}"
    return {"key": key, "url": store.put_url(key, content_type), "headers": {"Content-Type": content_type}}


def add_photo(coll, store, appointment_id: str, key: str, by: str = "", now: Optional[datetime] = None) -> None:
    now = now or utc_now()
    doc = _get(coll, appointment_id)
    if not key.startswith(photo_prefix(str(doc["_id"]))) or "/" in key[len(photo_prefix(str(doc["_id"]))):]:
        raise AppointmentError("Unknown photo.")
    if not store.exists(key):
        raise AppointmentError("The photo did not finish uploading.")
    coll.update_one({"_id": doc["_id"], "photos.key": {"$ne": key}},
                    {"$push": {"photos": {"key": key, "at": now, "by": by}},
                     "$set": {"updated_at": now, "updated_by": by}})


def photos_added(coll, appointment_id: str, count: int, by: str = "") -> None:
    doc = _get(coll, appointment_id)
    if count > 0:
        notify(f"📷 {count} photo{'s' if count != 1 else ''} added{_by(by)}", describe(doc), tags="camera")


def remove_photo(coll, store, appointment_id: str, key: str, by: str = "", now: Optional[datetime] = None) -> None:
    now = now or utc_now()
    doc = _get(coll, appointment_id)
    if not any(p.get("key") == key for p in doc.get("photos") or []):
        raise AppointmentError("Photo not found.")
    coll.update_one({"_id": doc["_id"]}, {"$pull": {"photos": {"key": key}},
                                         "$set": {"updated_at": now, "updated_by": by}})
    try:
        store.delete(key)
    except Exception:  # noqa: BLE001
        logger.warning("Deleting appointment photo failed: %s", key, exc_info=True)
    notify(f"🗑 Photo removed{_by(by)}", describe(doc), tags="camera")


# --------------------------------------------------------------- reminders
def run_due(coll, now: Optional[datetime] = None) -> Dict[str, int]:
    """Send whatever is due right now. Safe to call every minute from any number of workers."""
    now = now or utc_now()
    sent = {"reminders": 0, "summary": 0}

    for key, before in REMINDERS:
        # appointments whose reminder moment has come and that have not started yet
        for doc in coll.find({"kind": KIND, "status": "booked",
                              "starts_at": {"$gt": now, "$lte": now + before}}):
            due = doc["starts_at"] - before
            if key == "2h" and now - due > REMINDER_GRACE:
                continue                                  # long missed (e.g. server was down); 30m still comes
            if doc.get("updated_at") and doc["updated_at"] >= due:
                continue                                  # the change notice already told everyone
            stamp = doc["starts_at"].isoformat()
            claimed = coll.update_one({"_id": doc["_id"], f"reminded.{key}": {"$ne": stamp}},
                                      {"$set": {f"reminded.{key}": stamp}})
            if claimed.modified_count != 1:
                continue
            minutes = int((doc["starts_at"] - now).total_seconds() // 60) + 1
            lead = "2 hours" if key == "2h" else "30 minutes"
            if minutes < (110 if key == "2h" else 25):
                lead = f"{minutes} minutes"
            notify(f"⏰ Appointment in {lead} — {nice_clock(doc['starts_at'])}", describe(doc),
                   tags="alarm_clock", priority="high" if key == "30m" else "default", sync=True)
            sent["reminders"] += 1

    local = to_sgt(now)
    if local.hour >= SUMMARY_HOUR:
        today = local.strftime("%Y-%m-%d")
        claimed = coll.update_one({"_id": SETTINGS_ID, "summary_sent_for": {"$ne": today}},
                                  {"$set": {"summary_sent_for": today}}, upsert=False)
        if claimed.modified_count == 1:
            tomorrow = local.date() + timedelta(days=1)
            start = datetime.combine(tomorrow, datetime.min.time()).replace(tzinfo=SGT)
            lo = start.astimezone(timezone.utc).replace(tzinfo=None)
            hi = lo + timedelta(days=1)
            docs = list(coll.find({"kind": KIND, "status": "booked", "starts_at": {"$gte": lo, "$lt": hi}})
                        .sort("starts_at", 1))
            if docs:
                body = "\n\n".join(f"{i + 1}. " + describe(d).replace(f"🕒 {nice_time(d['starts_at'])}",
                                                                       f"🕒 {nice_clock(d['starts_at'])}")
                                   for i, d in enumerate(docs))
                title = f"Tomorrow ({start.strftime('%a')} {tomorrow.day} {start.strftime('%b')}): " \
                        f"{len(docs)} appointment{'s' if len(docs) != 1 else ''}"
                notify(title, body, tags="calendar,crescent_moon", sync=True)
                sent["summary"] = 1
    return sent


_thread = None


def start_scheduler(coll) -> None:
    global _thread
    if _thread and _thread.is_alive():
        return
    if (os.getenv("APPOINTMENT_REMINDERS_ENABLED") or "true").strip().lower() in {"0", "false", "no", "off"}:
        logger.info("Appointment reminders disabled by APPOINTMENT_REMINDERS_ENABLED")
        return
    try:
        get_token(coll)                     # make sure the settings document exists
        coll.create_index([("kind", 1), ("starts_at", 1)])
    except Exception:  # noqa: BLE001
        logger.warning("Appointment setup failed", exc_info=True)

    def loop():
        while True:
            try:
                run_due(coll)
            except Exception:  # noqa: BLE001
                logger.exception("Appointment reminder tick failed")
            time.sleep(TICK_SECONDS)

    _thread = threading.Thread(target=loop, name="appointment-reminders", daemon=True)
    _thread.start()
