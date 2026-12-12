"""The two sites (core bagradar.com / tools tools.bagradar.com) and the feature list.

These tests also keep sites/registry.py honest: every URL of the program must belong to exactly
one feature there, so a new page cannot be added without saying which site and roles it is for.
"""

import os
import re
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import mongomock
from werkzeug.security import generate_password_hash

from luxury_app.app_factory import create_app
from luxury_app.device_login import utc_now
from luxury_app.sites import registry
from luxury_app.sites.common import SiteConfig

CORE = "https://bagradar.com"
TOOLS = "https://tools.bagradar.com"
SECRET = "x" * 40
TEMPLATES = Path(__file__).resolve().parents[1] / "templates"

# Paths that are infrastructure, not features.
INFRA = {"/login", "/logout", "/setup", "/devices", "/devices/revoke", "/static/<path:filename>"}


def make_app(split=True):
    db = mongomock.MongoClient().db
    for name, role in (("boss", "Admin"), ("staff", "Staff"), ("mgmt", "Management")):
        db.users.insert_one({"username": name, "role": role, "password_hash": generate_password_hash("pw")})
    cfg = SiteConfig(core_url=CORE, tools_url=TOOLS) if split else SiteConfig()
    with patch.dict(os.environ, {"FLASK_SECRET": SECRET}):
        app = create_app(start_jobs=False, db=db, cfg=cfg)
    app.config["TESTING"] = True
    if app.le_tools_app is not None:
        app.le_tools_app.config["TESTING"] = True
    return app, db


def csrf_of(html):
    return re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)


def tools_login(client, username, password="pw", next_url="/"):
    page = client.get("/login", base_url=TOOLS)
    return client.post("/login", base_url=TOOLS, data={
        "username": username, "password": password, "next": next_url, "_csrf": csrf_of(page.get_data(as_text=True))})


class SingleSiteTests(unittest.TestCase):
    """No TOOLS_URL: everything on bagradar.com, menus exactly as before the split."""

    def test_menus_match_the_old_hand_written_ones(self):
        hrefs = lambda role: [l["title"] for l in registry.nav_links(registry.CORE, role, split=False)]
        self.assertEqual(hrefs("Admin"), [
            "仪表盘", "库存列表", "批量换首图背景", "QR查链接", "扫码拍照", "批量上身图", "盘查库存", "批量图传Shopify",
            "Instagram 上新", "生成 Telegram 图", "客人预约", "客服工作台", "客服消息接入", "Shopify库存更新",
            "URL重定向管理", "新增收货", "新增寄卖", "数据分析", "Claude新增分析", "操作历史", "随记",
            "Management付款", "账号管理"])
        self.assertEqual(hrefs("Staff"), [
            "仪表盘", "库存列表", "QR查链接", "扫码拍照", "批量上身图", "批量图传Shopify", "Instagram 上新",
            "生成 Telegram 图", "新增收货", "新增寄卖"])
        self.assertEqual(hrefs("Management"), [
            "Dashboard", "Items", "QR Lookup", "Scan & Shoot", "Batch On-body Photos", "Bulk Upload to Shopify",
            "Instagram Listing", "Add Buy-In", "Add Consignment"])

    def test_core_serves_every_feature_and_no_redirects(self):
        app, _ = make_app(split=False)
        rules = {r.rule for r in app.url_map.iter_rules()}
        for path in ("/qr-check", "/inbox", "/appointments", "/items", "/inbox/setup", "/meta/webhook"):
            self.assertIn(path, rules)
        self.assertEqual(app.config["LE_FOREIGN_ENDPOINTS"], {})
        self.assertIsNone(app.le_tools_app)


class SplitTests(unittest.TestCase):
    def setUp(self):
        self.app, self.db = make_app()
        self.tools = self.app.le_tools_app
        self.client = self.app.test_client()

    # ------------------------------------------------------------- routing between sites
    def test_tools_paths_on_core_go_to_tools_even_before_login(self):
        r = self.client.get("/qr-check?sku=ABC1234", base_url=CORE)
        self.assertEqual((r.status_code, r.headers["Location"]), (308, TOOLS + "/qr-check?sku=ABC1234"))
        r = self.client.post("/schedule/tok123/save", base_url=CORE, data={"a": "1"})
        self.assertEqual((r.status_code, r.headers["Location"]), (308, TOOLS + "/schedule/tok123/save"))
        self.assertEqual(self.client.get("/inbox", base_url=CORE).headers["Location"], TOOLS + "/inbox")

    def test_core_paths_on_tools_go_to_core(self):
        r = self.client.get("/items/ABC1234", base_url=TOOLS)
        self.assertEqual((r.status_code, r.headers["Location"]), (308, CORE + "/items/ABC1234"))

    def test_message_setup_webhook_and_extension_stay_on_core(self):
        foreign = self.app.config["LE_FOREIGN_ENDPOINTS"]
        for path in ("/inbox/setup", "/inbox/capture/wa-web", "/meta/webhook", "/shopify-stock"):
            endpoint = next(r.endpoint for r in self.app.url_map.iter_rules() if r.rule == path)
            self.assertNotIn(endpoint, foreign, path)
        self.assertIn("/login", self.client.get("/inbox/setup", base_url=CORE).headers["Location"])

    def test_no_redirect_loop_when_nginx_hides_the_domain(self):
        r = self.client.get("/qr-check", base_url="http://127.0.0.1:5001")
        self.assertEqual(r.status_code, 421)

    # ------------------------------------------------------------- tools login
    def test_login_lasts_on_this_device_and_pages_open(self):
        self.assertIn("/login", self.client.get("/qr-check", base_url=TOOLS).headers["Location"])
        r = tools_login(self.client, "boss", next_url="/qr-check")
        self.assertEqual((r.status_code, r.headers["Location"]), (302, "/qr-check"))
        self.assertEqual(self.client.get("/qr-check", base_url=TOOLS).status_code, 200)
        page = self.client.get("/devices", base_url=TOOLS).get_data(as_text=True)
        self.assertIn("（这台）", page)
        cookie = self.client.get_cookie("le_tools", domain="tools.bagradar.com")
        self.assertIsNotNone(cookie)
        session = self.db.device_sessions.find_one({})
        self.assertEqual(session["expires_at"] - session["created_at"], timedelta(days=3))
        # the core site does not accept it: separate login
        self.assertIn("/login", self.client.get("/items", base_url=CORE).headers["Location"])

    def test_login_ends_when_it_expires_or_is_revoked_or_the_role_changes(self):
        tools_login(self.client, "boss")
        self.db.device_sessions.update_many({}, {"$set": {"expires_at": utc_now() - timedelta(seconds=1)}})
        self.assertIn("/login", self.client.get("/qr-check", base_url=TOOLS).headers["Location"])

        tools_login(self.client, "boss")
        self.assertEqual(self.client.get("/appointments", base_url=TOOLS).status_code, 200)
        self.db.users.update_one({"username": "boss"}, {"$set": {"role": "Staff"}})
        self.assertEqual(self.client.get("/appointments", base_url=TOOLS).status_code, 403)
        self.db.users.update_one({"username": "boss"}, {"$set": {"role": "Admin"}})

        page = self.client.get("/devices", base_url=TOOLS).get_data(as_text=True)
        current = self.db.device_sessions.find_one({"revoked_at": None, "expires_at": {"$gt": utc_now()}})["_id"]
        r = self.client.post("/devices/revoke", base_url=TOOLS, data={"id": current, "_csrf": csrf_of(page)})
        self.assertIn("/login", r.headers["Location"])
        self.assertIn("/login", self.client.get("/qr-check", base_url=TOOLS).headers["Location"])

    def test_each_role_keeps_exactly_its_old_tools(self):
        expected = {
            "staff": {"/qr-check": 200, "/telegram-images": 200, "/appointments": 403, "/inbox": 403,
                      "/inventory-check": 403, "/url-redirects": 403},
            "mgmt": {"/qr-check": 200, "/ig-images": 200, "/telegram-images": 403, "/appointments": 403},
        }
        for user, pages in expected.items():
            client = self.app.test_client()
            tools_login(client, user)
            for path, status in pages.items():
                self.assertEqual(client.get(path, base_url=TOOLS).status_code, status, (user, path))

    def test_tools_home_opens_the_first_tool_of_the_role(self):
        tools_login(self.client, "boss")
        self.assertEqual(self.client.get("/", base_url=TOOLS).headers["Location"], "/photo-backgrounds")
        staff = self.app.test_client()
        tools_login(staff, "staff")
        self.assertEqual(staff.get("/", base_url=TOOLS).headers["Location"], "/qr-check")
        self.assertEqual(staff.get("/photo-backgrounds", base_url=TOOLS).status_code, 403)

    def test_wrong_password_and_menus(self):
        r = tools_login(self.client, "boss", password="nope")
        self.assertIn("/login", r.headers["Location"])
        tools_login(self.client, "mgmt")
        page = self.client.get("/qr-check", base_url=TOOLS).get_data(as_text=True)
        self.assertIn('href="/qr-check">QR Lookup</a>', page)
        self.assertNotIn("生成 Telegram 图", page)
        self.assertIn(CORE + "/", page)                   # "Back office ↗" link to the core site

    # ------------------------------------------------------------- the desk on the tools site
    def test_desk_uses_the_tools_login(self):
        self.assertEqual(self.client.get("/inbox/w/api/conversations", base_url=TOOLS).status_code, 401)
        tools_login(self.client, "boss")
        self.assertEqual(self.client.get("/inbox", base_url=TOOLS).status_code, 200)
        self.assertEqual(self.client.get("/inbox/w/api/conversations", base_url=TOOLS).get_json()["ok"], True)
        r = self.client.get("/inbox/w/login", base_url=TOOLS)
        self.assertEqual(r.headers["Location"], "/login?next=/inbox")
        devices = self.client.get("/inbox/w/devices", base_url=TOOLS).get_json()["devices"]
        self.assertEqual([d["current"] for d in devices], [True])

    # ------------------------------------------------------------- the feature list stays true
    def test_every_url_belongs_to_exactly_one_feature_on_its_own_site(self):
        for site, app in ((registry.CORE, self.app), (registry.TOOLS, self.tools)):
            foreign = app.config["LE_FOREIGN_ENDPOINTS"]
            for rule in app.url_map.iter_rules():
                if rule.endpoint in foreign or rule.rule in INFRA or (site == registry.TOOLS and rule.rule == "/"):
                    continue
                path = re.sub(r"<[^>]+>", "x", rule.rule)
                owners = [f.key for f in registry.FEATURES if f.owns(path)]
                self.assertEqual(len(owners), 1, f"{rule.rule} is owned by {owners or 'no feature'} "
                                                 f"— add it to a Feature's paths in sites/registry.py")
                self.assertEqual(registry.feature_for_path(path).site, site, rule.rule)

    def test_every_menu_link_and_url_for_in_templates_resolves_on_both_sites(self):
        endpoints = set()
        for template in TEMPLATES.rglob("*.html"):
            endpoints |= set(re.findall(r"url_for\(\s*['\"]([a-zA-Z0-9_]+)['\"]", template.read_text("utf-8")))
        for app in (self.app, self.tools):
            missing = sorted(e for e in endpoints if e not in app.view_functions
                             and e not in app.config.get("LE_ELSEWHERE_ENDPOINTS", ()))
            self.assertEqual(missing, [], app.config["LE_SITE"])
        with self.tools.test_request_context("/", base_url=TOOLS):
            from flask import url_for
            self.assertEqual(url_for("index"), CORE + "/")            # core's "/" from a tools page
            self.assertEqual(url_for("item_detail", item_key="ABC1234"), "/items/ABC1234")   # redirects
        for f in registry.FEATURES:
            for link in f.links:
                site_app = self.app if f.site == registry.CORE else self.tools
                adapter = site_app.url_map.bind("x")
                self.assertTrue(adapter.test(link.href, method="GET"), link.href)
