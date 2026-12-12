"""The feature list: every feature of Bag Radar, which site it lives on, who may use it.

This file is the map of the system. When you add, move or retire a feature, change it here
(and only wiring here): the menus, the role checks on the tools site and the cross-site
redirects are all derived from this list.

Two sites, one program, one database (see ARCHITECTURE.md):

  core   bagradar.com         inventory, sales, money, analytics, accounts, settings.
                              20-minute idle logout.
  tools  tools.bagradar.com   day-to-day product work: photos, uploads, listings, stock counts,
                              appointments, the customer-message desk.
                              One login per device, valid for TOOLS_LOGIN_DAYS (default 3).

When TOOLS_URL is not set, everything is served by the core site exactly as before
(single-site mode) — that is also what the tests use unless they say otherwise.

A feature = route module(s) in luxury_app/routes/ + page templates + its business logic module(s),
plus one Feature(...) entry below. Each entry says:

  key          short stable id (used in code/tests, never shown)
  site         "core" or "tools"
  roles        who may use it (Admin / Staff / Management). On the tools site this is enforced
               for every URL in `paths`; the routes keep their own checks too.
  links        menu entries (title, href, order, roles, English title for Management)
  paths        URL paths the feature owns: "/x" = /x and everything under /x/, "=/x" = exactly /x
  public_paths paths reachable without logging in (they check their own secret / signature)
  register     function(app, deps) that adds the feature's routes to a Flask app
  modules      where the code lives
  about        one or two sentences for the next maintainer
"""

from dataclasses import dataclass, field
from typing import Callable, Optional, Tuple

ADMIN, STAFF, MANAGEMENT = "Admin", "Staff", "Management"
ALL = (ADMIN, STAFF, MANAGEMENT)

CORE, TOOLS = "core", "tools"


@dataclass(frozen=True)
class NavLink:
    title: str
    href: str
    order: int                                  # position in the menu (smaller = further left)
    roles: Optional[Tuple[str, ...]] = None     # None = the feature's roles
    title_en: str = ""                          # shown to Management (their pages are in English)
    badge: str = ""                             # a live counter next to the title (see layout.html)


@dataclass(frozen=True)
class Feature:
    key: str
    site: str
    roles: Tuple[str, ...]
    about: str
    register: Optional[Callable] = None
    links: Tuple[NavLink, ...] = ()
    paths: Tuple[str, ...] = ()
    public_paths: Tuple[str, ...] = ()
    modules: Tuple[str, ...] = ()

    def owns(self, path: str) -> bool:
        return any(path_matches(p, path) for p in self.paths)

    def is_public(self, path: str) -> bool:
        return any(path_matches(p, path) for p in self.public_paths)


def path_matches(pattern: str, path: str) -> bool:
    if pattern.startswith("="):
        return path == pattern[1:]
    if pattern.endswith("/"):
        return path.startswith(pattern)
    return path == pattern or path.startswith(pattern + "/")


# --------------------------------------------------------------------------- wiring
# Each function adds one feature's routes. `deps` is sites.deps.Deps (all collections).
# Imports are inside the functions so this file can be read without loading the whole app.

def _dashboard(app, d):
    from ..routes.dashboard import register
    register(app, d.items, maintenance_items=d.real_items, maintenance_items_view=d.items_view,
             maintenance_logs=d.items_view_maintenance_logs, background_jobs=d.background_jobs)


def _items(app, d):
    from ..routes.items import register
    register(app, d.items, audit_logs=d.audit_logs, inventory_check_sessions=d.inventory_check_sessions)


def _sales(app, d):
    from ..routes.sales import register
    register(app, d.items, audit_logs=d.audit_logs)


def _management(app, d):
    from ..routes.management import register
    register(app, d.real_items, audit_logs=d.audit_logs, users=d.users,
             management_payments=d.management_payments,
             inventory_check_sessions=d.inventory_check_sessions)


def _analytics(app, d):
    from ..routes.analytics import register
    register(app, d.items)


def _claude_analytics(app, d):
    from ..routes.claude_analytics import register
    register(app, d.real_items)            # read-only, always the real items


def _audit(app, d):
    from ..routes.audit import register
    register(app, d.audit_logs)


def _notes(app, d):
    from ..routes.notes import register
    register(app, d.notes)


def _users(app, d):
    from ..routes.users import register
    register(app, d.users)


def _shopify_stock(app, d):
    from ..routes.shopify_stock_check import register
    register(app, d.real_items, audit_logs=d.audit_logs)


def _inbox_setup(app, d):
    from ..routes.inbox import register
    register(app, d.inbox)


def _qr_check(app, d):
    from ..routes.qr_check import register
    register(app, d.items)


def _media(app, d):
    from ..routes.media import register
    register(app, d.items, management_items=d.real_items)


def _inventory_check(app, d):
    from ..routes.inventory_check import register
    register(app, d.items, d.inventory_check_sessions)


def _shopify_files(app, d):
    from ..routes.shopify_files import register
    register(app, d.items)


def _photo_backgrounds(app, d):
    from ..routes.photo_backgrounds import register
    register(app, d.real_items)            # only reads each SKU's status


def _ig_images(app, d):
    from ..routes.ig_images import register
    register(app)


def _telegram_images(app, d):
    from ..routes.telegram_images import register
    register(app)


def _appointments(app, d):
    from ..routes.appointments import register
    register(app, d.appointments)


def _inbox_desk(app, d):
    from ..routes.inbox_desk import register
    register(app, d.inbox, d.users, auth=getattr(app, "le_desk_auth", None))


def _url_redirects(app, d):
    from ..routes.url_redirects import register
    register(app, d.real_items)            # reads the real SKUs, changes only Shopify redirects


# --------------------------------------------------------------------------- the list

FEATURES: Tuple[Feature, ...] = (
    # ------------------------------------------------------------------ core site
    Feature(
        key="dashboard", site=CORE, roles=(ADMIN, STAFF), register=_dashboard,
        links=(NavLink("仪表盘", "/", 10),),
        paths=("=/", "/admin/database-backup", "/admin/items-view-maintenance"),
        modules=("routes/dashboard.py", "items_view_maintenance.py", "templates/index.html"),
        about="Overview counts and alerts; database backup download; the daily items_view rebuild."),
    Feature(
        key="items", site=CORE, roles=(ADMIN, STAFF), register=_items,
        links=(NavLink("库存列表", "/items", 20),
               NavLink("新增收货", "/items/new/buyin", 200),
               NavLink("新增寄卖", "/items/new/consignment", 210)),
        paths=("/items",),
        modules=("routes/items.py", "item_creation.py", "inventory_scan_history.py", "receipt_template/",
                 "consignment_receipt_template/", "purchase_agreement_template/", "templates/items.html",
                 "templates/item_detail.html", "templates/item_new.html"),
        about="The inventory: list, detail, status changes (arrival, repair, sale), agreements and receipts. "
              "Staff work on items_view (no cost/consignor fields) through collection_scope.RoleScopedItems."),
    Feature(
        key="sales", site=CORE, roles=(ADMIN, STAFF), register=_sales,
        paths=("/sales",),
        modules=("routes/sales.py", "templates/sale_new.html"),
        about="Recording a sale (also zeroes the Shopify stock of the SKU)."),
    Feature(
        key="management_partner", site=CORE, roles=(MANAGEMENT, ADMIN), register=_management,
        links=(NavLink("Dashboard", "/management", 10, roles=(MANAGEMENT,), title_en="Dashboard"),
               NavLink("Items", "/management/items", 20, roles=(MANAGEMENT,), title_en="Items"),
               NavLink("Add Buy-In", "/management/items/new/buyin", 200, roles=(MANAGEMENT,), title_en="Add Buy-In"),
               NavLink("Add Consignment", "/management/items/new/consignment", 210, roles=(MANAGEMENT,),
                       title_en="Add Consignment"),
               NavLink("Management付款", "/admin/management-payments", 340, roles=(ADMIN,))),
        paths=("/management", "/admin/management-payments"),
        modules=("routes/management.py", "routes/sales.py", "templates/management/",
                 "templates/admin/management_payments.html"),
        about="The separate English interface for the Management partner (only their own items), "
              "and the Admin page for Management commission payments."),
    Feature(
        key="analytics", site=CORE, roles=(ADMIN,), register=_analytics,
        links=(NavLink("数据分析", "/analytics", 300),), paths=("/analytics",),
        modules=("routes/analytics.py", "templates/analytics.html"),
        about="Sales and stock figures."),
    Feature(
        key="claude_analytics", site=CORE, roles=(ADMIN,), register=_claude_analytics,
        links=(NavLink("Claude新增分析", "/claude-analytics", 310),), paths=("/claude-analytics",),
        modules=("routes/claude_analytics.py", "claude_analytics.py", "templates/claude_analytics.html"),
        about="Extra analyses. Must only ever READ the database."),
    Feature(
        key="shopify_stock", site=CORE, roles=(ADMIN,), register=_shopify_stock,
        links=(NavLink("Shopify库存更新", "/shopify-stock", 130, badge="shopify_stock"),),
        paths=("/shopify-stock",),
        modules=("routes/shopify_stock_check.py", "shopify_stock_check.py", "shopify_inventory.py",
                 "templates/shopify_stock_check.html"),
        about="Every 2 hours compares Shopify stock with the inventory (result kept in memory, not in the "
              "database) and offers fixes; the red count in the menu comes from here."),
    Feature(
        key="inbox_setup", site=CORE, roles=(ADMIN,), register=_inbox_setup,
        links=(NavLink("客服消息接入", "/inbox/setup", 120),),
        paths=("/inbox/setup", "/inbox/capture", "/meta/webhook"),
        public_paths=("/inbox/capture", "/meta/webhook"),
        modules=("routes/inbox.py", "inbox.py", "inbox_wa_web.py", "templates/inbox_setup.html",
                 "browser_extensions/wa-web-capture/", "INBOX_DESIGN.md"),
        about="Connecting customer messages: Meta webhook (Instagram), the WhatsApp Web recorder extension's "
              "upload endpoint and its watchdog, imports and the wipe button. Kept on the core site on purpose."),
    Feature(
        key="audit", site=CORE, roles=(ADMIN,), register=_audit,
        links=(NavLink("操作历史", "/audit", 320),), paths=("/audit",),
        modules=("routes/audit.py", "audit.py", "templates/audit.html"),
        about="Who changed what."),
    Feature(
        key="notes", site=CORE, roles=(ADMIN,), register=_notes,
        links=(NavLink("随记", "/notes", 330),), paths=("/notes",),
        modules=("routes/notes.py", "templates/notes.html"),
        about="Free-form notes."),
    Feature(
        key="users", site=CORE, roles=(ADMIN,), register=_users,
        links=(NavLink("账号管理", "/users", 350),), paths=("/users",),
        modules=("routes/users.py", "templates/users.html", "templates/user_new.html"),
        about="Accounts and roles."),

    # ------------------------------------------------------------------ tools site
    Feature(
        key="qr_check", site=TOOLS, roles=ALL, register=_qr_check,
        links=(NavLink("QR查链接", "/qr-check", 30, title_en="QR Lookup"),), paths=("/qr-check",),
        modules=("routes/qr_check.py", "templates/qr_check.html"),
        about="Scan a bag's QR tag and see its Shopify link / status."),
    Feature(
        key="media", site=TOOLS, roles=ALL, register=_media,
        links=(NavLink("扫码拍照", "/media", 40, title_en="Scan & Shoot"),
               NavLink("批量上身图", "/media/batch-model", 50, title_en="Batch On-body Photos")),
        paths=("/media",),
        modules=("routes/media.py", "media_store.py", "model_photos.py", "templates/media_*.html",
                 "templates/_media_manager.html", "MEDIA_OSS_SETUP.md"),
        about="Photos and videos per SKU in Alibaba Cloud OSS; batch on-body photos pushed to Shopify. "
              "Management only sees its own items."),
    Feature(
        key="inventory_check", site=TOOLS, roles=(ADMIN,), register=_inventory_check,
        links=(NavLink("盘查库存", "/inventory-check", 60),), paths=("/inventory-check",),
        modules=("routes/inventory_check.py", "templates/inventory_check_*.html", "templates/_scanned_in_both.html"),
        about="Stock counts by scanning tags in the store / back room, with history and comparison."),
    Feature(
        key="shopify_files", site=TOOLS, roles=ALL, register=_shopify_files,
        links=(NavLink("批量图传Shopify", "/shopify/files/bulk-upload", 70, title_en="Bulk Upload to Shopify"),),
        paths=("/shopify/files",),
        modules=("routes/shopify_files.py", "shopify_files.py", "shopify_listings.py",
                 "templates/shopify_files_bulk_upload.html"),
        about="Upload many images to Shopify Files at once, in order. Optional: each bag's photos followed by its "
              "QR tag photo create a draft product per bag (title and SKU = the SKU, stock tracked, 1 available)."),
    Feature(
        key="photo_backgrounds", site=TOOLS, roles=(ADMIN,), register=_photo_backgrounds,
        # order 25: first on the tools site, so opening tools.bagradar.com lands here (not on a camera page)
        links=(NavLink("批量换首图背景", "/photo-backgrounds", 25),), paths=("/photo-backgrounds",),
        modules=("routes/photo_backgrounds.py", "photo_backgrounds.py", "templates/photo_backgrounds.html"),
        about="Lists website products (status, stock, system status, photos) and downloads their photos as the "
              "original uploaded files — to redo old or white first-photo backgrounds on a computer. "
              "Streams from Shopify; stores nothing."),
    Feature(
        key="ig_images", site=TOOLS, roles=ALL, register=_ig_images,
        links=(NavLink("Instagram 上新", "/ig-images", 80, title_en="Instagram Listing"),), paths=("/ig-images",),
        modules=("routes/ig_images.py", "ig_images.py", "templates/ig_images.html"),
        about="Build Instagram listing images from a product's Shopify photos."),
    Feature(
        key="telegram_images", site=TOOLS, roles=(ADMIN, STAFF), register=_telegram_images,
        links=(NavLink("生成 Telegram 图", "/telegram-images", 90),), paths=("/telegram-images",),
        modules=("routes/telegram_images.py", "telegram_images.py", "templates/telegram_images.html"),
        about="Images for the Telegram channel."),
    Feature(
        key="appointments", site=TOOLS, roles=(ADMIN,), register=_appointments,
        links=(NavLink("客人预约", "/appointments", 100),),
        paths=("/appointments", "/schedule/"), public_paths=("/schedule/",),
        modules=("routes/appointments.py", "appointments.py", "local_files.py",
                 "templates/appointments_admin.html", "templates/schedule.html"),
        about="Client appointments: a shared schedule page behind a secret link (no login), ntfy reminders; "
              "photos are stored on the server (data/appointments/)."),
    Feature(
        key="inbox_desk", site=TOOLS, roles=(ADMIN,), register=_inbox_desk,
        links=(NavLink("客服工作台", "/inbox", 110),), paths=("=/inbox", "/inbox/w/"),
        modules=("routes/inbox_desk.py", "inbox_desk.py", "inbox_ai.py", "templates/inbox_desk.html"),
        about="The customer-message desk: conversations from Instagram/WhatsApp and AI reply drafts (English) "
              "to copy. Only reads messages; never sends."),
    Feature(
        key="url_redirects", site=TOOLS, roles=(ADMIN,), register=_url_redirects,
        links=(NavLink("URL重定向管理", "/url-redirects", 140),), paths=("/url-redirects",),
        modules=("routes/url_redirects.py", "url_redirects.py", "templates/url_redirects.html"),
        about="Keeps luxuryevermore.com/{SKU} redirects pointing at the right product (hourly, Shopify only)."),
)

SITE_TITLES = {CORE: "库存管理 MVP", TOOLS: "工具台 · Bag Radar"}
SWITCH_LINKS = {CORE: ("核心系统", "Back office"), TOOLS: ("工具台", "Tools")}


def features(site: Optional[str] = None, split: bool = True) -> Tuple[Feature, ...]:
    """The features a site serves. Without the split (no TOOLS_URL) the core site serves all."""
    if site is None:
        return FEATURES
    if not split:
        return FEATURES if site == CORE else ()
    return tuple(f for f in FEATURES if f.site == site)


def feature_for_path(path: str, site: Optional[str] = None) -> Optional[Feature]:
    for f in FEATURES:
        if (site is None or f.site == site) and f.owns(path):
            return f
    return None


def nav_links(site: str, role: str, split: bool = True):
    """Menu entries for a role on a site, in order: list of dicts (title, href, badge)."""
    out = []
    for f in features(site, split):
        for link in f.links:
            allowed = link.roles if link.roles is not None else f.roles
            if role not in allowed:
                continue
            title = link.title_en if (role == MANAGEMENT and link.title_en) else link.title
            out.append({"title": title, "href": link.href, "badge": link.badge, "order": link.order,
                        "feature": f.key})
    out.sort(key=lambda x: x["order"])
    return out


def site_roles(site: str):
    """Roles that can use at least one feature of a site (= may log in to it)."""
    return tuple(r for r in ALL if any(r in f.roles for f in features(site)))

