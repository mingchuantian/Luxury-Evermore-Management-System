import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask

from db import get_db

from .auth import require_login
from .collection_scope import RoleScopedItems
from .indexes import ensure_indexes, ensure_item_indexes
from .items_view_maintenance import start_items_view_maintenance_scheduler
from .security import init_csrf
from .routes import register_all
from .shopify_maintenance import start_shopify_maintenance_scheduler
from .shopify_stock_check import start_scheduler as start_shopify_stock_check_scheduler
from .url_redirects import start_scheduler as start_url_redirect_scheduler
from .appointments import start_scheduler as start_appointment_scheduler
from .routes.appointments import register as register_appointments
from .routes.inbox import register as register_inbox
from . import inbox as inbox_store


def create_app():
    # Ensure templates are loaded from project-root /templates (not luxury_app/templates)
    project_root = Path(__file__).absolute().parents[1]
    template_dir = project_root / "templates"
    app = Flask(__name__, template_folder=str(template_dir))
    secret_key = (os.getenv("FLASK_SECRET") or "").strip()
    if len(secret_key) < 32:
        raise RuntimeError(
            "FLASK_SECRET must be set to a random value of at least 32 characters."
        )
    app.secret_key = secret_key
    app.url_map.strict_slashes = False

    # 20 minutes idle logout
    app.permanent_session_lifetime = timedelta(minutes=20)

    init_csrf(app)

    @app.template_filter("dt8")
    def dt8(value):
        """
        Display datetime as UTC+8 (Shanghai). Supports:
        - aware/naive datetime (assumes naive is UTC)
        - ISO string
        - other types (returned as-is)
        """
        if value is None or value == "":
            return ""
        dt = None
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, str):
            try:
                dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except Exception:
                return value
        else:
            return value

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt8_tz = timezone(timedelta(hours=8))
        return dt.astimezone(dt8_tz).strftime("%Y-%m-%d %H:%M:%S")

    db = get_db()
    items = db["items"]
    items_view = db["items_view"]
    users = db["users"]
    audit_logs = db["audit_logs"]
    notes = db["notes"]
    management_commission_payments = db["management_commission_payments"]
    background_jobs = db["background_jobs"]
    items_view_maintenance_logs = db["items_view_maintenance_logs"]
    inventory_check_sessions = db["inventory_check_sessions"]
    appointments = db["appointments"]
    ensure_indexes(
        items,
        users,
        audit_logs,
        notes,
        management_commission_payments,
        inventory_check_sessions,
    )
    ensure_item_indexes(items_view)
    try:
        items_view_maintenance_logs.create_index([("started_at", -1)])
    except Exception:
        # Logging indexes are helpful but never important enough to block startup.
        import logging
        logging.getLogger(__name__).exception(
            "Failed to ensure items_view maintenance log index."
        )

    role_scoped_items = RoleScopedItems(items, items_view)
    register_all(
        app,
        role_scoped_items,
        users,
        audit_logs,
        notes,
        management_items=items,
        management_payments=management_commission_payments,
        maintenance_items=items,
        maintenance_items_view=items_view,
        maintenance_logs=items_view_maintenance_logs,
        background_jobs=background_jobs,
        inventory_check_sessions=inventory_check_sessions,
    )

    register_appointments(app, appointments)

    # Customer messages (Instagram now, WhatsApp later): raw events + parsed messages.
    inbox_colls = inbox_store.Collections.from_db(db)
    inbox_store.ensure_indexes(inbox_colls)
    register_inbox(app, inbox_colls)
    # 客服工作台 (/inbox): conversations and messages, with its own 30-day device login.
    from .routes.inbox_desk import register as register_inbox_desk
    register_inbox_desk(app, inbox_colls, users)
    # WhatsApp Web capture computers: alert (ntfy) when one goes quiet or needs a person.
    try:
        from .inbox_wa_web import start_watchdog as start_wa_capture_watchdog
        start_wa_capture_watchdog(inbox_colls)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Failed to start WhatsApp capture watchdog: {e}", exc_info=True)

    # Must login to browse & operate
    require_login(app, users, idle_minutes=20)

    # 启动 Shopify 维护任务（后台线程，不阻塞 Flask）
    try:
        start_shopify_maintenance_scheduler(
            items,
            job_locks=background_jobs,
            audit_logs=audit_logs,
        )
        start_shopify_maintenance_scheduler(
            items_view,
            job_locks=background_jobs,
            audit_logs=audit_logs,
        )
    except Exception as e:
        # 如果启动失败，记录错误但不影响 Flask 应用启动
        import logging
        logging.getLogger(__name__).error(f"Failed to start Shopify maintenance scheduler: {e}", exc_info=True)

    # Shopify库存更新: every 2 hours, read-only scan kept in memory (no DB writes).
    try:
        start_shopify_stock_check_scheduler(items)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(
            f"Failed to start Shopify stock check scheduler: {e}", exc_info=True
        )

    # URL重定向管理: hourly check + fix of “/SKU” redirects (Shopify only, no DB writes).
    try:
        start_url_redirect_scheduler(items)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(
            f"Failed to start URL redirect manager: {e}", exc_info=True
        )

    # Appointments: reminders and the nightly summary (ntfy), checked every minute.
    try:
        start_appointment_scheduler(appointments)
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(
            f"Failed to start appointment reminders: {e}", exc_info=True
        )

    # Daily items_view maintenance is independently isolated from Flask and Shopify.
    try:
        start_items_view_maintenance_scheduler(
            items,
            items_view,
            items_view_maintenance_logs,
            background_jobs,
        )
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(
            f"Failed to start items_view maintenance scheduler: {e}",
            exc_info=True,
        )

    return app


