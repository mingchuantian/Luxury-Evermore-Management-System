import io
import unittest
import zipfile
from unittest.mock import patch

try:
    from PIL import Image
except ImportError:  # the server installs Pillow from requirements.txt
    Image = None

from luxury_app import ig_images as ig
from luxury_app import telegram_images as tg

RATES = {"USD": 2550 / 3250 / 1.015, "EUR": 2350 / 3250 / 1.015, "AUD": 1.1, "AED": 2.8, "GBP": 0.6, "CAD": 1.1}


def _node(n, price="3250.0", status="ACTIVE", inventory=1, sku="ABCDEF1"):
    return {"id": f"gid://shopify/Product/{n}", "title": f"Chanel Bag {n}", "handle": f"bag-{n}", "status": status,
            "totalInventory": inventory,
            "featuredMedia": {"preview": {"image": {"url": f"https://cdn.shopify.com/{n}.png?v=1", "width": 1080, "height": 1350}}},
            "transferPrice": {"value": price} if price else None,
            "variants": {"nodes": [{"sku": sku}]}}


def fake_gql(query, variables, token_provider=None):
    if "collections(" in query:
        return {"collections": {"nodes": [{"id": "gid://shopify/Collection/9", "title": "Available Items", "handle": "available"}]}}
    if "collection(id" in query:
        nodes = [_node(1), _node(2, price=None, sku="ZZZZZZ2"), _node(3, status="DRAFT", inventory=0, sku="")]
        return {"collection": {"title": "Available Items", "products": {
            "pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": nodes}}}
    return {"product": _node(variables["id"].rsplit("/", 1)[-1])}


class PriceAndListTests(unittest.TestCase):
    def setUp(self):
        tg._collection_cache.clear()
        tg._products.clear()

    def test_prices_follow_the_website_calculator(self):
        self.assertEqual(tg.prices(3250, RATES), ["SGD 3250", "USD 2550", "EUR 2350"])
        self.assertEqual(tg.prices(3254, RATES)[0], "SGD 3250")

    def test_list_in_collection_order(self):
        data = tg.list_products(gql=fake_gql)
        self.assertEqual(data["collection"], "Available Items")
        self.assertEqual(data["next"], "c1")
        rows = data["products"]
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3"])
        self.assertEqual((rows[0]["price"], rows[0]["sku"], rows[0]["width"]), (3250.0, "ABCDEF1", 1080))
        self.assertIsNone(rows[1]["price"])
        self.assertEqual(tg.get_product("1")["title"], "Chanel Bag 1")      # served from the cache


@unittest.skipIf(Image is None, "Pillow not installed")
class RenderTests(unittest.TestCase):
    def test_text_lands_where_the_example_has_it_and_the_rest_is_untouched(self):
        source = Image.new("RGB", (1080, 1350), (230, 232, 236))
        buf = io.BytesIO()
        source.save(buf, "PNG")
        out, ext = tg.render(buf.getvalue(), tg.prices(3250, RATES))
        self.assertEqual(ext, "png")
        result = Image.open(io.BytesIO(out)).convert("RGB")
        self.assertEqual(result.size, (1080, 1350))
        from PIL import ImageChops
        box = ImageChops.difference(source, result).getbbox()
        # the example's text box is x 542-866, y 262-478
        self.assertTrue(abs(box[0] - 542) < 25 and abs(box[2] - 866) < 25, box)
        self.assertTrue(abs(box[1] - 262) < 6 and abs(box[3] - 478) < 12, box)
        outside = result.crop((0, 0, 1080, 230))
        self.assertEqual(outside.tobytes(), source.crop((0, 0, 1080, 230)).tobytes())

        moved, _ = tg.render(buf.getvalue(), tg.prices(3250, RATES), shift=(-60, -120))
        moved_box = ImageChops.difference(source, Image.open(io.BytesIO(moved)).convert("RGB")).getbbox()
        self.assertEqual((moved_box[0] - box[0], moved_box[1] - box[1]), (-60, -120))
        self.assertEqual(tg.clamp_shift("abc"), 0)
        self.assertEqual(tg.clamp_shift("-99999"), -tg.MAX_SHIFT)


@unittest.skipIf(Image is None, "Pillow not installed")
class RouteTests(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        from luxury_app.routes import telegram_images as route
        tg._collection_cache.clear()
        tg._products.clear()
        self.app = Flask(__name__, template_folder="../templates")
        self.app.secret_key = "t"
        route.register(self.app)
        self.client = self.app.test_client()
        with self.client.session_transaction() as s:
            s.update(role="Staff", user_id="u", username="staff")
        buf = io.BytesIO()
        Image.new("RGB", (1080, 1350), (200, 190, 180)).save(buf, "PNG")
        photo = buf.getvalue()
        self.patches = [patch.object(tg, "shopify_gql", fake_gql),
                        patch.object(ig, "fetch_bytes", lambda url, session=None: photo),
                        patch.object(ig, "get_rates", lambda session=None: {"rates": RATES, "updated": "x"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_list_image_and_zip(self):
        data = self.client.get("/telegram-images/list").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["products"][0]["thumb"], "https://cdn.shopify.com/1.png?v=1&width=600")
        self.assertEqual(data["rates"]["USD"], RATES["USD"])

        one = self.client.get("/telegram-images/img/1?sgd=3250&n=2&download=1")
        self.assertEqual(one.mimetype, "image/png")
        self.assertIn('filename="02_ABCDEF1.png"', one.headers["Content-Disposition"])
        self.assertEqual(Image.open(io.BytesIO(one.data)).size, (1080, 1350))
        self.assertEqual(self.client.get("/telegram-images/img/1?sgd=0").status_code, 404)

        plain = self.client.get("/telegram-images/img/1?sgd=3250").data
        nudged = self.client.get("/telegram-images/img/1?sgd=3250&dx=-30&dy=-60").data
        self.assertNotEqual(plain, nudged)
        archive = zipfile.ZipFile(io.BytesIO(self.client.get("/telegram-images/zip?sel=2:3000,1:3250:-30:-60").data))
        self.assertEqual(archive.read("02_ABCDEF1.png"), nudged)
        self.assertEqual(archive.namelist(), ["01_ZZZZZZ2.png", "02_ABCDEF1.png"])

    def test_management_cannot_open_it(self):
        with self.client.session_transaction() as s:
            s.update(role="Management")
        self.assertNotEqual(self.client.get("/telegram-images/list").status_code, 200)


if __name__ == "__main__":
    unittest.main()
