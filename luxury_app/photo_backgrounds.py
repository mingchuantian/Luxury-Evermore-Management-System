"""批量换首图背景: find website products and download their photos as the original files.

Purpose: many products still show an old or white/transparent first-photo background. This
feature lists the website (Shopify) products with their status and photos, and downloads the
photos so they can be re-done on a computer with the current background.

Quality: every photo is the exact file that was uploaded to Shopify (MediaImage.originalSource),
byte for byte — never resized or re-encoded. Those links are signed and expire after about
5 minutes, so each product is looked up again right before its photos are downloaded. If the
original link fails, the CDN copy is used (no size parameters, and an Accept header that keeps
the stored format instead of WebP/AVIF).

Nothing is written to the database or to OSS: listings come from Shopify on request, photos are
streamed from Shopify into the zip the browser is downloading. The system status shown next to
each product is read from `items` (by SKU), read-only.
"""

import csv
import io
import logging
import os
import re
import time
import zipfile
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional
from urllib.parse import unquote, urlparse

import requests

from .constants import STATUS_ZH
from .shopify_maintenance import shopify_gql

log = logging.getLogger(__name__)

PAGE_SIZE = 40
MAX_PRODUCTS_PER_ZIP = 100
DOWNLOAD_TIMEOUT = 60
# For the CDN fallback: ask for the stored file itself, never a WebP/AVIF re-encode.
CDN_HEADERS = {"Accept": "image/png,image/jpeg;q=0.9,image/*;q=0.1"}
SKU_SHAPE = re.compile(r"^[A-Za-z0-9]{7}$")

SHOPIFY_STATUS_ZH = {"ACTIVE": "在售", "DRAFT": "草稿", "ARCHIVED": "归档", "UNLISTED": "不公开"}
STATUS_FILTERS = {"active": "status:active", "draft": "status:draft", "archived": "status:archived", "all": ""}

LIST_QUERY = """
query($first: Int!, $after: String, $q: String) {
  products(first: $first, after: $after, query: $q, sortKey: UPDATED_AT, reverse: true) {
    nodes {
      id title status handle totalInventory updatedAt
      variants(first: 5) { nodes { sku } }
      mediaCount { count }
      media(first: 1) {
        nodes { ... on MediaImage { image { thumb: url(transform: {maxWidth: 400}) } } }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

PRODUCT_QUERY = """
query($id: ID!) {
  product(id: $id) {
    id title status handle totalInventory
    variants(first: 10) { nodes { sku } }
    media(first: 100) {
      nodes {
        mediaContentType
        ... on MediaImage {
          id
          image { url width height altText thumb: url(transform: {maxWidth: 400}) }
          originalSource { url fileSize }
        }
      }
    }
  }
}
"""


class PhotoError(RuntimeError):
    """A problem the person can act on (shown as is)."""


# ------------------------------------------------------------------ helpers
def short_id(gid: str) -> str:
    return str(gid).rsplit("/", 1)[-1]


def _sku_of(product: Dict[str, Any]) -> str:
    skus = [(v.get("sku") or "").strip() for v in (product.get("variants") or {}).get("nodes") or []]
    skus = [s for s in skus if s]
    return next((s for s in skus if SKU_SHAPE.match(s)), skus[0] if skus else "")


def admin_url(product_id: str) -> str:
    shop = (os.getenv("SHOPIFY_SHOP") or "").split(".")[0]
    return f"https://admin.shopify.com/store/{shop}/products/{short_id(product_id)}" if shop else ""


def search_query(status: str, text: str) -> str:
    parts = []
    if STATUS_FILTERS.get(status):
        parts.append(STATUS_FILTERS[status])
    text = re.sub(r"[^\w\s\-]", " ", text or "", flags=re.UNICODE).strip()
    if text:
        parts.append(f"sku:{text}" if SKU_SHAPE.match(text) else text)
    return " ".join(parts)


def system_statuses(items, skus: Iterable[str]) -> Dict[str, str]:
    """SKU -> the inventory status in this system (Chinese label), read-only."""
    skus = sorted({s for s in skus if s})
    if not skus or items is None:
        return {}
    found = {}
    for doc in items.find({"sku": {"$in": skus}}, {"sku": 1, "status": 1}):
        status = doc.get("status") or ""
        found[doc.get("sku")] = STATUS_ZH.get(status, status)
    return found


def safe_base(product: Dict[str, Any]) -> str:
    base = product.get("sku") or product.get("handle") or short_id(product.get("id", "")) or "product"
    return re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-") or "product"


def _extension(*urls: str) -> str:
    for url in urls:
        path = unquote(urlparse(url or "").path).lower()
        match = re.search(r"\.(jpe?g|png|webp|gif|heic|tiff?)$", path)
        if match:
            return "jpg" if match.group(1) == "jpeg" else match.group(1)
    return "jpg"


def original_name(url: str) -> str:
    return unquote(urlparse(url or "").path.rsplit("/", 1)[-1])


# ------------------------------------------------------------------ Shopify
def list_products(status: str = "active", text: str = "", after: str = "", items=None,
                  gql: Optional[Callable] = None) -> Dict[str, Any]:
    gql = gql or shopify_gql
    data = gql(LIST_QUERY, {"first": PAGE_SIZE, "after": after or None, "q": search_query(status, text) or None})
    block = data.get("products") or {}
    rows = []
    for p in block.get("nodes") or []:
        first = ((p.get("media") or {}).get("nodes") or [{}])
        thumb = ((first[0] if first else {}).get("image") or {}).get("thumb") or ""
        rows.append({
            "id": short_id(p.get("id", "")), "title": p.get("title") or "", "handle": p.get("handle") or "",
            "sku": _sku_of(p), "status": p.get("status") or "",
            "status_zh": SHOPIFY_STATUS_ZH.get(p.get("status") or "", p.get("status") or ""),
            "inventory": p.get("totalInventory"), "image_count": ((p.get("mediaCount") or {}).get("count")) or 0,
            "thumb": thumb, "admin_url": admin_url(p.get("id", "")), "updated_at": p.get("updatedAt") or "",
        })
    statuses = system_statuses(items, [r["sku"] for r in rows])
    for r in rows:
        r["system_status"] = statuses.get(r["sku"], "")
    page = block.get("pageInfo") or {}
    return {"products": rows, "next": page.get("endCursor") if page.get("hasNextPage") else None}


def load_product(product_id: str, gql: Optional[Callable] = None) -> Dict[str, Any]:
    """A product with every photo in website order, with fresh original-file links."""
    gql = gql or shopify_gql
    pid = short_id(product_id)
    if not pid.isdigit():
        raise PhotoError("商品编号不对")
    product = (gql(PRODUCT_QUERY, {"id": f"gid://shopify/Product/{pid}"}) or {}).get("product")
    if not product:
        raise PhotoError("Shopify 上找不到这个商品")
    info = {
        "id": pid, "title": product.get("title") or "", "handle": product.get("handle") or "",
        "sku": _sku_of(product), "status": product.get("status") or "",
        "status_zh": SHOPIFY_STATUS_ZH.get(product.get("status") or "", product.get("status") or ""),
        "inventory": product.get("totalInventory"), "admin_url": admin_url(pid), "images": [],
    }
    base = safe_base(info)
    for node in (product.get("media") or {}).get("nodes") or []:
        image = node.get("image") or {}
        if node.get("mediaContentType") != "IMAGE" or not image.get("url"):
            continue                                        # videos and 3D models are not photos
        source = node.get("originalSource") or {}
        index = len(info["images"]) + 1
        ext = _extension(source.get("url"), image.get("url"))
        info["images"].append({
            "index": index, "original_url": source.get("url") or "", "cdn_url": image["url"],
            "thumb": image.get("thumb") or image["url"], "width": image.get("width") or 0,
            "height": image.get("height") or 0, "file_size": source.get("fileSize") or 0,
            "alt": image.get("altText") or "", "original_name": original_name(image["url"]),
            "file_name": f"{base}_{index:02d}.{ext}",
        })
    return info


def fetch_original(image: Dict[str, Any], session=None) -> bytes:
    """The uploaded file itself; the CDN copy only if that link fails."""
    http = session or requests
    if image.get("original_url"):
        try:
            response = http.get(image["original_url"], timeout=DOWNLOAD_TIMEOUT)
            if response.status_code == 200 and response.content:
                expected = image.get("file_size") or 0
                if expected and len(response.content) != expected:
                    log.warning("Original %s: got %s bytes, Shopify says %s", image["file_name"],
                                len(response.content), expected)
                return response.content
            log.warning("Original %s: HTTP %s, using the CDN copy", image["file_name"], response.status_code)
        except requests.RequestException as exc:
            log.warning("Original %s failed (%s), using the CDN copy", image["file_name"], exc)
    response = http.get(image["cdn_url"], timeout=DOWNLOAD_TIMEOUT, headers=CDN_HEADERS)
    if response.status_code != 200:
        raise PhotoError(f"下载图片失败（HTTP {response.status_code}）：{image['file_name']}")
    return response.content


# ------------------------------------------------------------------ zip
MANIFEST_HEADER = ["SKU", "标题", "Shopify状态", "库存数量", "系统状态", "图片序号", "文件名", "宽", "高",
                   "文件大小(字节)", "Shopify原文件名", "Shopify后台"]


class _Sink:
    """Write-only file object whose bytes are handed to the response as they come."""

    def __init__(self):
        self.buffer, self.position = bytearray(), 0

    def write(self, data):
        self.buffer.extend(data)
        self.position += len(data)
        return len(data)

    def tell(self):
        return self.position

    def flush(self):
        pass

    def take(self) -> bytes:
        data = bytes(self.buffer)
        self.buffer.clear()
        return data


def zip_stream(product_ids: List[str], first_only: bool = False, items=None, gql: Optional[Callable] = None,
               fetch: Optional[Callable] = None) -> Iterator[bytes]:
    """Zip: one folder per product (SKU or handle) with its photos in website order, plus
    manifest.csv (one row per photo). Products that fail are listed in 下载失败.txt."""
    fetch = fetch or fetch_original
    sink = _Sink()
    rows: List[List[Any]] = []
    failures: List[str] = []
    stamp = time.localtime()[:6]
    with zipfile.ZipFile(sink, mode="w", compression=zipfile.ZIP_STORED) as archive:
        used = set()
        for pid in product_ids[:MAX_PRODUCTS_PER_ZIP]:
            try:
                info = load_product(pid, gql=gql)
            except Exception as exc:  # noqa: BLE001 - one bad product never stops the zip
                failures.append(f"商品 {pid}：{exc}")
                continue
            status = system_statuses(items, [info["sku"]]).get(info["sku"], "")
            folder = safe_base(info)
            while folder in used:
                folder += "_"
            used.add(folder)
            images = info["images"][:1] if first_only else info["images"]
            if not images:
                failures.append(f"{folder}：网站上没有图片")
            for image in images:
                try:
                    data = fetch(image)
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{folder}/{image['file_name']}：{exc}")
                    continue
                archive.writestr(zipfile.ZipInfo(f"{folder}/{image['file_name']}", date_time=stamp), data)
                rows.append([info["sku"], info["title"], info["status_zh"], info["inventory"], status,
                             image["index"], f"{folder}/{image['file_name']}", image["width"], image["height"],
                             len(data), image["original_name"], info["admin_url"]])
                yield sink.take()
        manifest = io.StringIO()
        writer = csv.writer(manifest)
        writer.writerow(MANIFEST_HEADER)
        writer.writerows(rows)
        archive.writestr(zipfile.ZipInfo("manifest.csv", date_time=stamp), "﻿" + manifest.getvalue())
        if failures:
            archive.writestr(zipfile.ZipInfo("下载失败.txt", date_time=stamp), "\n".join(failures) + "\n")
        if len(product_ids) > MAX_PRODUCTS_PER_ZIP:
            archive.writestr(zipfile.ZipInfo("说明.txt", date_time=stamp),
                             f"一次最多 {MAX_PRODUCTS_PER_ZIP} 件，这个压缩包只含前 {MAX_PRODUCTS_PER_ZIP} 件。\n")
    yield sink.take()
