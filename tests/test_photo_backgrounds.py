"""批量换首图背景: listing, original-file downloads, zip layout."""

import csv
import io
import os
import unittest
import zipfile
from unittest.mock import patch

import mongomock
from flask import Flask

from luxury_app import photo_backgrounds as pb
from luxury_app.routes.photo_backgrounds import register

PNG = b"\x89PNG\r\n\x1a\n" + b"orig-png" * 100
JPG = b"\xff\xd8\xff" + b"orig-jpg" * 120


def product(pid, sku, n_images=2, status="ACTIVE"):
    media = []
    for i in range(n_images):
        ext = "png" if i == 0 else "jpg"
        media.append({"mediaContentType": "IMAGE", "id": f"gid://shopify/MediaImage/{pid}{i}",
                      "image": {"url": f"https://cdn.shopify.com/s/files/1/x/files/p{pid}_{i}.{ext}?v=1",
                                "width": 1080, "height": 1350, "altText": "", "thumb": f"https://cdn/t{pid}_{i}.{ext}"},
                      "originalSource": {"url": f"https://storage.googleapis.com/o/p{pid}_{i}.{ext}?X-Goog-Signature=s",
                                         "fileSize": len(PNG if ext == "png" else JPG)}})
    media.append({"mediaContentType": "VIDEO"})                       # never downloaded
    return {"id": f"gid://shopify/Product/{pid}", "title": f"Bag {pid} – Étoupe", "status": status,
            "handle": f"bag-{pid}", "totalInventory": 1, "variants": {"nodes": [{"sku": sku}]},
            "media": {"nodes": media}}


class FakeShopify:
    def __init__(self, products):
        self.products = {p["id"].rsplit("/", 1)[-1]: p for p in products}
        self.queries = []

    def __call__(self, query, variables):
        self.queries.append(variables)
        if "products(" in query:
            nodes = []
            for p in self.products.values():
                nodes.append({**p, "mediaCount": {"count": len(p["media"]["nodes"]) - 1},
                              "media": {"nodes": [{"image": {"thumb": p["media"]["nodes"][0]["image"]["thumb"]}}]},
                              "updatedAt": "2026-12-12T00:00:00Z"})
            return {"products": {"nodes": nodes, "pageInfo": {"hasNextPage": True, "endCursor": "CUR"}}}
        return {"product": self.products.get(variables["id"].rsplit("/", 1)[-1])}


class FakeResponse:
    def __init__(self, status, content=b""):
        self.status_code, self.content = status, content


class FakeHttp:
    def __init__(self, fail_originals=False):
        self.fail_originals, self.calls = fail_originals, []

    def get(self, url, timeout=None, headers=None):
        self.calls.append((url, headers))
        if "googleapis" in url:
            if self.fail_originals:
                return FakeResponse(403)
            return FakeResponse(200, PNG if ".png" in url else JPG)
        return FakeResponse(200, b"cdn-copy")


class LogicTests(unittest.TestCase):
    def setUp(self):
        self.shop = FakeShopify([product(111, "ABC1234"), product(222, None, n_images=1, status="DRAFT")])
        self.items = mongomock.MongoClient().db.items
        self.items.insert_one({"sku": "ABC1234", "status": "ON_SHELF", "cost": 999})

    def test_search_query(self):
        self.assertEqual(pb.search_query("active", "K52J6PE"), "status:active sku:K52J6PE")
        self.assertEqual(pb.search_query("all", "lindy: 30"), "lindy  30")
        self.assertEqual(pb.search_query("draft", ""), "status:draft")

    def test_listing_has_status_stock_system_status_and_photo_count(self):
        with patch.dict(os.environ, {"SHOPIFY_SHOP": "71eaf7.myshopify.com"}):
            data = pb.list_products("active", "", "", items=self.items, gql=self.shop)
        first, second = data["products"]
        self.assertEqual((first["sku"], first["status_zh"], first["inventory"], first["system_status"], first["image_count"]),
                         ("ABC1234", "在售", 1, "上架在售", 2))
        self.assertEqual(first["admin_url"], "https://admin.shopify.com/store/71eaf7/products/111")
        self.assertEqual((second["sku"], second["status_zh"], second["system_status"]), ("", "草稿", ""))
        self.assertEqual(data["next"], "CUR")

    def test_photos_in_order_named_by_sku_or_handle(self):
        info = pb.load_product("111", gql=self.shop)
        self.assertEqual([i["file_name"] for i in info["images"]], ["ABC1234_01.png", "ABC1234_02.jpg"])
        self.assertTrue(info["images"][0]["original_url"].startswith("https://storage.googleapis.com/"))
        self.assertEqual(pb.load_product("222", gql=self.shop)["images"][0]["file_name"], "bag-222_01.png")
        with self.assertRaises(pb.PhotoError):
            pb.load_product("999", gql=self.shop)

    def test_original_file_first_cdn_only_as_fallback(self):
        image = pb.load_product("111", gql=self.shop)["images"][0]
        http = FakeHttp()
        self.assertEqual(pb.fetch_original(image, session=http), PNG)
        self.assertEqual(len(http.calls), 1)
        http = FakeHttp(fail_originals=True)
        self.assertEqual(pb.fetch_original(image, session=http), b"cdn-copy")
        self.assertEqual(http.calls[1][1], pb.CDN_HEADERS)      # no WebP/AVIF re-encode

    def test_zip_has_exact_files_a_folder_per_product_and_a_manifest(self):
        http = FakeHttp()
        data = b"".join(pb.zip_stream(["111", "222", "999"], items=self.items, gql=self.shop,
                                      fetch=lambda im: pb.fetch_original(im, session=http)))
        archive = zipfile.ZipFile(io.BytesIO(data))
        names = archive.namelist()
        self.assertEqual(names[:3], ["ABC1234/ABC1234_01.png", "ABC1234/ABC1234_02.jpg", "bag-222/bag-222_01.png"])
        self.assertEqual(archive.read("ABC1234/ABC1234_01.png"), PNG)
        self.assertEqual(archive.read("ABC1234/ABC1234_02.jpg"), JPG)
        self.assertEqual(archive.getinfo("ABC1234/ABC1234_01.png").compress_type, zipfile.ZIP_STORED)
        rows = list(csv.reader(io.StringIO(archive.read("manifest.csv").decode("utf-8-sig"))))
        self.assertEqual(rows[0], pb.MANIFEST_HEADER)
        self.assertEqual(rows[1][:7], ["ABC1234", "Bag 111 – Étoupe", "在售", "1", "上架在售", "1", "ABC1234/ABC1234_01.png"])
        self.assertIn("999", archive.read("下载失败.txt").decode())

    def test_first_photo_only(self):
        data = b"".join(pb.zip_stream(["111"], first_only=True, gql=self.shop, fetch=lambda im: b"x"))
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
        self.assertEqual(names, ["ABC1234/ABC1234_01.png", "manifest.csv"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.shop = FakeShopify([product(111, "ABC1234")])
        app = Flask(__name__, template_folder="../templates")
        app.secret_key = "x" * 40
        register(app, mongomock.MongoClient().db.items)
        self.client = app.test_client()
        patcher = patch("luxury_app.photo_backgrounds.shopify_gql", self.shop)
        patcher.start()
        self.addCleanup(patcher.stop)
        fetch = patch("luxury_app.photo_backgrounds.requests", FakeHttp())
        fetch.start()
        self.addCleanup(fetch.stop)

    def login(self, role):
        with self.client.session_transaction() as s:
            s.update(user_id="u", username="u", role=role)

    def test_admin_only(self):
        self.login("Staff")
        self.assertEqual(self.client.get("/photo-backgrounds/api/products").status_code, 403)

    def test_single_photo_is_the_original_as_an_attachment(self):
        self.login("Admin")
        r = self.client.get("/photo-backgrounds/p/111/img/1")
        self.assertEqual((r.status_code, r.data, r.mimetype), (200, PNG, "image/png"))
        self.assertIn('filename="ABC1234_01.png"', r.headers["Content-Disposition"])
        self.assertEqual(self.client.get("/photo-backgrounds/p/111/img/9").status_code, 404)

    def test_product_details_hide_the_signed_links(self):
        self.login("Admin")
        data = self.client.get("/photo-backgrounds/api/products/111").get_json()
        self.assertTrue(data["ok"])
        self.assertNotIn("original_url", data["product"]["images"][0])

    def test_zip_of_selected_products(self):
        self.login("Admin")
        with self.client.session_transaction() as s:
            s["_csrf_token"] = "t"
        r = self.client.post("/photo-backgrounds/zip", data={"ids": "111,abc", "first": "0", "_csrf": "t"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("photos_", r.headers["Content-Disposition"])
        names = zipfile.ZipFile(io.BytesIO(r.data)).namelist()
        self.assertIn("ABC1234/ABC1234_02.jpg", names)
