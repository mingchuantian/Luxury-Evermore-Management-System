"""New Shopify products from 批量图传 Shopify ("同时创建商品").

The photos of one bag are followed by a photo of its QR tag (luxuryevermore.com/<SKU>). The browser
reads the QR codes, uploads the bag photos to Shopify Files as usual (in order), then asks the server
to create one product per bag:

    title = SKU, the single variant's SKU = SKU, status = DRAFT,
    stock tracked, 1 available at the shop's location (the one that fulfils online orders),
    images = that bag's photos, in the order they were chosen (the QR photo itself is not uploaded).

By the shop's workflow a bag uploaded this way has never been on Shopify, so an existing product with
the same SKU is an error: the browser checks every SKU before uploading anything and stops if one is
already on Shopify; the server checks again right before creating each product.

Nothing is written to our database: the hourly Shopify sync picks the new product up like any other.
"""

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List

from .shopify_files import file_statuses
from .shopify_maintenance import admin_product_url, shopify_gql

SKU_RE = re.compile(r"^[A-Z0-9]{7}$")         # current SKUs: exactly 7 letters/digits
MAX_IMAGES = 100
LOOKUP_CHUNK = 25
READY_WAIT_SECONDS = 40
OWN_RETRY_MINUTES = 15

VARIANTS_BY_SKU = """
query ListingSkus($q: String!) {
  productVariants(first: 100, query: $q) {
    nodes { sku product { id title status createdAt } }
  }
}
"""

LOCATIONS = """
query ListingLocations {
  locations(first: 20, includeInactive: false) { nodes { id name fulfillsOnlineOrders } }
}
"""

PRODUCT_SET = """
mutation CreateListing($input: ProductSetInput!) {
  productSet(input: $input, synchronous: true) {
    product { id title status media(first: 1) { nodes { id } } }
    userErrors { field message code }
  }
}
"""


class ListingError(RuntimeError):
    pass


class DuplicateSku(ListingError):
    """A product with this SKU is already on Shopify: the batch must stop."""

    def __init__(self, sku: str, product: Dict[str, Any]):
        super().__init__(f"Shopify 上已经有 SKU {sku} 的商品：{product.get('title') or ''}")
        self.sku, self.product = sku, product


class NotReady(ListingError):
    """Shopify is still processing some photos; try again in a moment."""


def clean_sku(value: Any) -> str:
    sku = str(value or "").strip().upper()
    if not SKU_RE.match(sku):
        raise ValueError("SKU 格式不对（应为 7 位字母或数字）")
    return sku


def existing_products(skus: Iterable[str], gql=None) -> Dict[str, Dict[str, Any]]:
    """SKU -> the Shopify product that already carries it (exact SKU match, any status)."""
    gql = gql or shopify_gql
    wanted = list(dict.fromkeys(clean_sku(s) for s in skus))
    found: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(wanted), LOOKUP_CHUNK):
        chunk = wanted[start:start + LOOKUP_CHUNK]
        data = gql(VARIANTS_BY_SKU, {"q": " OR ".join(f"sku:{sku}" for sku in chunk)})
        for node in ((data.get("productVariants") or {}).get("nodes") or []):
            sku = str(node.get("sku") or "").strip().upper()
            product = node.get("product") or {}
            if sku in chunk and product.get("id") and sku not in found:
                found[sku] = {"id": product["id"], "title": product.get("title") or "",
                              "status": product.get("status") or "", "created_at": product.get("createdAt") or "",
                              "admin_url": admin_product_url(product["id"])}
    return found


_location_id = None


def stock_location(gql=None) -> str:
    """Where the new bag's 1 piece is stocked: the active location that fulfils online orders
    (the shop has one: International Plaza). Looked up once per process."""
    global _location_id
    if _location_id:
        return _location_id
    nodes = ((gql or shopify_gql)(LOCATIONS, {}).get("locations") or {}).get("nodes") or []
    online = [n for n in nodes if n.get("fulfillsOnlineOrders")] or nodes
    if not online:
        raise ListingError("Shopify 上找不到库存地点")
    _location_id = online[0]["id"]
    return _location_id


def _made_by_our_earlier_try(sku: str, product: Dict[str, Any]) -> bool:
    """On a retry after a lost answer: is this the product our first try created?"""
    try:
        created = datetime.fromisoformat(product.get("created_at", "").replace("Z", "+00:00"))
    except ValueError:
        return False
    recent = datetime.now(timezone.utc) - created < timedelta(minutes=OWN_RETRY_MINUTES)
    return recent and product.get("title") == sku and product.get("status") == "DRAFT"


def _wait_until_ready(file_ids: List[str], statuses=None, sleep=time.sleep, wait_seconds=READY_WAIT_SECONDS) -> None:
    statuses = statuses or file_statuses
    deadline = time.monotonic() + wait_seconds
    while True:
        found = statuses(file_ids)
        failed = [fid for fid in file_ids if found.get(fid) == "FAILED"]
        if failed:
            raise ListingError(f"Shopify 处理失败的图片有 {len(failed)} 张")
        if all(found.get(fid) == "READY" for fid in file_ids):
            return
        if time.monotonic() >= deadline:
            raise NotReady("Shopify 还在处理这组图片，稍后会自动再试")
        sleep(2)


def create_listing(sku: Any, file_ids: Any, retry: bool = False, gql=None, statuses=None,
                   sleep=time.sleep) -> Dict[str, Any]:
    """Create the draft product for one bag. Returns {"product_id", "admin_url", "images", "existed"}."""
    gql = gql or shopify_gql
    sku = clean_sku(sku)
    if not isinstance(file_ids, list) or not file_ids or len(file_ids) > MAX_IMAGES:
        raise ValueError(f"每个商品需要 1–{MAX_IMAGES} 张图片")
    ids = [str(i) for i in file_ids]
    if any(not i.startswith("gid://shopify/") for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("图片编号不对")

    existing = existing_products([sku], gql=gql).get(sku)
    if existing:
        if retry and _made_by_our_earlier_try(sku, existing):
            return {"product_id": existing["id"], "admin_url": existing["admin_url"], "images": len(ids),
                    "existed": True}
        raise DuplicateSku(sku, existing)

    _wait_until_ready(ids, statuses=statuses, sleep=sleep)
    location = stock_location(gql)
    data = gql(PRODUCT_SET, {"input": {
        "title": sku,
        "status": "DRAFT",
        "productOptions": [{"name": "Title", "values": [{"name": "Default Title"}]}],
        "variants": [{"optionValues": [{"optionName": "Title", "name": "Default Title"}], "sku": sku,
                      "inventoryItem": {"tracked": True},
                      "inventoryQuantities": [{"locationId": location, "name": "available", "quantity": 1}]}],
        "files": [{"id": fid} for fid in ids],
    }})
    payload = data.get("productSet") or {}
    errors = [e.get("message") for e in payload.get("userErrors") or [] if e.get("message")]
    if errors:
        raise ListingError("Shopify 没有创建商品：" + "; ".join(errors)[:600])
    product = payload.get("product") or {}
    if not product.get("id"):
        raise ListingError("Shopify 没有返回新商品")
    return {"product_id": product["id"], "admin_url": admin_product_url(product["id"]), "images": len(ids),
            "existed": False}


def lookup_in_system(items, skus: Iterable[str]) -> List[str]:
    """SKUs not found in our inventory (only a warning: the listing is still created)."""
    wanted = list(dict.fromkeys(skus))
    if items is None or not wanted:
        return []
    known = {doc.get("sku") for doc in items.find({"sku": {"$in": wanted}}, {"sku": 1, "_id": 0})}
    return [s for s in wanted if s not in known]
