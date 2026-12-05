"""Appointments: the shared schedule behind a secret link, plus its Admin page.

/schedule/<token>…  — no login; the long random token in the link is the key.
/appointments       — Admin: show / copy / replace the link, send a test notification.
"""

import logging

from flask import abort, jsonify, redirect, render_template, request, url_for

from .. import appointments as ap
from ..auth import ROLE_ADMIN, require_roles

logger = logging.getLogger(__name__)


def register(app, appointments):

    def _check(token):
        if not ap.token_ok(appointments, token):
            abort(404)

    def _private(response):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    def _error(message, status=400):
        return _private(jsonify({"ok": False, "message": message})), status

    # ------------------------------------------------------------ shared page
    @app.get("/schedule/<token>")
    def schedule_page(token):
        _check(token)
        response = app.make_response(render_template("schedule.html", token=token, hosts=ap.HOSTS))
        return _private(response)

    @app.get("/schedule/<token>/list")
    def schedule_list(token):
        _check(token)
        past = request.args.get("past") == "1"
        return _private(jsonify({"ok": True, "items": ap.list_appointments(appointments, past=past)}))

    @app.post("/schedule/<token>/save")
    def schedule_save(token):
        _check(token)
        payload = request.get_json(silent=True) or {}
        try:
            if payload.get("id"):
                item = ap.update(appointments, str(payload["id"]), payload)
            else:
                item = ap.create(appointments, payload)
        except ap.AppointmentError as exc:
            return _error(str(exc))
        return _private(jsonify({"ok": True, "item": item}))

    @app.post("/schedule/<token>/delete")
    def schedule_delete(token):
        _check(token)
        payload = request.get_json(silent=True) or {}
        try:
            ap.delete(appointments, str(payload.get("id") or ""), by=ap.by_of(payload))
        except ap.AppointmentError as exc:
            return _error(str(exc))
        return _private(jsonify({"ok": True}))

    # ------------------------------------------------------------ Admin page
    @app.get("/appointments")
    @require_roles(ROLE_ADMIN)
    def appointments_admin():
        token = ap.get_token(appointments)
        link = url_for("schedule_page", token=token, _external=True)
        if link.startswith("http://") and request.headers.get("X-Forwarded-Proto") == "https":
            link = "https://" + link[len("http://"):]
        return render_template("appointments_admin.html", link=link, ntfy_ready=bool(ap.ntfy_url()))

    @app.post("/appointments/new-link")
    @require_roles(ROLE_ADMIN)
    def appointments_new_link():
        ap.new_token(appointments)
        logger.warning("Appointment link replaced")
        return redirect(url_for("appointments_admin"))

    @app.post("/appointments/test-notification")
    @require_roles(ROLE_ADMIN)
    def appointments_test_notification():
        if not ap.ntfy_url():
            return jsonify({"ok": False, "message": "服务器 .env 里还没有设置 APPOINTMENT_NTFY_URL"}), 400
        ap.notify("Test notification", "Appointments notifications are working. 👍", tags="white_check_mark", sync=True)
        return jsonify({"ok": True})
