"""Customer-message inbox: Meta webhook (no login, signature-checked) and the Admin setup page.

/meta/webhook        GET: subscription handshake.  POST: signed Meta events.
/inbox/setup         Admin: configuration status, connection check, page subscription,
                     history import, recent conversations.
"""

import json
import logging

from flask import abort, jsonify, render_template, request

from .. import inbox
from .. import media_store
from ..auth import ROLE_ADMIN, require_roles

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/meta/webhook"
MAX_WEBHOOK_BYTES = 5 * 1024 * 1024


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

    # --------------------------------------------------------------- admin
    @app.get("/inbox/setup")
    @require_roles(ROLE_ADMIN)
    def inbox_setup():
        cfg = config_factory()
        callback = request.url_root.rstrip("/").replace("http://", "https://") + WEBHOOK_PATH
        conversations = inbox.recent_conversations(colls, limit=30)
        return render_template("inbox_setup.html", status=cfg.status(), stats=inbox.stats(colls),
                               callback_url=callback, conversations=conversations,
                               display_name=inbox.display_name, media_ready=_media_store() is not None)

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
