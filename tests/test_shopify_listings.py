import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import mongomock
from flask import Flask

from luxury_app import shopify_listings as sl

IDS = ["gid://shopify/MediaImage/11", "gid://shopify/MediaImage/12", "gid://shopify/MediaImage/13"]


class FakeShopify:
    """Answers the two operations shopify_listings sends."""

    def __init__(self, products=None):
        self.products = dict(products or {})     # sku -> product
        self.calls = []

    def __call__(self, query, variables):
        self.calls.append((query, variables))
        if query == sl.VARIANTS_BY_SKU:
            wanted = [part.split(":", 1)[1] for part in variables["q"].split(" OR ")]
            nodes = [{"sku": sku.lower() if sku == "LOWER01" else sku, "product": p}
                     for sku, p in self.products.items() if sku in wanted]
            nodes.append({"sku": "ABCDEFGH", "product": {"id": "gid://shopify/Product/999"}})   # not an exact match
            return {"productVariants": {"nodes": nodes}}
        if query == sl.LOCATIONS:
            return {"locations": {"nodes": [{"id": "gid://shopify/Location/1", "name": "Warehouse", "fulfillsOnlineOrders": False},
                                            {"id": "gid://shopify/Location/2", "name": "Shop", "fulfillsOnlineOrders": True}]}}
        if query == sl.PRODUCT_SET:
            sku = variables["input"]["title"]
            product = {"id": f"gid://shopify/Product/{100 + len(self.products)}", "title": sku, "status": "DRAFT",
                       "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            self.products[sku] = product
            return {"productSet": {"product": product, "userErrors": []}}
        raise AssertionError(query)


def ready(ids):
    return {i: "READY" for i in ids}


class ListingTests(unittest.TestCase):
    def setUp(self):
        sl._location_id = None
        self.addCleanup(setattr, sl, "_location_id", None)
        patcher = patch.object(sl, "admin_product_url", lambda pid: f"https://admin/{pid.rsplit('/', 1)[-1]}")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_creates_a_draft_with_sku_title_and_photos_in_order(self):
        shop = FakeShopify()
        result = sl.create_listing("ab12cd3", IDS, gql=shop, statuses=ready)
        self.assertEqual(result, {"product_id": "gid://shopify/Product/100", "admin_url": "https://admin/100",
                                  "images": 3, "existed": False})
        sent = shop.calls[-1][1]["input"]
        self.assertEqual(sent["title"], "AB12CD3")
        self.assertEqual(sent["status"], "DRAFT")
        self.assertEqual(sent["variants"][0]["sku"], "AB12CD3")
        self.assertEqual(sent["variants"][0]["inventoryItem"], {"tracked": True})          # track quantity
        self.assertEqual(sent["variants"][0]["inventoryQuantities"],
                         [{"locationId": "gid://shopify/Location/2", "name": "available", "quantity": 1}])
        self.assertEqual(sent["files"], [{"id": i} for i in IDS])        # same order as chosen

    def test_existing_sku_stops(self):
        old = {"id": "gid://shopify/Product/7", "title": "Old bag", "status": "ACTIVE", "createdAt": "2025-01-01T00:00:00Z"}
        shop = FakeShopify({"AB12CD3": old})
        with self.assertRaises(sl.DuplicateSku) as caught:
            sl.create_listing("AB12CD3", IDS, gql=shop, statuses=ready)
        self.assertEqual(caught.exception.product["admin_url"], "https://admin/7")
        self.assertFalse(any(q == sl.PRODUCT_SET for q, _ in shop.calls))
        # even on a retry, an old product is not ours
        with self.assertRaises(sl.DuplicateSku):
            sl.create_listing("AB12CD3", IDS, retry=True, gql=shop, statuses=ready)

    def test_retry_after_lost_answer_returns_our_product(self):
        shop = FakeShopify()
        first = sl.create_listing("AB12CD3", IDS, gql=shop, statuses=ready)
        again = sl.create_listing("AB12CD3", IDS, retry=True, gql=shop, statuses=ready)
        self.assertEqual(again["product_id"], first["product_id"])
        self.assertTrue(again["existed"])
        with self.assertRaises(sl.DuplicateSku):                        # without retry: an error
            sl.create_listing("AB12CD3", IDS, gql=shop, statuses=ready)

    def test_waits_for_shopify_processing(self):
        answers = iter([{IDS[0]: "PROCESSING"}, ready(IDS)])
        shop = FakeShopify()
        sl.create_listing("AB12CD3", IDS, gql=shop, statuses=lambda ids: next(answers), sleep=lambda s: None)
        with self.assertRaises(sl.NotReady):
            sl._wait_until_ready(IDS, statuses=lambda ids: {}, sleep=lambda s: None, wait_seconds=0)
        with self.assertRaises(sl.ListingError):
            sl._wait_until_ready(IDS, statuses=lambda ids: {**ready(IDS), IDS[1]: "FAILED"}, sleep=lambda s: None)

    def test_bad_input(self):
        for sku, ids in [("ABC", IDS), ("AB12CD3", []), ("AB12CD3", ["x"]), ("AB12CD3", IDS[:1] * 2),
                         ("AB12CD3", "gid://shopify/MediaImage/1")]:
            with self.assertRaises(ValueError, msg=(sku, ids)):
                sl.create_listing(sku, ids, gql=FakeShopify(), statuses=ready)

    def test_existing_products_exact_match_in_chunks(self):
        products = {f"SKU{i:04d}": {"id": f"gid://shopify/Product/{i}", "title": "x"} for i in range(30)}
        shop = FakeShopify(products)
        found = sl.existing_products([f"SKU{i:04d}" for i in range(0, 60, 2)] + ["LOWER01"], gql=shop)
        self.assertEqual(sorted(found), [f"SKU{i:04d}" for i in range(0, 30, 2)])
        self.assertEqual(len(shop.calls), 2)                            # 31 SKUs, 25 per query

    def test_lookup_in_system(self):
        items = mongomock.MongoClient().db.items
        items.insert_one({"sku": "AB12CD3"})
        self.assertEqual(sl.lookup_in_system(items, ["AB12CD3", "ZZ99ZZ9"]), ["ZZ99ZZ9"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        sl._location_id = None
        self.addCleanup(setattr, sl, "_location_id", None)
        from luxury_app.routes.shopify_files import register
        self.app = Flask(__name__)
        self.app.secret_key = "t"
        self.items = mongomock.MongoClient().db.items
        self.items.insert_one({"sku": "AB12CD3"})
        register(self.app, self.items)
        self.client = self.app.test_client()

    def test_check_skus(self):
        shop = FakeShopify({"XY12345": {"id": "gid://shopify/Product/5", "title": "Old", "status": "ACTIVE"}})
        with patch.object(sl, "shopify_gql", shop):
            data = self.client.post("/shopify/files/bulk-upload/check-skus",
                                    json={"skus": ["ab12cd3", "XY12345", "QQ11QQ1"]}).json
        self.assertEqual(list(data["existing"]), ["XY12345"])
        self.assertEqual(data["not_in_system"], ["XY12345", "QQ11QQ1"])
        self.assertEqual(self.client.post("/shopify/files/bulk-upload/check-skus", json={"skus": ["bad"]}).status_code, 400)

    def test_create_listing_and_duplicate(self):
        shop = FakeShopify()
        with patch.object(sl, "shopify_gql", shop), patch.object(sl, "file_statuses", ready):
            ok = self.client.post("/shopify/files/bulk-upload/create-listing", json={"sku": "AB12CD3", "file_ids": IDS})
            self.assertTrue(ok.json["ok"], ok.json)
            dup = self.client.post("/shopify/files/bulk-upload/create-listing", json={"sku": "AB12CD3", "file_ids": IDS})
        self.assertEqual(dup.status_code, 409)
        self.assertEqual(dup.json["code"], "duplicate")
        self.assertIn("AB12CD3", dup.json["message"])

    def test_not_ready_is_retryable(self):
        with patch.object(sl, "shopify_gql", FakeShopify()), \
                patch.object(sl, "_wait_until_ready", side_effect=sl.NotReady("wait")):
            res = self.client.post("/shopify/files/bulk-upload/create-listing", json={"sku": "AB12CD3", "file_ids": IDS})
        self.assertEqual((res.status_code, res.json["code"]), (503, "not_ready"))


if __name__ == "__main__":
    unittest.main()
