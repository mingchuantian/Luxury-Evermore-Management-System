"""Item media (photos / videos in OSS): scan page, per-item shooting page, JSON API.

All roles may use it. Management may only reach items it owns. Nothing is
written to MongoDB; see luxury_app/media_store.py for where files live.
"""

import logging

from flask import Response, abort, jsonify, redirect, render_template, request, session, stream_with_context, url_for

from .. import model_photos
from ..auth import ALL_ROLES, ROLE_ADMIN, ROLE_MANAGEMENT, ROLE_STAFF, require_roles
from ..constants import OWNERSHIP_MANAGEMENT
from ..media_store import (
    BULK_DOWNLOAD,
    CATEGORIES,
    CATEGORY_KIND,
    SKU_RE,
    PREVIEW_PROCESS,
    THUMB_PROCESS,
    MediaNotConfigured,
    get_store,
    key_belongs_to,
    list_media,
    mark_model,
    model_files,
    model_index,
    rebuild_model_index,
    unmark_model_if_empty,
    file_token,
    plan_upload,
    zip_stream,
)

logger = logging.getLogger(__name__)


def register(app, items, management_items=None):
    real_items = management_items if management_items is not None else items

    def _english():
        return session.get("role") == ROLE_MANAGEMENT

    def _item_or_404(sku):
        """The item behind a SKU, if this user may see it."""
        sku = (sku or "").strip().upper()
        if not SKU_RE.fullmatch(sku):
            abort(404)
        projection = {"sku": 1, "name": 1, "brand": 1, "status": 1, "shopify_details": 1, "ownership": 1}
        if session.get("role") == ROLE_MANAGEMENT:
            item = real_items.find_one({"sku": sku, "ownership": OWNERSHIP_MANAGEMENT}, projection)
        else:
            item = items.find_one({"sku": sku}, projection)
        if not item:
            abort(404)
        return item

    def _store_or_error():
        store = get_store()
        error = store.configuration_error()
        return store, error

    def _json_error(message, status=400):
        return jsonify({"ok": False, "message": message}), status

    def _detail_url(sku):
        if session.get("role") == ROLE_MANAGEMENT:
            return url_for("management_item_detail", item_key=sku)
        return url_for("item_detail", item_key=sku)

    app.jinja_env.globals.setdefault("MEDIA_CATEGORIES", CATEGORIES)
    # For the media section on item detail pages.
    app.jinja_env.globals.setdefault("media_config_error", lambda: get_store().configuration_error())

    # ------------------------------------------------------------------ pages

    @app.get("/media")
    @require_roles(*ALL_ROLES)
    def media_scan_page():
        sku = (request.args.get("sku") or "").strip().upper()
        if sku:
            return redirect(url_for("media_item_page", sku=sku))
        return render_template("media_scan.html", english=_english())

    @app.get("/media/batch-model")
    @require_roles(*ALL_ROLES)
    def media_batch_model_page():
        _, error = _store_or_error()
        return render_template("media_batch_model.html", english=_english(), media_error=error,
                               can_push=_can_push(), is_admin=session.get("role") == ROLE_ADMIN)

    @app.post("/media/batch-check")
    @require_roles(*ALL_ROLES)
    def media_batch_check():
        """Which of these SKUs exist (and may be used by this user), with a short name."""
        body = request.get_json(silent=True) or {}
        skus = []
        for raw in body.get("skus") or []:
            sku = str(raw or "").strip().upper()
            if SKU_RE.fullmatch(sku) and sku not in skus:
                skus.append(sku)
        skus = skus[:500]
        by_sku = _items_by_sku(skus)
        results = {}
        for sku in skus:
            doc = by_sku.get(sku)
            results[sku] = ({"ok": True, "name": doc.get("name") or "", "brand": doc.get("brand") or "",
                             "status": doc.get("status") or "", "image": _main_image(doc)} if doc else {"ok": False})
        return jsonify({"ok": True, "results": results})

    def _items_by_sku(skus):
        projection = {"sku": 1, "name": 1, "brand": 1, "status": 1,
                      "shopify_details.featured_image": 1, "shopify_details.product_id": 1}
        if session.get("role") == ROLE_MANAGEMENT:
            found = real_items.find({"sku": {"$in": skus}, "ownership": OWNERSHIP_MANAGEMENT}, projection)
        else:
            found = items.find({"sku": {"$in": skus}}, projection)
        return {doc.get("sku"): doc for doc in found}

    def _main_image(doc, width=300):
        """The product's main photo on the website (Shopify CDN, resized by the CDN)."""
        url = ((doc or {}).get("shopify_details") or {}).get("featured_image") or ""
        if url and "cdn.shopify.com" in url:
            url += ("&" if "?" in url else "?") + f"width={width}"
        return url

    def _can_push():
        return session.get("role") in (ROLE_ADMIN, ROLE_STAFF)

    @app.get("/media/model-index")
    @require_roles(*ALL_ROLES)
    def media_model_index():
        """Items with on-body photos, newest first, with their Shopify status (one page)."""
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        per_page = 15
        page = max(1, request.args.get("page", 1, type=int))
        try:
            rows = model_index(store)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Listing on-body index failed")
            return _json_error(f"读取失败：{exc}", 502)
        by_sku = _items_by_sku([r["sku"] for r in rows])
        rows = [r for r in rows if r["sku"] in by_sku]          # also hides other owners' items from Management
        pages = max(1, -(-len(rows) // per_page))
        page = min(page, pages)
        shown = rows[(page - 1) * per_page: page * per_page]

        product_ids = [((by_sku[r["sku"]].get("shopify_details") or {}).get("product_id")) for r in shown]
        shopify_error = ""
        try:
            media_by_product = model_photos.product_media([p for p in product_ids if p])
        except Exception as exc:  # noqa: BLE001 - the list still works without Shopify
            logger.warning("Shopify status failed: %s", exc)
            media_by_product, shopify_error = {}, f"Shopify 状态读取失败：{exc}"

        out = []
        for row, product_id in zip(shown, product_ids):
            doc = by_sku[row["sku"]]
            media = media_by_product.get(product_id) if product_id and not shopify_error else None
            files = []
            for obj in model_files(store, row["sku"]):
                status = model_photos.photo_status(file_token(obj["key"]), product_id, media)
                files.append({"key": obj["key"], "size": obj["size"],
                              "name": obj["key"].rsplit("/", 1)[-1].split("-", 3)[-1],
                              "thumb": store.get_url(obj["key"], THUMB_PROCESS),
                              "preview": store.get_url(obj["key"], PREVIEW_PROCESS), **status})
            if not files:
                continue
            out.append({"sku": row["sku"], "at": row["at"], "name": doc.get("name") or "", "brand": doc.get("brand") or "",
                        "image": _main_image(doc), "on_shopify_product": bool(product_id),
                        "shopify_checked": media is not None, "files": files})
        return jsonify({"ok": True, "page": page, "pages": pages, "total": len(rows), "items": out,
                        "shopify_error": shopify_error, "can_push": _can_push()})

    @app.post("/media/model-index/rebuild")
    @require_roles(ROLE_ADMIN)
    def media_model_index_rebuild():
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        try:
            added = rebuild_model_index(store)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Rebuilding on-body index failed")
            return _json_error(f"扫描失败：{exc}", 502)
        return jsonify({"ok": True, "added": added})

    @app.post("/media/<sku>/shopify-push")
    @require_roles(ROLE_ADMIN, ROLE_STAFF)
    def media_shopify_push(sku):
        item = _item_or_404(sku)
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        body = request.get_json(silent=True) or {}
        keys = [str(k) for k in (body.get("keys") or [])][:10]
        product_id = (item.get("shopify_details") or {}).get("product_id")
        try:
            result = model_photos.push(store, item["sku"], product_id, keys)
        except model_photos.PushError as exc:
            return _json_error(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("Pushing on-body photos to Shopify failed for %s", item["sku"])
            return _json_error(f"传到 Shopify 失败：{exc}", 502)
        logger.info("On-body photos pushed to Shopify by %s: %s %s", session.get("username"), item["sku"], keys)
        return jsonify({"ok": True, **result})

    @app.get("/media/<sku>")
    @require_roles(*ALL_ROLES)
    def media_item_page(sku):
        item = _item_or_404(sku)
        _, error = _store_or_error()
        return render_template("media_item.html", item=item, english=_english(),
                               media_error=error, detail_url=_detail_url(item["sku"]))

    # ------------------------------------------------------------------ API

    @app.get("/media/<sku>/list")
    @require_roles(*ALL_ROLES)
    def media_list(sku):
        item = _item_or_404(sku)
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        try:
            return jsonify({"ok": True, **list_media(store, item["sku"], english=_english())})
        except Exception as exc:  # noqa: BLE001
            logger.exception("Listing media failed for %s", item["sku"])
            return _json_error(f"读取媒体失败：{exc}", 502)

    @app.post("/media/<sku>/upload-url")
    @require_roles(*ALL_ROLES)
    def media_upload_url(sku):
        item = _item_or_404(sku)
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        body = request.get_json(silent=True) or {}
        try:
            size = int(body.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        try:
            plan = plan_upload(store, item["sku"], body.get("category") or "", body.get("filename") or "",
                               body.get("content_type") or "", size)
        except ValueError as exc:
            return _json_error(str(exc))
        except MediaNotConfigured as exc:
            return _json_error(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Preparing upload failed for %s", item["sku"])
            return _json_error(f"准备上传失败：{exc}", 502)
        return jsonify({"ok": True, **plan})

    @app.post("/media/<sku>/complete")
    @require_roles(*ALL_ROLES)
    def media_complete(sku):
        item = _item_or_404(sku)
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        body = request.get_json(silent=True) or {}
        key, upload_id = body.get("key") or "", body.get("upload_id") or ""
        if not key_belongs_to(key, item["sku"]):
            return _json_error("文件不属于这件商品", 403)
        try:
            if upload_id:
                store.complete_multipart(key, upload_id)
            elif not store.exists(key):
                return _json_error("上传没有完成，请重试")
        except Exception as exc:  # noqa: BLE001
            logger.exception("Completing upload failed for %s", key)
            return _json_error(f"上传收尾失败：{exc}", 502)
        if key.split("/")[-2] == "model":
            try:
                mark_model(store, item["sku"])
            except Exception:  # noqa: BLE001 - only the "items with on-body photos" list is affected
                logger.warning("Marking on-body photos failed for %s", item["sku"], exc_info=True)
        return jsonify({"ok": True, "key": key})

    @app.post("/media/<sku>/abort")
    @require_roles(*ALL_ROLES)
    def media_abort(sku):
        item = _item_or_404(sku)
        store, error = _store_or_error()
        body = request.get_json(silent=True) or {}
        key, upload_id = body.get("key") or "", body.get("upload_id") or ""
        if error or not upload_id or not key_belongs_to(key, item["sku"]):
            return jsonify({"ok": True})
        try:
            store.abort_multipart(key, upload_id)
        except Exception:  # noqa: BLE001 - cleanup only
            logger.warning("Aborting multipart upload failed for %s", key, exc_info=True)
        return jsonify({"ok": True})

    @app.post("/media/<sku>/delete")
    @require_roles(*ALL_ROLES)
    def media_delete(sku):
        item = _item_or_404(sku)
        store, error = _store_or_error()
        if error:
            return _json_error(error, 503)
        body = request.get_json(silent=True) or {}
        key = body.get("key") or ""
        if not key_belongs_to(key, item["sku"]):
            return _json_error("文件不属于这件商品", 403)
        try:
            store.delete(key)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Deleting media failed for %s", key)
            return _json_error(f"删除失败：{exc}", 502)
        if key.split("/")[-2] == "model":
            try:
                unmark_model_if_empty(store, item["sku"])
            except Exception:  # noqa: BLE001
                logger.warning("Updating on-body index failed for %s", item["sku"], exc_info=True)
        logger.info("Media deleted by %s: %s", session.get("username"), key)
        return jsonify({"ok": True})

    @app.get("/media/<sku>/zip/<category>")
    @require_roles(*ALL_ROLES)
    def media_zip(sku, category):
        item = _item_or_404(sku)
        if category not in CATEGORY_KIND or category not in BULK_DOWNLOAD:
            abort(404)
        store, error = _store_or_error()
        if error:
            return error, 503
        filename = f"{item['sku']}_{category}.zip"
        return Response(
            stream_with_context(zip_stream(store, item["sku"], category)),
            mimetype="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{filename}"',
                     "X-Accel-Buffering": "no", "Cache-Control": "no-store"},
        )
