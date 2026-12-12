"""The tools site (tools.bagradar.com): day-to-day product work.

Login: one login per device that lasts TOOLS_LOGIN_DAYS (default 3) and does not slide forward.
Each login is a `device_sessions` record (device_login.py), listed and revocable at /devices.
The browser keeps a signed cookie (le_tools) holding the device token; every request re-checks
the record and re-reads the account's role from `users`.

Who may log in: every role that can use at least one tools feature (registry.site_roles).
Which pages a role may open: the feature's `roles` in registry.FEATURES, checked here for
every path the feature owns (the route code keeps its own checks as a second line).
"""

import time
from datetime import timedelta
from pathlib import Path

from flask import Flask, flash, g, jsonify, make_response, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from ..device_login import DeviceLogins
from ..security import init_csrf
from . import registry
from .common import SiteConfig, first_link_for, init_base, install_nav, remote_ip, wants_json

TEMPLATES = Path(__file__).absolute().parents[2] / "templates"
COOKIE_NAME = "le_tools"
OPEN_PATHS = ("/login", "/logout", "/favicon.ico")


class ToolsDeskAuth:
    """Lets the 客服工作台 (routes/inbox_desk.py) use the tools-site login."""
    external_login = True
    login_url = "/login?next=/inbox"

    def __init__(self, store: DeviceLogins):
        self.store = store

    def current(self):
        user = g.get("tools_user")
        return {"user": user, "session_id": g.get("tools_session")} if user else None

    def after(self, response):
        return None

    def logout(self, session_id):
        self.store.revoke(session_id, by=session.get("username", ""))
        session.clear()
        return redirect("/login")

    def active(self, user_id):
        return self.store.active(user_id)

    def revoke(self, session_id, user):
        self.store.revoke(session_id, by=user.get("username", ""))

    def revoke_others(self, user_id, keep_session_id, user):
        return self.store.revoke_others(user_id, keep_session_id, by=user.get("username", ""))


def create_tools_app(deps, secret: str, cfg: SiteConfig) -> Flask:
    app = Flask("luxury_app", template_folder=str(TEMPLATES))
    init_base(app, secret, registry.TOOLS, cfg)
    app.config.update(
        SESSION_COOKIE_NAME=COOKIE_NAME,
        SESSION_COOKIE_SECURE=cfg.tools_url.startswith("https://"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    app.permanent_session_lifetime = timedelta(days=cfg.login_days)
    init_csrf(app)

    store = DeviceLogins(deps.device_sessions, registry.TOOLS, timedelta(days=cfg.login_days),
                         roles=registry.site_roles(registry.TOOLS))
    app.le_device_logins = store
    app.le_desk_auth = ToolsDeskAuth(store)

    _register_login(app, deps, store, cfg)
    for feature in registry.features(registry.TOOLS, split=True):
        if feature.register:
            feature.register(app, deps)

    install_nav(app, registry.TOOLS, cfg, extra_links=({"title": "登录设备", "href": "/devices", "badge": "",
                                                       "order": 999, "feature": "devices"},))
    _install_guard(app, deps, store)
    return app


def _install_guard(app, deps, store: DeviceLogins):
    @app.before_request
    def _tools_login_guard():
        path = request.path or "/"
        if path.startswith("/static/") or path in OPEN_PATHS:
            return None
        if request.endpoint in (app.config.get("LE_FOREIGN_ENDPOINTS") or {}):
            return None                                    # already redirected to the other site
        feature = registry.feature_for_path(path, registry.TOOLS)
        if feature and feature.is_public(path):
            return None                                    # e.g. the shared appointment link

        found = store.resolve(deps.users, session.get("device_token", ""))
        if not found:
            session.clear()
            if wants_json():
                return jsonify({"ok": False, "login": True, "message": "需要重新登录"}), 401
            return redirect(url_for("login", next=request.full_path.rstrip("?")))

        user = found["user"]
        session["user_id"] = str(user["_id"])
        session["username"] = user.get("username", "")
        session["role"] = user.get("role", "")
        g.tools_user, g.tools_session = user, found["session_id"]

        if feature and session["role"] not in feature.roles:
            return "forbidden", 403
        return None


def _register_login(app, deps, store: DeviceLogins, cfg: SiteConfig):
    note = f"在这台设备上登录后，{cfg.login_days} 天内不用再登录。不是自己的设备请用完点“登出”。"

    @app.get("/login")
    def login():
        return render_template("login.html", next=request.args.get("next", "/"), login_note=note)

    @app.post("/login")
    def login_post():
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()
        next_url = (request.form.get("next") or "/").strip()
        if not next_url.startswith("/") or next_url.startswith("//"):
            next_url = "/"
        user = deps.users.find_one({"username": username}) if username else None
        if not user or not check_password_hash(user.get("password_hash", ""), password):
            time.sleep(1)                                  # slows down password guessing
            flash("用户名或密码错误", "error")
            return redirect(url_for("login", next=next_url))
        if user.get("role") not in store.roles:
            flash("这个账号不能使用工具台", "error")
            return redirect(url_for("login", next=next_url))
        token = store.start(user, request.headers.get("User-Agent", ""), remote_ip())
        session.clear()
        session.permanent = True
        session.update(device_token=token, user_id=str(user["_id"]), username=user.get("username", ""),
                       role=user.get("role", ""))
        return redirect(next_url)

    def _logout():
        found = store.resolve(deps.users, session.get("device_token", ""))
        if found:
            store.revoke(found["session_id"], by=session.get("username", ""))
        session.clear()
        flash("已登出", "ok")
        return redirect(url_for("login"))

    app.add_url_rule("/logout", "logout", _logout, methods=["GET"])
    app.add_url_rule("/logout", "logout_post", _logout, methods=["POST"])

    @app.get("/")
    def tools_home():
        target = first_link_for(registry.TOOLS, session.get("role", ""), cfg)
        return redirect(target) if target else ("这个账号在工具台没有可用的功能。", 403)

    @app.get("/devices")
    def tools_devices():
        is_admin = session.get("role") == registry.ADMIN
        rows = store.active(None if is_admin else session.get("user_id"))
        response = make_response(render_template("tools_devices.html", rows=rows, is_admin=is_admin,
                                                 current=g.get("tools_session"), login_days=cfg.login_days))
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/devices/revoke")
    def tools_devices_revoke():
        wanted = request.form.get("id", "")
        is_admin = session.get("role") == registry.ADMIN
        for row in store.active(None if is_admin else session.get("user_id")):
            if row["full_id"] == wanted:
                store.revoke(wanted, by=session.get("username", ""))
                flash(f"已让 {row['username']} 的这台设备退出登录", "ok")
                break
        else:
            flash("没找到这个设备", "error")
        if wanted == g.get("tools_session"):
            session.clear()
            return redirect(url_for("login"))
        return redirect(url_for("tools_devices"))
