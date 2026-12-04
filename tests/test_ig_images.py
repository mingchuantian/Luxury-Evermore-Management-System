import io
import unittest
import zipfile
from fractions import Fraction
from unittest.mock import patch

try:
    from PIL import Image
except ImportError:  # the server installs Pillow from requirements.txt
    Image = None

from luxury_app import ig_images as ig


def _jpeg(w, h, color=(180, 40, 40)):
    out = io.BytesIO()
    Image.new("RGB", (w, h), color).save(out, "JPEG", quality=92)
    return out.getvalue()


def _noise_png(w, h):
    import random
    rnd = random.Random(1)
    image = Image.new("RGB", (w, h))
    image = Image.frombytes("RGB", (w, h), bytes(rnd.randrange(256) for _ in range(w * h * 3)))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue(), image


class ParseInputTests(unittest.TestCase):
    def test_inputs(self):
        self.assertEqual(ig.parse_input(" j8bqutg "), ("sku", "J8BQUTG"))
        self.assertEqual(ig.parse_input("https://luxuryevermore.com/J8BQUTG"), ("sku", "J8BQUTG"))
        self.assertEqual(ig.parse_input("luxuryevermore.com/products/Chanel-Classic-Flap?variant=1"),
                         ("handle", "chanel-classic-flap"))
        self.assertEqual(ig.parse_input("https://luxuryevermore.com/collections/bags/products/dior-lady"),
                         ("handle", "dior-lady"))
        self.assertEqual(ig.parse_input("dior-lady-small"), ("handle", "dior-lady-small"))
        for bad in ("", "https://luxuryevermore.com/collections/bags", "哈哈"):
            with self.assertRaises(ig.IgImageError):
                ig.parse_input(bad)


class LookupTests(unittest.TestCase):
    def test_sku_must_match_exactly_and_be_unique(self):
        gql = lambda q, v: {"productVariants": {"nodes": [
            {"sku": "J8BQUTGX", "product": {"id": "gid://shopify/Product/9"}},
            {"sku": "J8BQUTG", "product": {"id": "gid://shopify/Product/1"}},
        ]}}
        self.assertEqual(ig.find_product_id("sku", "J8BQUTG", gql=gql), "gid://shopify/Product/1")
        dup = lambda q, v: {"productVariants": {"nodes": [
            {"sku": "AAAAAAA", "product": {"id": "gid://shopify/Product/1"}},
            {"sku": "AAAAAAA", "product": {"id": "gid://shopify/Product/2"}},
        ]}}
        with self.assertRaises(ig.IgImageError):
            ig.find_product_id("sku", "AAAAAAA", gql=dup)
        with self.assertRaises(ig.IgImageError):
            ig.find_product_id("sku", "BBBBBBB", gql=lambda q, v: {"productVariants": {"nodes": []}})

    def test_handle(self):
        gql = lambda q, v: {"products": {"nodes": [{"id": "gid://shopify/Product/5", "handle": "dior-lady"}]}}
        self.assertEqual(ig.find_product_id("handle", "dior-lady", gql=gql), "gid://shopify/Product/5")
        with self.assertRaises(ig.IgImageError):
            ig.find_product_id("handle", "other", gql=gql)


class RatioTests(unittest.TestCase):
    def test_target_ratio(self):
        self.assertEqual(ig.target_ratio("auto", {"width": 1080, "height": 1350}), Fraction(4, 5))
        self.assertEqual(ig.target_ratio("auto", {"width": 1500, "height": 2000}), Fraction(3, 4))
        self.assertEqual(ig.target_ratio("auto", {"width": 1000, "height": 2000}), Fraction(3, 4))   # clamp
        self.assertEqual(ig.target_ratio("auto", {"width": 2048, "height": 2048}), Fraction(4, 5))   # default
        self.assertEqual(ig.target_ratio("3:4", {"width": 1080, "height": 1350}), Fraction(3, 4))

    def test_canvas_keeps_full_width_and_adds_height(self):
        self.assertEqual(ig.canvas_size(2048, 2048, Fraction(4, 5)), (2048, 2560))
        self.assertEqual(ig.canvas_size(2048, 2048, Fraction(3, 4)), (2048, 2731))
        self.assertEqual(ig.canvas_size(1080, 1350, Fraction(4, 5)), (1080, 1350))
        self.assertEqual(ig.canvas_size(1000, 2000, Fraction(3, 4)), (1500, 2000))   # too tall: side bands


SAMPLE_HTML = (
    '<h4>Condition</h4>\n<hr>\n<p>· Overall excellent condition. All our items are pre-loved unless stated brand new. '
    '<br>· We strive to capture all details and highlight any defects. Please closely inspect detailed photos or '
    'request further images/videos before purchase.</p>\n<h4>Measurements</h4>\n<hr>\n<p>24 x 20 x 11 CM</p>\n'
    '<h4>Package includes</h4>\n<hr>\n<p>· Authenticity card · Strap · Dust bag · Entrupy Certificate '
    '(Upon request for extra $50 SGD, please contact us for this add-on service)</p>'
)
RATES = {"USD": 0.7714, "EUR": 0.714, "AUD": 1.168, "AED": 2.834, "GBP": 0.596, "CAD": 1.10}


class CaptionTests(unittest.TestCase):
    def test_description_text(self):
        self.assertEqual(ig.html_to_text(SAMPLE_HTML), (
            "Condition\n\n"
            "· Overall excellent condition. All our items are pre-loved unless stated brand new.\n"
            "· We strive to capture all details and highlight any defects. Please closely inspect detailed photos or "
            "request further images/videos before purchase.\n"
            "Measurements\n\n24 x 20 x 11 CM\n"
            "Package includes\n\n· Authenticity card · Strap · Dust bag · Entrupy Certificate "
            "(Upon request for extra $50 SGD, please contact us for this add-on service)"))
        self.assertEqual(ig.html_to_text("<ul><li>Strap</li><li>Box &amp; dust bag</li></ul>"), "· Strap\n· Box & dust bag")
        self.assertEqual(ig.html_to_text(""), "")

    def test_brand_is_removed_and_leftovers_reported(self):
        self.assertEqual(ig.strip_brand("Dior Lady Medium Cannage Lambskin Light Baby Blue Silver Hardware", "Dior"),
                         ("Lady Medium Cannage Lambskin Light Baby Blue Silver Hardware", []))
        self.assertEqual(ig.strip_brand("Chanel - Classic Flap", "Chanel"), ("Classic Flap", []))
        self.assertEqual(ig.strip_brand("LV Louis Vuitton Nano Neo", "LV")[1], ["louis vuitton", "vuitton"])
        self.assertEqual(ig.strip_brand("Lady Small My ABC Dior Red", "Dior")[1], ["dior"])

    def test_prices_match_the_website_calculator(self):
        self.assertEqual(ig.price_line(2580, RATES),
                         "USD 2020 | SGD 2580 | EUR 1870 | AUD 3060 | AED 7420 | GBP 1560 | CAD 2880")
        self.assertEqual(ig.round_ten(2585), 2590)   # halves go up, like Math.round
        self.assertEqual(ig.round_ten(2584.9), 2580)

    def test_whole_caption(self):
        caption = ig.build_caption(ig.price_line(2580, RATES), "Lady Medium", ig.html_to_text(SAMPLE_HTML))
        self.assertTrue(caption.startswith("USD 2020 | SGD 2580"))
        self.assertIn("\n\nLady Medium\n\n🖥 Browse LuxuryEvermore.com", caption)
        self.assertIn("(Consignment / Sell)\n\nCondition\n\n", caption)
        self.assertTrue(caption.endswith("exclusive property of the respective owners."))

    def test_rates_are_read_and_cached(self):
        calls = []

        class Resp:
            status_code = 200
            def json(self):
                return {"result": "success", "time_last_update_utc": "Fri, 04 Dec 2026", "conversion_rates": dict(RATES, SGD=1)}

        class Session:
            def get(self, url, timeout):
                calls.append(url)
                return Resp()
        ig._rates_cache.clear()
        with patch.dict("os.environ", {"EXCHANGERATE_API_KEY": "k1"}):
            first = ig.get_rates(Session())
            ig.get_rates(Session())
        self.assertEqual(calls, ["https://v6.exchangerate-api.com/v6/k1/latest/SGD"])
        self.assertEqual(first["rates"]["USD"], 0.7714)
        ig._rates_cache.clear()


@unittest.skipIf(Image is None, "Pillow not installed")
class RenderTests(unittest.TestCase):
    def test_first_photo_is_returned_byte_for_byte(self):
        data = _jpeg(1080, 1350)
        self.assertEqual(ig.render(data, 0, Fraction(4, 5)), (data, "jpg"))

    def test_padding_is_lossless(self):
        data, original = _noise_png(64, 64)
        out, ext = ig.render(data, 1, Fraction(4, 5))
        self.assertEqual(ext, "png")
        result = Image.open(io.BytesIO(out)).convert("RGB")
        self.assertEqual(result.size, (64, 80))
        top = (80 - 64) // 2
        self.assertEqual(result.crop((0, top, 64, top + 64)).tobytes(), original.tobytes())
        self.assertEqual(result.crop((0, 0, 64, top)).tobytes(), b"\xff" * (64 * top * 3))
        self.assertEqual(result.crop((0, top + 64, 64, 80)).tobytes(), b"\xff" * (64 * (80 - top - 64) * 3))

    def test_jpeg_padding_keeps_decoded_pixels(self):
        data = _jpeg(40, 40, (10, 120, 200))
        decoded = Image.open(io.BytesIO(data)).convert("RGB")
        out, ext = ig.render(data, 2, Fraction(3, 4))
        result = Image.open(io.BytesIO(out)).convert("RGB")
        self.assertEqual((ext, result.size), ("png", (40, 53)))
        top = (53 - 40) // 2
        self.assertEqual(result.crop((0, top, 40, top + 40)).tobytes(), decoded.tobytes())

    def test_already_in_shape_is_untouched(self):
        data = _jpeg(800, 1000)
        self.assertEqual(ig.render(data, 3, Fraction(4, 5)), (data, "jpg"))

    def test_preview_is_small_jpeg(self):
        out, ext = ig.render(_jpeg(2000, 2000), 1, Fraction(4, 5), preview_width=400)
        self.assertEqual(ext, "jpg")
        self.assertEqual(Image.open(io.BytesIO(out)).size, (400, 500))


@unittest.skipIf(Image is None, "Pillow not installed")
class RouteTests(unittest.TestCase):
    def setUp(self):
        from flask import Flask
        from luxury_app.routes import ig_images as route
        ig._clear_cache_for_tests()
        self.app = Flask(__name__, template_folder="../templates")
        self.app.secret_key = "t"
        route.register(self.app)
        self.client = self.app.test_client()
        self.first = _jpeg(1080, 1350)
        self.square = _jpeg(1000, 1000, (0, 0, 0))
        files = {"https://cdn/a.jpg": self.first, "https://cdn/b.jpg": self.square}
        product = {"product": {"id": "gid://shopify/Product/77", "title": "Dior Lady", "handle": "dior-lady", "status": "ACTIVE",
                               "vendor": "Dior", "descriptionHtml": SAMPLE_HTML,
                               "transferPrice": {"value": "2580.0"},
                               "variants": {"nodes": [{"sku": "J8BQUTG", "price": "2680.00"}]},
                               "media": {"nodes": [
                                   {"mediaContentType": "IMAGE", "image": {"url": "https://cdn/a.jpg", "width": 1080, "height": 1350}},
                                   {"mediaContentType": "VIDEO"},
                                   {"mediaContentType": "IMAGE", "image": {"url": "https://cdn/b.jpg", "width": 1000, "height": 1000}},
                               ]}}}

        def fake_gql(query, variables, token_provider=None):
            if "productVariants" in query:
                return {"productVariants": {"nodes": [{"sku": "J8BQUTG", "product": {"id": "gid://shopify/Product/77"}}]}}
            return product
        self.patches = [patch.object(ig, "shopify_gql", fake_gql),
                        patch.object(ig, "fetch_bytes", lambda url, session=None: files[url]),
                        patch.object(ig, "get_rates", lambda session=None: {"rates": RATES, "updated": "today"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        ig._clear_cache_for_tests()

    def test_lookup_download_and_zip(self):
        data = self.client.get("/ig-images/lookup?q=https://luxuryevermore.com/J8BQUTG").get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["ratio"], "4:5")
        cap = data["caption"]
        self.assertEqual((cap["title"], cap["price"], cap["brand_words"]), ("Lady", 2580.0, []))
        self.assertTrue(cap["description"].startswith("Condition\n\n"))
        self.assertEqual(cap["rates"]["USD"], 0.7714)
        self.assertEqual([s["name"] for s in data["slides"]], ["J8BQUTG_01.jpg", "J8BQUTG_02.png"])
        self.assertEqual((data["slides"][1]["out_width"], data["slides"][1]["out_height"]), (1000, 1250))

        first = self.client.get(data["slides"][0]["full"])
        self.assertEqual(first.data, self.first)
        second = self.client.get(data["slides"][1]["full"] + "&download=1")
        self.assertEqual(second.mimetype, "image/png")
        self.assertIn("attachment", second.headers["Content-Disposition"])
        self.assertEqual(Image.open(io.BytesIO(second.data)).size, (1000, 1250))

        archive = zipfile.ZipFile(io.BytesIO(self.client.get(data["zip"]).data))
        self.assertEqual(archive.namelist(), ["J8BQUTG_01.jpg", "J8BQUTG_02.png"])
        self.assertEqual(archive.read("J8BQUTG_01.jpg"), self.first)

        tall = self.client.get("/ig-images/lookup?q=J8BQUTG&ratio=3:4").get_json()
        self.assertEqual(tall["ratio"], "3:4")
        self.assertEqual(tall["slides"][1]["out_height"], 1333)

    def test_bad_input_and_missing_index(self):
        self.assertEqual(self.client.get("/ig-images/lookup?q=").status_code, 404)
        self.assertEqual(self.client.get("/ig-images/p/77/9").status_code, 404)


if __name__ == "__main__":
    unittest.main()
