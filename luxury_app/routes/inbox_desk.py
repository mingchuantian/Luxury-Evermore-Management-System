"""客服工作台 (customer-message desk): /inbox.

/inbox                         the desk page (conversation list + chat)
/inbox/w/login                 desk login (GET form, POST username/password) — "remember 30 days"
/inbox/w/logout                POST: forget this device
/inbox/w/devices               GET: remembered devices; POST revoke one / all others
/inbox/w/api/conversations     GET: conversations by latest message time (q, channel, before)
/inbox/w/api/conversations/<id>/messages   GET: messages by time (before = older page, after = new ones)
/inbox/w/api/conversations/<id>/draft      POST: AI reply draft (voice note or typed instruction)
/inbox/w/api/drafts/<run id>/copied        POST: the text the staff copied (for improving drafts)

Who is logged in is decided by an `auth` object:
  - on its own (single-site mode): DeskCookieAuth — the desk's own 30-day cookie; these paths skip
    the main 20-minute login (see auth.require_login); only Admin users get in (inbox_desk.DESK_ROLES).
  - on the tools site: the tools login (sites/tools.py passes ToolsDeskAuth), so the desk login
    page just sends people to the tools login and "devices" lists the tools-site logins.
"""

import functools
import os
import time

from flask import g, jsonify, make_response, redirect, render_template, request
from werkzeug.security import check_password_hash

from .. import inbox, inbox_ai, inbox_desk

DESK_PATH = "/inbox"
LOGIN_PATH = "/inbox/w/login"


def _cookie_secure() -> bool:
    return (os.getenv("INBOX_COOKIE_SECURE") or "true").strip().lower() not in ("0", "false", "no", "off")


class DeskCookieAuth:
    """The desk's own login: a 30-day sliding cookie per device (single-site mode)."""
    external_login = False
    login_url = LOGIN_PATH

    def __init__(self, colls, users):
        self.colls, self.users = colls, users

    def current(self):
        return inbox_desk.resolve(self.colls, self.users, request.cookies.get(inbox_desk.COOKIE_NAME, ""))

    def after(self, response):
        # keep the browser's cookie as long-lived as the sliding server-side expiry
        response.set_cookie(inbox_desk.COOKIE_NAME, request.cookies.get(inbox_desk.COOKIE_NAME),
                            max_age=int(inbox_desk.LIFETIME.total_seconds()), path=inbox_desk.COOKIE_PATH,
                            secure=_cookie_secure(), httponly=True, samesite="Lax")

    def logout(self, session_id):
        inbox_desk.revoke(self.colls, session_id)
        response = make_response(redirect(LOGIN_PATH))
        response.delete_cookie(inbox_desk.COOKIE_NAME, path=inbox_desk.COOKIE_PATH)
        return response

    def active(self, user_id):
        return inbox_desk.active_sessions(self.colls, user_id)

    def revoke(self, session_id, user):
        inbox_desk.revoke(self.colls, session_id)

    def revoke_others(self, user_id, keep_session_id, user):
        return inbox_desk.revoke_others(self.colls, user_id, keep_session_id)


def register(app, colls: "inbox.Collections", users, auth=None):
    inbox_desk.ensure_indexes(colls)
    auth = auth or DeskCookieAuth(colls, users)

    def desk_user():
        return auth.current()

    def needs_desk(api: bool):
        def deco(fn):
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                found = desk_user()
                if not found:
                    if api:
                        return jsonify({"ok": False, "login": True, "message": "需要重新登录"}), 401
                    return redirect(auth.login_url)
                g.desk_user, g.desk_session = found["user"], found["session_id"]
                response = make_response(fn(*args, **kwargs))
                auth.after(response)
                response.headers["Cache-Control"] = "no-store"
                return response
            return wrapper
        return deco

    # --------------------------------------------------------------- login
    @app.get(LOGIN_PATH)
    def inbox_desk_login():
        if auth.external_login:
            return redirect(auth.login_url)
        if desk_user():
            return redirect(DESK_PATH)
        return render_template("inbox_desk_login.html", error=None)

    @app.post(LOGIN_PATH)
    def inbox_desk_login_post():
        if auth.external_login:
            return redirect(auth.login_url)
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        user = users.find_one({"username": username}) if username else None
        if not user or not check_password_hash(user.get("password_hash", ""), password):
            time.sleep(1)      # slows down password guessing
            return render_template("inbox_desk_login.html", error="用户名或密码错误"), 401
        if user.get("role") not in inbox_desk.DESK_ROLES:
            return render_template("inbox_desk_login.html", error="这个账号没有客服工作台的权限"), 403
        token = inbox_desk.start_session(colls, user, request.headers.get("User-Agent", ""),
                                         request.headers.get("X-Forwarded-For", request.remote_addr or ""))
        response = make_response(redirect(DESK_PATH))
        response.set_cookie(inbox_desk.COOKIE_NAME, token, max_age=int(inbox_desk.LIFETIME.total_seconds()),
                            path=inbox_desk.COOKIE_PATH, secure=_cookie_secure(), httponly=True, samesite="Lax")
        return response

    @app.post("/inbox/w/logout")
    @needs_desk(api=False)
    def inbox_desk_logout():
        return auth.logout(g.desk_session)

    @app.get("/inbox/w/devices")
    @needs_desk(api=True)
    def inbox_desk_devices():
        rows = auth.active(str(g.desk_user["_id"]))
        return jsonify({"ok": True, "devices": [
            {"id": r["id"], "current": r["full_id"] == g.desk_session, "user_agent": r["user_agent"],
             "created_at": inbox_desk._iso(r["created_at"]), "last_used_at": inbox_desk._iso(r["last_used_at"])}
            for r in rows]})

    @app.post("/inbox/w/devices/revoke")
    @needs_desk(api=True)
    def inbox_desk_devices_revoke():
        body = request.get_json(silent=True) or {}
        user_id = str(g.desk_user["_id"])
        if body.get("others"):
            return jsonify({"ok": True, "revoked": auth.revoke_others(user_id, g.desk_session, g.desk_user)})
        short = str(body.get("id") or "")
        for row in auth.active(user_id):
            if row["id"] == short and short:
                auth.revoke(row["full_id"], g.desk_user)
                return jsonify({"ok": True, "revoked": 1})
        return jsonify({"ok": False, "message": "没找到这个设备"}), 404

    # ---------------------------------------------------------------- desk
    @app.get(DESK_PATH)
    @needs_desk(api=False)
    def inbox_desk_page():
        return render_template("inbox_desk.html", username=g.desk_user.get("username", ""))

    @app.get("/inbox/w/api/conversations")
    @needs_desk(api=True)
    def inbox_desk_conversations():
        data = inbox_desk.list_conversations(colls, q=request.args.get("q", ""),
                                             channel=request.args.get("channel", ""),
                                             before=request.args.get("before", ""))
        return jsonify({"ok": True, **data})

    @app.get("/inbox/w/api/conversations/<path:conversation_id>/messages")
    @needs_desk(api=True)
    def inbox_desk_messages(conversation_id):
        data = inbox_desk.list_messages(colls, conversation_id, before=request.args.get("before", ""),
                                        after=request.args.get("after", ""))
        if data["conversation"] is None:
            return jsonify({"ok": False, "message": "没有这个对话"}), 404
        return jsonify({"ok": True, **data})

    @app.post("/inbox/w/api/conversations/<path:conversation_id>/draft")
    @needs_desk(api=True)
    def inbox_desk_draft(conversation_id):
        if (request.content_length or 0) > inbox_ai.MAX_AUDIO_BYTES + 1024 * 1024:
            return jsonify({"ok": False, "message": "录音太长了"}), 413
        if request.files.get("audio"):
            upload = request.files["audio"]
            audio, name, mime = upload.read(), upload.filename or "voice.webm", upload.mimetype or ""
            fields = request.form
        else:
            audio, name, mime = None, "", ""
            fields = request.get_json(silent=True) or {}
        try:
            result = inbox_ai.draft_reply(colls, conversation_id, g.desk_user,
                                          instruction=str(fields.get("instruction") or "")[:4000],
                                          audio=audio, audio_name=name, audio_mime=mime,
                                          previous_draft=str(fields.get("previous_draft") or ""))
        except inbox_ai.AIError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        except Exception:  # noqa: BLE001
            import logging
            logging.getLogger(__name__).exception("Reply draft failed")
            return jsonify({"ok": False, "message": "生成失败，请再试一次"}), 502
        return jsonify({"ok": True, **result})

    @app.post("/inbox/w/api/drafts/<run_id>/copied")
    @needs_desk(api=True)
    def inbox_desk_draft_copied(run_id):
        body = request.get_json(silent=True) or {}
        return jsonify({"ok": inbox_ai.mark_copied(colls, run_id, str(body.get("text") or ""))})
