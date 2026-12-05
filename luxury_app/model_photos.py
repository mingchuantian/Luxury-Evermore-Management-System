"""On-body photos (OSS category "model") and Shopify.

Whether a photo is on Shopify is read from Shopify itself, so nothing is stored:
each stored file name starts with a unique token (timestamp + random, e.g.
20261205-101500-a1b2c3) and Shopify keeps the file name of an image it fetched,
so a product image whose URL contains the token is that photo. Images pushed in
the last hours are also remembered in memory, because Shopify only shows the URL
once it has finished processing the image.

Pushing adds the original (or, if Shopify would refuse it, a copy that fits its
20 MB / 20 MP limit) to the product and moves it to the second position.
"""

import logging
import threading
import time
from typing import Any, Dict, List, Optional

from . import media_store as ms
from .shopify_maintenance import shopify_gql

logger = logging.getLogger(__name__)

STATUS_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Product {
      id
      media(first: 40) { nodes { id status ... on MediaImage { image { url } } } }
    }
  }
}
"""

PUSH_MUTATION = """
mutation($product: ProductUpdateInput!, $media: [CreateMediaInput!]) {
  productUpdate(product: $product, media: $media) {
    product { id media(first: 100) { nodes { id status } } }
    userErrors { field message }
  }
}
"""

REORDER_MUTATION = """
mutation($id: ID!, $moves: [MoveInput!]!) {
  productReorderMedia(id: $id, moves: $moves) {
    job { id }
    mediaUserErrors { field message }
  }
}
"""

STATUS_CHUNK = 10
RECENT_SECONDS = 3 * 3600

_lock = threading.Lock()
_recent: Dict[str, Dict[str, Any]] = {}     # token -> {"product_id", "media_id", "at"}


class PushError(RuntimeError):
    pass


def _remember(token: str, product_id: str, media_id: str) -> None:
    with _lock:
        now = time.time()
        for old in [t for t, v in _recent.items() if now - v["at"] > RECENT_SECONDS]:
            _recent.pop(old, None)
        _recent[token] = {"product_id": product_id, "media_id": media_id, "at": now}


def _clear_for_tests() -> None:
    with _lock:
        _recent.clear()


def product_media(product_ids: List[str], gql=None) -> Dict[str, List[Dict[str, Any]]]:
    """product id -> its media in order: [{"id", "status", "url"}]."""
    gql = gql or shopify_gql
    out: Dict[str, List[Dict[str, Any]]] = {}
    ids = [pid for pid in dict.fromkeys(product_ids) if pid]
    for start in range(0, len(ids), STATUS_CHUNK):
        data = gql(STATUS_QUERY, {"ids": ids[start:start + STATUS_CHUNK]})
        for node in data.get("nodes") or []:
            if not node or not node.get("id"):
                continue
            out[node["id"]] = [
                {"id": m.get("id"), "status": m.get("status"), "url": ((m.get("image") or {}).get("url") or "")}
                for m in (node.get("media") or {}).get("nodes") or []
            ]
    return out


def photo_status(token: str, product_id: Optional[str], media: Optional[List[Dict[str, Any]]]) -> Dict[str, Any]:
    """{"on_shopify": bool, "position": 1-based or None, "processing": bool}"""
    if not product_id or media is None or not token:
        return {"on_shopify": False, "position": None, "processing": False}
    for index, item in enumerate(media):
        if token in (item.get("url") or "").lower():
            return {"on_shopify": True, "position": index + 1, "processing": False}
    with _lock:
        recent = _recent.get(token)
    if recent and recent["product_id"] == product_id:
        for index, item in enumerate(media):
            if item.get("id") == recent["media_id"]:
                return {"on_shopify": True, "position": index + 1,
                        "processing": (item.get("status") or "") != "READY"}
    return {"on_shopify": False, "position": None, "processing": False}


def shopify_source_url(store, key: str) -> str:
    """URL Shopify fetches the photo from: the original when Shopify accepts it as is."""
    try:
        info = store.image_info(key)
    except Exception:  # noqa: BLE001 - unknown size: send the original and let Shopify judge
        logger.warning("image/info failed for %s", key, exc_info=True)
        return store.get_url(key)
    process = ms.shopify_process(info)
    return store.get_url(key, process) if process else store.get_url(key)


def push(store, sku: str, product_id: str, keys: List[str], gql=None) -> Dict[str, Any]:
    """Add these on-body photos to the Shopify product, starting at the second position."""
    gql = gql or shopify_gql
    if not product_id:
        raise PushError("这件商品没有关联 Shopify 商品")
    keys = [k for k in dict.fromkeys(keys) if ms.key_belongs_to(k, sku) and k.split("/")[-2] == "model"]
    if not keys:
        raise PushError("没有可上传的上身图")
    before = product_media([product_id], gql=gql).get(product_id)
    if before is None:
        raise PushError("Shopify 上找不到这件商品")
    existing = {m["id"] for m in before}

    media = [{"originalSource": shopify_source_url(store, key), "mediaContentType": "IMAGE", "alt": ""}
             for key in keys]
    data = gql(PUSH_MUTATION, {"product": {"id": product_id}, "media": media})
    result = data.get("productUpdate") or {}
    errors = [e.get("message") for e in result.get("userErrors") or [] if e.get("message")]
    if errors:
        raise PushError("Shopify：" + "；".join(errors))
    after = ((result.get("product") or {}).get("media") or {}).get("nodes") or []
    new_ids = [m["id"] for m in after if m.get("id") and m["id"] not in existing]
    if len(new_ids) != len(keys):
        logger.warning("Expected %s new media on %s, found %s", len(keys), product_id, len(new_ids))

    for key, media_id in zip(keys, new_ids):
        _remember(ms.file_token(key), product_id, media_id)

    reorder_error = ""
    if new_ids and existing:            # with no other photo it is already first; nothing to move
        moves = [{"id": media_id, "newPosition": str(1 + i)} for i, media_id in enumerate(new_ids)]
        try:
            reorder = gql(REORDER_MUTATION, {"id": product_id, "moves": moves}).get("productReorderMedia") or {}
            problems = [e.get("message") for e in reorder.get("mediaUserErrors") or [] if e.get("message")]
            reorder_error = "；".join(problems)
        except Exception as exc:  # noqa: BLE001 - the photos are on Shopify; only the order failed
            reorder_error = str(exc)
        if reorder_error:
            logger.warning("Reorder failed on %s: %s", product_id, reorder_error)
    return {"added": len(new_ids), "reorder_error": reorder_error}
