"""Instagram 上新: product photos from Shopify, ready for an Instagram carousel.

Input is a product link, a /SKU short link or a SKU. Photos come straight from
Shopify (originals on the CDN). The first photo is passed through untouched;
every later photo gets white bands above and below so the whole carousel has one
portrait shape (Instagram crops every slide to the first slide's shape).

Quality: the originals are downloaded byte for byte (no size parameters, and no
WebP/AVIF re-encoding by the CDN). A photo that needs bands is saved as PNG, which
is lossless: every original pixel is kept exactly, only white rows are added.
Only the small on-screen previews are JPEG.

Nothing is stored: photos are fetched and processed on request, with a short
in-memory cache so the preview, the zip and "save to Photos" do not download
the same originals again and again.
"""

import io
import re
import threading
import time
import zipfile
from collections import OrderedDict
from fractions import Fraction
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import requests

from .shopify_maintenance import shopify_gql

SKU_SHAPE = re.compile(r"^[A-Za-z0-9]{7}$")
RATIOS = {"3:4": Fraction(3, 4), "4:5": Fraction(4, 5)}
DEFAULT_RATIO = Fraction(4, 5)
TALLEST = Fraction(3, 4)          # Instagram does not accept anything taller
WHITE = (255, 255, 255)
PREVIEW_QUALITY = 82
# Ask the CDN for the stored file itself, never a WebP/AVIF re-encode.
DOWNLOAD_HEADERS = {"Accept": "image/png,image/jpeg;q=0.9,image/*;q=0.1"}
PRODUCT_TTL = 600                 # seconds
IMAGE_CACHE_BYTES = 80 * 1024 * 1024
DOWNLOAD_TIMEOUT = 40
MAX_PREVIEW_WIDTH = 800

QUERY_BY_SKU = """
query($q: String!) {
  productVariants(first: 10, query: $q) { nodes { sku product { id } } }
}
"""

QUERY_BY_HANDLE = """
query($q: String!) {
  products(first: 5, query: $q) { nodes { id handle } }
}
"""

QUERY_PRODUCT = """
query($id: ID!) {
  product(id: $id) {
    id title handle status vendor descriptionHtml
    transferPrice: metafield(namespace: "custom", key: "sgd_price") { value }
    variants(first: 10) { nodes { sku price } }
    media(first: 100) {
      nodes {
        mediaContentType
        ... on MediaImage { id image { url width height altText } }
      }
    }
  }
}
"""


class IgImageError(RuntimeError):
    """A problem the user can act on (shown as is)."""


# --------------------------------------------------------------------- input
def parse_input(text: str) -> Tuple[str, str]:
    """Return ("sku", SKU) or ("handle", handle) from what the user typed."""
    value = (text or "").strip()
    if not value:
        raise IgImageError("请输入商品链接或 SKU")
    if SKU_SHAPE.match(value):
        return "sku", value.upper()
    if "/" in value or "." in value:
        url = value if "://" in value else "https://" + value
        parts = [unquote(p) for p in urlparse(url).path.split("/") if p]
        if "products" in parts:
            index = parts.index("products")
            if index + 1 < len(parts):
                return "handle", parts[index + 1].lower()
        if parts and SKU_SHAPE.match(parts[-1]):
            return "sku", parts[-1].upper()
        raise IgImageError("没认出这个链接：请贴商品页链接（含 /products/…）或二维码短链接（/SKU）")
    if re.match(r"^[a-z0-9][a-z0-9\-]*$", value.lower()):
        return "handle", value.lower()
    raise IgImageError("没认出这个输入：请贴商品链接，或输入 7 位 SKU")


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def find_product_id(kind: str, value: str, gql=None) -> str:
    gql = gql or shopify_gql
    if kind == "sku":
        data = gql(QUERY_BY_SKU, {"q": f'sku:"{_quote(value)}"'})
        ids = {
            ((node.get("product") or {}).get("id"))
            for node in (data.get("productVariants") or {}).get("nodes") or []
            if (node.get("sku") or "").strip().upper() == value.upper()
        }
        ids.discard(None)
        if not ids:
            raise IgImageError(f"Shopify 上找不到 SKU {value}")
        if len(ids) > 1:
            raise IgImageError(f"SKU {value} 在 Shopify 上对应了多个商品，请改用商品链接")
        return ids.pop()
    data = gql(QUERY_BY_HANDLE, {"q": f'handle:"{_quote(value)}"'})
    for node in (data.get("products") or {}).get("nodes") or []:
        if (node.get("handle") or "").lower() == value:
            return node["id"]
    raise IgImageError(f"Shopify 上找不到这个商品（{value}）")


# ------------------------------------------------------------------- caching
_lock = threading.Lock()
_products: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_images: "OrderedDict[str, bytes]" = OrderedDict()
_image_bytes = 0


def _short_id(gid: str) -> str:
    return str(gid).rsplit("/", 1)[-1]


def load_product(product_id: str, gql=None) -> Dict[str, Any]:
    """Product title, SKU and its photos in Shopify order (cached for a few minutes)."""
    gql = gql or shopify_gql
    pid = _short_id(product_id)
    with _lock:
        hit = _products.get(pid)
        if hit and time.time() - hit[0] < PRODUCT_TTL:
            return hit[1]
    data = gql(QUERY_PRODUCT, {"id": f"gid://shopify/Product/{pid}"})
    product = data.get("product")
    if not product:
        raise IgImageError("Shopify 上找不到这个商品")
    images = []
    for node in (product.get("media") or {}).get("nodes") or []:
        image = node.get("image") or {}
        if node.get("mediaContentType") == "IMAGE" and image.get("url"):
            images.append({
                "url": image["url"],
                "width": image.get("width") or 0,
                "height": image.get("height") or 0,
            })
    variants = (product.get("variants") or {}).get("nodes") or []
    skus = [(v.get("sku") or "").strip() for v in variants]
    skus = [s for s in skus if s]
    prices = [v.get("price") for v in variants if v.get("price") not in (None, "")]
    info = {
        "id": pid,
        "title": product.get("title") or "",
        "handle": product.get("handle") or "",
        "status": product.get("status") or "",
        "sku": next((s for s in skus if SKU_SHAPE.match(s)), skus[0] if skus else ""),
        "images": images,
        "vendor": product.get("vendor") or "",
        "description_html": product.get("descriptionHtml") or "",
        "price": prices[0] if prices else None,
        # Bank Transfer Price shown on the website (product metafield custom.sgd_price)
        "transfer_price": (product.get("transferPrice") or {}).get("value"),
    }
    with _lock:
        _products[pid] = (time.time(), info)
    return info


def fetch_bytes(url: str, session=None) -> bytes:
    global _image_bytes
    with _lock:
        if url in _images:
            _images.move_to_end(url)
            return _images[url]
    response = (session or requests).get(url, timeout=DOWNLOAD_TIMEOUT, headers=DOWNLOAD_HEADERS)
    if response.status_code != 200:
        raise IgImageError(f"下载 Shopify 图片失败（HTTP {response.status_code}）")
    data = response.content
    with _lock:
        if url not in _images and len(data) < IMAGE_CACHE_BYTES:
            _images[url] = data
            _image_bytes += len(data)
            while _image_bytes > IMAGE_CACHE_BYTES and _images:
                _, old = _images.popitem(last=False)
                _image_bytes -= len(old)
    return data


def _clear_cache_for_tests():
    global _image_bytes
    with _lock:
        _products.clear()
        _images.clear()
        _image_bytes = 0


# ---------------------------------------------------------------- processing
def target_ratio(choice: str, first: Optional[Dict[str, Any]]) -> Fraction:
    """Width / height every slide should have."""
    if choice in RATIOS:
        return RATIOS[choice]
    if first and first.get("width") and first.get("height"):
        ratio = Fraction(first["width"], first["height"])
        if ratio < 1:
            return max(ratio, TALLEST)
    return DEFAULT_RATIO


def ratio_label(ratio: Fraction) -> str:
    for label, value in RATIOS.items():
        if abs(float(value) - float(ratio)) < 0.003:
            return label
    return f"{float(ratio):.3f}"


def _open(data: bytes):
    from PIL import Image, ImageOps
    image = Image.open(io.BytesIO(data))
    fmt = (image.format or "").upper()
    icc = image.info.get("icc_profile")
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        flat = Image.new("RGB", rgba.size, WHITE)
        flat.paste(rgba, mask=rgba.split()[-1])
        image = flat
    elif image.mode != "RGB":
        image = image.convert("RGB")
    return image, fmt, icc


def _jpeg(image, icc=None) -> bytes:
    """Small on-screen previews only."""
    out = io.BytesIO()
    options = {"quality": PREVIEW_QUALITY}
    if icc:
        options["icc_profile"] = icc
    image.save(out, "JPEG", **options)
    return out.getvalue()


def _png(image, icc=None) -> bytes:
    """Lossless: the pixels come back exactly as they went in."""
    out = io.BytesIO()
    options = {"compress_level": 3}
    if icc:
        options["icc_profile"] = icc
    image.save(out, "PNG", **options)
    return out.getvalue()


def canvas_size(width: int, height: int, ratio: Fraction) -> Tuple[int, int]:
    """Smallest canvas with the given shape that holds the photo without shrinking it."""
    canvas_w = max(width, int(-(-height * ratio // 1)))
    canvas_h = max(height, int(round(canvas_w / ratio)))
    return canvas_w, canvas_h


def render(data: bytes, index: int, ratio: Fraction, preview_width: Optional[int] = None) -> Tuple[bytes, str]:
    """Return (bytes, extension).

    Full size: the first photo, and any photo already in shape, is returned byte for
    byte; a photo that needs white bands is returned as lossless PNG. Previews are
    small JPEGs.
    """
    from PIL import Image
    fmt = (Image.open(io.BytesIO(data)).format or "").upper()   # header only, no decoding
    original_ext = {"JPEG": "jpg", "PNG": "png"}.get(fmt)

    if index == 0 and not preview_width:
        if original_ext:
            return data, original_ext
        image, _, icc = _open(data)
        return _png(image, icc), "png"   # e.g. WebP/AVIF: Instagram wants JPEG/PNG

    image, _, icc = _open(data)
    if preview_width and image.width > preview_width:
        image = image.resize((preview_width, max(1, round(image.height * preview_width / image.width))), Image.LANCZOS)
    if index == 0:
        return _jpeg(image, icc), "jpg"

    canvas_w, canvas_h = canvas_size(image.width, image.height, ratio)
    if (canvas_w, canvas_h) == image.size and not preview_width:
        return (data, original_ext) if original_ext else (_png(image, icc), "png")
    canvas = Image.new("RGB", (canvas_w, canvas_h), WHITE)
    canvas.paste(image, ((canvas_w - image.width) // 2, (canvas_h - image.height) // 2))
    if preview_width:
        return _jpeg(canvas, icc), "jpg"
    return _png(canvas, icc), "png"


def output_ext(index: int, padded: bool, url: str) -> str:
    """Extension the full-size file will get (for names shown before downloading)."""
    path = urlparse(url).path.lower()
    original = "png" if path.endswith(".png") else "jpg"
    return original if (index == 0 or not padded) else "png"


def file_name(info: Dict[str, Any], index: int, ext: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", info.get("sku") or info.get("handle") or info["id"]).strip("-") or "photo"
    return f"{base}_{index + 1:02d}.{ext}"


def zip_stream(info: Dict[str, Any], ratio: Fraction, fetch=None) -> Iterator[bytes]:
    fetch = fetch or fetch_bytes
    from .media_store import _ZipSink
    sink = _ZipSink()
    with zipfile.ZipFile(sink, mode="w", compression=zipfile.ZIP_STORED) as archive:
        for index, image in enumerate(info["images"]):
            data, ext = render(fetch(image["url"]), index, ratio)
            archive.writestr(zipfile.ZipInfo(file_name(info, index, ext), date_time=time.localtime()[:6]), data)
            yield sink.take()
    yield sink.take()


def pillow_missing() -> Optional[str]:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return "服务器还没装 Pillow：请在服务器上运行 pip install -r requirements.txt 后重启"
    return None


def describe(info: Dict[str, Any], ratio: Fraction) -> List[Dict[str, Any]]:
    """What each slide will look like (sizes only; no download needed)."""
    rows = []
    for index, image in enumerate(info["images"]):
        w, h = image.get("width") or 0, image.get("height") or 0
        if index == 0 or not (w and h):
            out_w, out_h, padded = w, h, False
        else:
            out_w, out_h = canvas_size(w, h, ratio)
            padded = (out_w, out_h) != (w, h)
        rows.append({"index": index, "width": w, "height": h, "out_width": out_w,
                     "out_height": out_h, "padded": padded})
    return rows


# ===================================================================== caption
# The IG caption: prices on top, the title without the brand, the shop
# template, then the product description from Shopify.
CAPTION_HEADER = """🖥 Browse LuxuryEvermore.com for available listings

WhatsApp +65 84023748
(Purchase / Enquiries)

WhatsApp +65 81206974
(Consignment / Sell)"""

CAPTION_FOOTER = (
    "@luxuryevermore is not affiliated with the brand featured here. "
    "All trademarks and product names remain as the exclusive property of the respective owners."
)

# Same as the website's internal price calculator: SGD rounded to 10; every other
# currency = SGD x rate x 1.015, rounded to 10. Order as it prints them.
PRICE_CURRENCIES = ("USD", "SGD", "EUR", "AUD", "AED", "GBP", "CAD")
PRICE_MARKUP = 1.015
RATES_TTL = 3600
_rates_cache: Dict[str, Any] = {}

# Words that give the brand away even after the first word is removed.
BRAND_WORDS = (
    "chanel", "dior", "hermes", "hermès", "louis vuitton", "vuitton", "lv", "gucci", "prada",
    "celine", "céline", "fendi", "loewe", "goyard", "bottega", "veneta", "saint laurent", "ysl",
    "balenciaga", "givenchy", "valentino", "miu miu", "burberry", "cartier", "van cleef", "bvlgari",
    "rolex", "chloe", "chloé", "delvaux", "moynat", "polene", "polène",
)


def strip_brand(title: str, vendor: str = "") -> Tuple[str, List[str]]:
    """Drop the first word (the brand) and report brand words that are still there."""
    words = (title or "").split()
    rest = " ".join(words[1:]) if len(words) > 1 else (title or "").strip()
    rest = re.sub(r"^[\-–—:|·\s]+", "", rest)
    lowered = f" {rest.lower()} "
    names = {w for w in BRAND_WORDS}
    if vendor:
        names.add(vendor.strip().lower())
    found = sorted({n for n in names if n and re.search(rf"(?<![\w]){re.escape(n)}(?![\w])", lowered)})
    return rest, found


def html_to_text(html: str) -> str:
    """Shopify description -> plain text laid out the way it reads in the admin."""
    from html.parser import HTMLParser

    class _Parser(HTMLParser):
        BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "table", "tr"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out: List[str] = []

        def _newline(self):
            text = "".join(self.out)
            if text and not text.endswith("\n"):
                self.out.append("\n")

        def handle_starttag(self, tag, attrs):
            if tag == "br":
                self.out.append("\n")
            elif tag == "hr":
                self._newline()
                self.out.append("\n")
            elif tag == "li":
                self._newline()
                self.out.append("· ")
            elif tag in self.BLOCK:
                self._newline()

        def handle_endtag(self, tag):
            if tag in self.BLOCK or tag == "li":
                self._newline()

        def handle_data(self, data):
            text = re.sub(r"\s+", " ", data)
            if not text.strip():
                if self.out and not "".join(self.out).endswith(("\n", " ")):
                    self.out.append(" ")
                return
            if "".join(self.out).endswith("\n"):
                text = text.lstrip()
            self.out.append(text)

    parser = _Parser()
    parser.feed(html or "")
    parser.close()
    lines = [line.strip() for line in "".join(parser.out).split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def get_rates(session=None) -> Dict[str, Any]:
    """Latest SGD exchange rates (exchangerate-api.com, same source as the website calculator)."""
    import os
    now = time.time()
    with _lock:
        if _rates_cache.get("at") and now - _rates_cache["at"] < RATES_TTL:
            return _rates_cache["value"]
    key = (os.getenv("EXCHANGERATE_API_KEY") or "").strip()
    url = (f"https://v6.exchangerate-api.com/v6/{key}/latest/SGD" if key
           else "https://open.er-api.com/v6/latest/SGD")
    response = (session or requests).get(url, timeout=15)
    data = response.json() if response.status_code == 200 else {}
    rates = data.get("conversion_rates") or data.get("rates") or {}
    if data.get("result") != "success" or not all(
        isinstance(rates.get(c), (int, float)) and rates.get(c) > 0 for c in PRICE_CURRENCIES if c != "SGD"
    ):
        raise IgImageError("汇率读取失败，请稍后再试")
    value = {
        "rates": {c: rates[c] for c in PRICE_CURRENCIES if c != "SGD"},
        "updated": data.get("time_last_update_utc") or "",
    }
    with _lock:
        _rates_cache.update(at=now, value=value)
    return value


def round_ten(value: float) -> int:
    # JavaScript's Math.round (halves go up), as on the website calculator
    import math
    return int(math.floor(value / 10 + 0.5) * 10)


def price_line(sgd: float, rates: Dict[str, float]) -> str:
    parts = []
    for currency in PRICE_CURRENCIES:
        amount = round_ten(sgd) if currency == "SGD" else round_ten(sgd * rates[currency] * PRICE_MARKUP)
        parts.append(f"{currency} {amount}")
    return " | ".join(parts)


def build_caption(prices: str, title: str, description: str) -> str:
    blocks = [prices, title, CAPTION_HEADER, description, CAPTION_FOOTER]
    return "\n\n".join(b.strip() for b in blocks if b and b.strip())
