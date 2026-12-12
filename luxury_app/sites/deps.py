"""Everything a feature needs from the database, built once and shared by both sites.

Collections (MongoDB) — see ARCHITECTURE.md for what each holds:
  items                      the inventory (the source of truth)
  items_view                 a copy of items without cost/consignor fields, rebuilt daily; what Staff see
  users                      accounts and roles
  audit_logs                 who changed what
  notes                      随记
  management_commission_payments
  background_jobs            locks so background jobs never run twice at once
  items_view_maintenance_logs
  inventory_check_sessions   stock counts (盘查库存)
  appointments               client appointments
  inbox_*                    customer messages (see inbox.Collections / INBOX_DESIGN.md)
  device_sessions            tools-site logins, one per device (see device_login.py)
"""

import logging
from dataclasses import dataclass
from typing import Any

from .. import inbox as inbox_store
from ..collection_scope import RoleScopedItems
from ..indexes import ensure_indexes, ensure_item_indexes

log = logging.getLogger(__name__)


@dataclass
class Deps:
    db: Any
    items: Any                      # RoleScopedItems: Admin/Management -> items, Staff -> items_view
    real_items: Any                 # always the real items collection
    items_view: Any
    users: Any
    audit_logs: Any
    notes: Any
    management_payments: Any
    background_jobs: Any
    items_view_maintenance_logs: Any
    inventory_check_sessions: Any
    appointments: Any
    device_sessions: Any
    inbox: Any                      # inbox.Collections


def build_deps(db) -> Deps:
    d = Deps(
        db=db,
        items=None,
        real_items=db["items"],
        items_view=db["items_view"],
        users=db["users"],
        audit_logs=db["audit_logs"],
        notes=db["notes"],
        management_payments=db["management_commission_payments"],
        background_jobs=db["background_jobs"],
        items_view_maintenance_logs=db["items_view_maintenance_logs"],
        inventory_check_sessions=db["inventory_check_sessions"],
        appointments=db["appointments"],
        device_sessions=db["device_sessions"],
        inbox=inbox_store.Collections.from_db(db),
    )
    d.items = RoleScopedItems(d.real_items, d.items_view)
    ensure_indexes(d.real_items, d.users, d.audit_logs, d.notes, d.management_payments,
                   d.inventory_check_sessions)
    ensure_item_indexes(d.items_view)
    inbox_store.ensure_indexes(d.inbox)
    for collection, keys in ((d.items_view_maintenance_logs, [("started_at", -1)]),
                             (d.device_sessions, [("user_id", 1), ("site", 1)])):
        try:
            collection.create_index(keys)
        except Exception:  # noqa: BLE001 - helpful indexes never block startup
            log.exception("Failed to ensure an index on %s", getattr(collection, "name", "?"))
    return d


def start_background_jobs(d: Deps) -> None:
    """Background jobs run inside the web program (one process serves both sites).
    Two of them keep their results in memory for their pages (Shopify库存更新, URL重定向管理),
    so they must stay in the same process as the pages."""
    from ..appointments import start_scheduler as start_appointments
    from ..inbox_wa_web import start_watchdog as start_wa_capture_watchdog
    from ..items_view_maintenance import start_items_view_maintenance_scheduler
    from ..shopify_maintenance import start_shopify_maintenance_scheduler
    from ..shopify_stock_check import start_scheduler as start_shopify_stock_check
    from ..url_redirects import start_scheduler as start_url_redirects

    jobs = (
        ("Shopify maintenance (items)",
         lambda: start_shopify_maintenance_scheduler(d.real_items, job_locks=d.background_jobs,
                                                     audit_logs=d.audit_logs)),
        ("Shopify maintenance (items_view)",
         lambda: start_shopify_maintenance_scheduler(d.items_view, job_locks=d.background_jobs,
                                                     audit_logs=d.audit_logs)),
        ("Shopify stock check (every 2 h, in memory)", lambda: start_shopify_stock_check(d.real_items)),
        ("URL redirects (hourly, Shopify only)", lambda: start_url_redirects(d.real_items)),
        ("Appointment reminders (ntfy)", lambda: start_appointments(d.appointments)),
        ("items_view daily rebuild",
         lambda: start_items_view_maintenance_scheduler(d.real_items, d.items_view,
                                                        d.items_view_maintenance_logs, d.background_jobs)),
        ("WhatsApp capture watchdog (ntfy)", lambda: start_wa_capture_watchdog(d.inbox)),
    )
    for name, start in jobs:
        try:
            start()
        except Exception as exc:  # noqa: BLE001 - one failing job never stops the site
            log.error("Failed to start background job %s: %s", name, exc, exc_info=True)
