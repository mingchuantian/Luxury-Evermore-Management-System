"""生成 Telegram 图: main photos of the newest "Available" products with their prices on them.

Products come from the Shopify collection "Available Items" (handle "available"),
in the collection's own order. The price printed is the website's Bank Transfer
Price (product metafield custom.sgd_price); USD and EUR are worked out exactly as
on the website price calculator (rate x 1.015, rounded to 10).

Nothing is stored. The main photo is downloaded as the original file and saved
as PNG after the text is drawn, so the photo itself loses nothing.
"""

import io
import os
import time
import zipfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

from . import ig_images as ig
from .shopify_maintenance import shopify_gql

COLLECTION_HANDLE = (os.getenv("TELEGRAM_COLLECTION_HANDLE") or "available").strip()
PAGE_SIZE = 20
FONT_PATH = os.path.join(os.path.dirname(__file__), "fonts", "Figtree-ExtraBold.ttf")
TEXT_COLOR = (83, 55, 32)
CURRENCIES = ("SGD", "USD", "EUR")

# Layout measured on the hand-made example (1080 x 1350): three centred lines,
# centre at x=704, first line's capitals from y=262, capitals 50 px high, 83.5 px apart.
REF_WIDTH, REF_HEIGHT = 1080, 1350
CENTER_X = 704 / REF_WIDTH
FIRST_TOP = 262 / REF_HEIGHT
CAP_HEIGHT = 50 / REF_WIDTH
LINE_PITCH = 83.5 / REF_WIDTH
FONT_PER_CAP = 71 / 50          # Figtree ExtraBold: font size giving that capital height

QUERY_COLLECTION = """
query($q: String!) { collections(first: 1, query: $q) { nodes { id title handle } } }
"""

QUERY_PRODUCTS = """
query($id: ID!, $first: Int!, $after: String) {
  collection(id: $id) {
    title
    products(first: $first, after: $after, sortKey: COLLECTION_DEFAULT) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id title handle status totalInventory
        featuredMedia { preview { image { url width height } } }
        transferPrice: metafield(namespace: "custom", key: "sgd_price") { value }
        variants(first: 5) { nodes { sku } }
      }
    }
  }
}
"""

QUERY_PRODUCT = """
query($id: ID!) {
  product(id: $id) {
    id title handle status totalInventory
    featuredMedia { preview { image { url width height } } }
    transferPrice: metafield(namespace: "custom", key: "sgd_price") { value }
    variants(first: 5) { nodes { sku } }
  }
}
"""

_collection_cache: Dict[str, Any] = {}
_products: Dict[str, Tuple[float, Dict[str, Any]]] = {}
PRODUCT_TTL = 600


def _short_id(gid: str) -> str:
    return str(gid).rsplit("/", 1)[-1]


def collection_id(gql=None) -> Tuple[str, str]:
    gql = gql or shopify_gql
    hit = _collection_cache.get(COLLECTION_HANDLE)
    if hit:
        return hit
    data = gql(QUERY_COLLECTION, {"q": f'handle:"{COLLECTION_HANDLE}"'})
    nodes = [n for n in (data.get("collections") or {}).get("nodes") or [] if n.get("handle") == COLLECTION_HANDLE]
    if not nodes:
        raise ig.IgImageError(f"Shopify 上找不到 collection「{COLLECTION_HANDLE}」")
    _collection_cache[COLLECTION_HANDLE] = (nodes[0]["id"], nodes[0].get("title") or COLLECTION_HANDLE)
    return _collection_cache[COLLECTION_HANDLE]


def _price(value) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _row(node: Dict[str, Any]) -> Dict[str, Any]:
    image = ((node.get("featuredMedia") or {}).get("preview") or {}).get("image") or {}
    skus = [(v.get("sku") or "").strip() for v in (node.get("variants") or {}).get("nodes") or []]
    skus = [s for s in skus if s]
    return {
        "id": _short_id(node.get("id")),
        "title": node.get("title") or "",
        "handle": node.get("handle") or "",
        "status": node.get("status") or "",
        "inventory": node.get("totalInventory"),
        "sku": next((s for s in skus if ig.SKU_SHAPE.match(s)), skus[0] if skus else ""),
        "image": image.get("url") or "",
        "width": image.get("width") or 0,
        "height": image.get("height") or 0,
        "price": _price((node.get("transferPrice") or {}).get("value")),
    }


def get_product(pid: str, gql=None) -> Dict[str, Any]:
    pid = _short_id(pid)
    hit = _products.get(pid)
    if hit and time.time() - hit[0] < PRODUCT_TTL:
        return hit[1]
    gql = gql or shopify_gql
    node = gql(QUERY_PRODUCT, {"id": f"gid://shopify/Product/{pid}"}).get("product")
    if not node:
        raise ig.IgImageError("Shopify 上找不到这个商品")
    row = _row(node)
    _products[pid] = (time.time(), row)
    return row


def list_products(after: Optional[str] = None, gql=None) -> Dict[str, Any]:
    gql = gql or shopify_gql
    cid, title = collection_id(gql=gql)
    data = gql(QUERY_PRODUCTS, {"id": cid, "first": PAGE_SIZE, "after": after or None})
    products = ((data.get("collection") or {}).get("products") or {})
    rows = [_row(node) for node in products.get("nodes") or []]
    now = time.time()
    for row in rows:
        _products[row["id"]] = (now, row)
    info = products.get("pageInfo") or {}
    return {"collection": title, "products": rows,
            "next": info.get("endCursor") if info.get("hasNextPage") else None}


def prices(sgd: float, rates: Dict[str, float]) -> List[str]:
    """['SGD 3250', 'USD 2550', 'EUR 2350'] — same rounding as the website calculator."""
    lines = []
    for currency in CURRENCIES:
        amount = ig.round_ten(sgd) if currency == "SGD" else ig.round_ten(sgd * rates[currency] * ig.PRICE_MARKUP)
        lines.append(f"{currency} {amount}")
    return lines


MAX_SHIFT = 1000      # px on a 1080-wide photo


def clamp_shift(value) -> int:
    try:
        return max(-MAX_SHIFT, min(MAX_SHIFT, int(float(value))))
    except (TypeError, ValueError):
        return 0


def render(data: bytes, lines: List[str], preview_width: Optional[int] = None,
           shift: Tuple[int, int] = (0, 0)) -> Tuple[bytes, str]:
    """Draw the price lines on the photo. Full size: lossless PNG; preview: small JPEG.

    shift = (right, down) in pixels of a 1080-wide photo, from the hand-tuned spot.
    """
    from PIL import Image, ImageDraw, ImageFont
    image, _, icc = ig._open(data)
    if preview_width and image.width > preview_width:
        image = image.resize((preview_width, max(1, round(image.height * preview_width / image.width))), Image.LANCZOS)
    width, height = image.size
    cap = CAP_HEIGHT * width
    font = ImageFont.truetype(FONT_PATH, max(8, round(cap * FONT_PER_CAP)))
    draw = ImageDraw.Draw(image)
    unit = width / REF_WIDTH
    x = CENTER_X * width + shift[0] * unit
    for index, text in enumerate(lines):
        baseline = FIRST_TOP * height + shift[1] * unit + cap + index * LINE_PITCH * width
        draw.text((x, baseline), text, font=font, fill=TEXT_COLOR, anchor="ms")
    if preview_width:
        return ig._jpeg(image, icc), "jpg"
    return ig._png(image, icc), "png"


def file_name(index: int, product: Dict[str, Any]) -> str:
    base = product.get("sku") or product.get("handle") or product.get("id")
    base = "".join(c if c.isalnum() or c in "-_" else "-" for c in base).strip("-") or "photo"
    return f"{index + 1:02d}_{base}.png"


def zip_stream(entries: List[Tuple[Dict[str, Any], List[str], Tuple[int, int]]], fetch=None) -> Iterator[bytes]:
    from .media_store import _ZipSink
    fetch = fetch or ig.fetch_bytes
    sink = _ZipSink()
    with zipfile.ZipFile(sink, mode="w", compression=zipfile.ZIP_STORED) as archive:
        for index, (product, lines, shift) in enumerate(entries):
            data, _ = render(fetch(product["image"]), lines, shift=shift)
            archive.writestr(zipfile.ZipInfo(file_name(index, product), date_time=time.localtime()[:6]), data)
            yield sink.take()
    yield sink.take()
