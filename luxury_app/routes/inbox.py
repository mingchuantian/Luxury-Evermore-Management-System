"""Customer-message inbox: Meta webhook (no login, signature-checked) and the Admin setup page.

/meta/webhook        GET: subscription handshake.  POST: signed Meta events.
/inbox/setup         Admin: configuration status, connection check, page subscription,
                     history import, recent conversations.
/inbox/capture/*     WhatsApp Web capture extension (no login; per-computer token,
                     see inbox_wa_web.py).
"""

import json
import logging

from flask import abort, jsonify, render_template, request, session

from .. import inbox
from .. import inbox_wa_web
from .. import media_store
from ..auth import ROLE_ADMIN, require_roles

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/meta/webhook"
MAX_WEBHOOK_BYTES = 5 * 1024 * 1024
CAPTURE_PATH = "/inbox/capture/wa-web"
CAPTURE_PING_PATH = "/inbox/capture/ping"
MAX_CAPTURE_BYTES = 2 * 1024 * 1024


def _media_store():
    try:
        store = media_store.get_store()
        return None if store.configuration_error() else store
    except Exception:  # noqa: BLE001
        return None


def register(app, colls: "inbox.Collections", config_factory=inbox.Config):

    # ------------------------------------------------------------- webhook
    @app.get(WEBHOOK_PATH)
    def meta_webhook_verify():
        cfg = config_factory()
        answer = inbox.verify_subscription(cfg, request.args.get("hub.mode", ""),
                                           request.args.get("hub.verify_token", ""),
                                           request.args.get("hub.challenge", ""))
        if answer is None:
            abort(403)
        return answer, 200, {"Content-Type": "text/plain; charset=utf-8"}

    @app.post(WEBHOOK_PATH)
    def meta_webhook_receive():
        cfg = config_factory()
        if not cfg.app_secret:
            # Without the secret we cannot tell Meta from anyone else; Meta retries later.
            return "not configured", 503
        if (request.content_length or 0) > MAX_WEBHOOK_BYTES:
            abort(413)
        raw = request.get_data(cache=True) or b""
        if not inbox.verify_signature(cfg.app_secret, raw, request.headers.get(inbox.SIGNATURE_HEADER, "")):
            logger.warning("Rejected a webhook with a bad signature from %s", request.remote_addr)
            abort(403)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            body = {"_unparsable": raw.decode("utf-8", errors="replace")[:100000]}
        event_id = inbox.record_event(colls, provider="meta", channel=inbox.channel_of(body), kind="webhook",
                                      body=body, raw_size=len(raw), signature_ok=True,
                                      headers=dict(request.headers))
        result = inbox.process_event(colls, colls.events.find_one({"_id": event_id}), cfg)
        try:
            inbox.follow_up(colls, cfg, result, store=_media_store())
        except Exception:  # noqa: BLE001
            logger.exception("Inbox follow-up could not be scheduled.")
        return "EVENT_RECEIVED", 200

    # ------------------------------------------------- browser capture (WhatsApp Web)
    def _capture_device():
        return inbox_wa_web.device_for(request.headers.get("Authorization", ""))

    @app.route(CAPTURE_PING_PATH, methods=["GET", "POST", "OPTIONS"])
    def inbox_capture_ping():
        if request.method == "OPTIONS":
            return "", 204
        device = _capture_device()
        if not device:
            return jsonify({"ok": False, "message": "设备令牌不对，或服务器还没配置 INBOX_CAPTURE_TOKENS"}), 401
        return jsonify({"ok": True, "device": device, "server_time": inbox.utc_now().isoformat() + "Z"})

    @app.route(CAPTURE_PATH, methods=["POST", "OPTIONS"])
    def inbox_capture_wa_web():
        if request.method == "OPTIONS":
            return "", 204
        device = _capture_device()
        if not device:
            return jsonify({"ok": False, "message": "设备令牌不对"}), 401
        if (request.content_length or 0) > MAX_CAPTURE_BYTES:
            return jsonify({"ok": False, "message": "too large"}), 413
        raw = request.get_data(cache=True) or b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return jsonify({"ok": False, "message": "bad json"}), 400
        if not isinstance(body, dict):
            return jsonify({"ok": False, "message": "bad json"}), 400
        items = body.get("items") or []
        if not isinstance(items, list) or len(items) > inbox_wa_web.MAX_ITEMS:
            return jsonify({"ok": False, "message": "bad items"}), 400
        reset_at = inbox_wa_web.last_reset(colls)
        items, dropped = inbox_wa_web.drop_before_reset(items, reset_at)
        if dropped:
            body = dict(body, items=items, dropped_before_reset=dropped)
        kind = inbox_wa_web.KIND_CAPTURE if items else inbox_wa_web.KIND_HEARTBEAT
        try:
            inbox_wa_web.record_device(colls, device, body, has_items=bool(items))
        except Exception:  # noqa: BLE001 – health bookkeeping never blocks storing messages
            logger.exception("Could not update capture device %s", device)
        event_id = inbox.record_event(colls, provider=inbox_wa_web.PROVIDER, channel=inbox.CHANNEL_WHATSAPP,
                                      kind=kind, body=body, raw_size=len(raw),
                                      headers=dict(request.headers), extra={"device": device})
        stored = 0
        if items:
            result = inbox.process_event(colls, colls.events.find_one({"_id": event_id}))
            stored = len(set(result["messages"]))
        else:
            colls.events.update_one({"_id": event_id}, {"$set": {"parse": {
                "status": "ignored", "parser_version": inbox.PARSER_VERSION, "at": inbox.utc_now()}}})
        return jsonify({"ok": True, "messages": stored, "dropped": dropped,
                        "reset_at": reset_at.isoformat() + "Z" if reset_at else None})

    # --------------------------------------------------------------- admin
    @app.get("/inbox/setup")
    @require_roles(ROLE_ADMIN)
    def inbox_setup():
        cfg = config_factory()
        callback = request.url_root.rstrip("/").replace("http://", "https://") + WEBHOOK_PATH
        conversations = inbox.recent_conversations(colls, limit=30)
        return render_template("inbox_setup.html", status=cfg.status(), stats=inbox.stats(colls),
                               callback_url=callback, conversations=conversations,
                               display_name=inbox.display_name, media_ready=_media_store() is not None,
                               capture_devices=inbox_wa_web.devices_status(colls),
                               capture_url=request.url_root.rstrip("/").replace("http://", "https://"))

    @app.post("/inbox/setup/check")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_check():
        return jsonify({"ok": True, "steps": inbox.check_connection(config_factory())})

    @app.post("/inbox/setup/subscribe")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_subscribe():
        try:
            fields = inbox.subscribe_page(config_factory())
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "message": inbox.explain_error(exc)}), 400
        return jsonify({"ok": True, "message": "已订阅：" + fields})

    @app.post("/inbox/setup/backfill")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_backfill():
        body = request.get_json(silent=True) or {}
        try:
            step = inbox.backfill_step(colls, config_factory(), after=str(body.get("after") or ""))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "message": inbox.explain_error(exc)}), 400
        return jsonify({"ok": True, **step})

    @app.post("/inbox/setup/profiles")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_profiles():
        cfg = config_factory()
        done, failed = 0, 0
        for conv in colls.conversations.find({"customer.profile_fetched_at": {"$exists": False}},
                                             {"_id": 1}).limit(30):
            try:
                done += 1 if inbox.refresh_profile(colls, cfg, conv["_id"]) else 0
            except Exception:  # noqa: BLE001
                failed += 1
        return jsonify({"ok": True, "updated": done, "failed": failed})

    @app.post("/inbox/setup/reprocess")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_reprocess():
        return jsonify({"ok": True, "result": inbox.reprocess_events(colls)})

    @app.post("/inbox/setup/wipe-wa-web")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_wipe_wa_web():
        return jsonify({"ok": True, "result": inbox_wa_web.wipe(colls, by=session.get("username") or "")})

    @app.post("/inbox/setup/device-alerts")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_device_alerts():
        body = request.get_json(silent=True) or {}
        try:
            on = inbox_wa_web.set_alerts(colls, str(body.get("device") or ""), bool(body.get("on")),
                                         by=session.get("username") or "")
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        return jsonify({"ok": True, "on": on})

    @app.post("/inbox/setup/rebuild-wa-web")
    @require_roles(ROLE_ADMIN)
    def inbox_setup_rebuild_wa_web():
        return jsonify({"ok": True, "result": inbox_wa_web.rebuild(colls)})
