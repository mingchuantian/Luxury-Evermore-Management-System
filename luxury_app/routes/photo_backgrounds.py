"""批量换首图背景 (tools site, Admin): website products and their original photo files.

/photo-backgrounds                             the page (filter, pick products, download)
/photo-backgrounds/api/products                GET  ?status=active|draft|archived|all&q=&after=  → one page
/photo-backgrounds/api/products/<id>           GET  every photo of one product (thumbnails, sizes)
/photo-backgrounds/p/<id>/img/<n>              GET  photo n (1 = first photo) as the original file
/photo-backgrounds/p/<id>/zip                  GET  all photos of one product (?first=1: first photo only)
/photo-backgrounds/zip                         POST ids=<id,id,…>&first=0|1 → one zip for many products

Business logic: luxury_app/photo_backgrounds.py. Reads Shopify and `items` (status only); writes nothing.
"""

import logging
import time

from flask import Response, jsonify, render_template, request, stream_with_context

from .. import photo_backgrounds as pb
from ..auth import ROLE_ADMIN, require_roles
from ..shopify_maintenance import ShopifyAuthenticationError, ShopifyConfigurationError

log = logging.getLogger(__name__)


def _attachment(name: str) -> str:
    return f'attachment; filename="{name}"'


def register(app, items):
    def _api(fn):
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except pb.PhotoError as exc:
                return jsonify({"ok": False, "message": str(exc)}), 400
            except (ShopifyConfigurationError, ShopifyAuthenticationError) as exc:
                return jsonify({"ok": False, "message": f"连不上 Shopify：{exc}"}), 503
            except Exception:  # noqa: BLE001
                log.exception("批量换首图背景 failed")
                return jsonify({"ok": False, "message": "Shopify 暂时没有回应，请再试一次"}), 502
        wrapper.__name__ = fn.__name__
        return wrapper

    @app.get("/photo-backgrounds")
    @require_roles(ROLE_ADMIN)
    def photo_backgrounds_page():
        return render_template("photo_backgrounds.html", max_per_zip=pb.MAX_PRODUCTS_PER_ZIP)

    @app.get("/photo-backgrounds/api/products")
    @require_roles(ROLE_ADMIN)
    @_api
    def photo_backgrounds_products():
        status = request.args.get("status", "active")
        if status not in pb.STATUS_FILTERS:
            status = "active"
        data = pb.list_products(status, request.args.get("q", ""), request.args.get("after", ""), items=items)
        return jsonify({"ok": True, **data})

    @app.get("/photo-backgrounds/api/products/<pid>")
    @require_roles(ROLE_ADMIN)
    @_api
    def photo_backgrounds_product(pid):
        info = pb.load_product(pid)
        info["system_status"] = pb.system_statuses(items, [info["sku"]]).get(info["sku"], "")
        for image in info["images"]:
            image.pop("original_url", None)        # signed, short-lived: the server fetches it itself
        return jsonify({"ok": True, "product": info})

    @app.get("/photo-backgrounds/p/<pid>/img/<int:n>")
    @require_roles(ROLE_ADMIN)
    def photo_backgrounds_image(pid, n):
        try:
            info = pb.load_product(pid)
            if not 1 <= n <= len(info["images"]):
                return "没有这张图", 404
            image = info["images"][n - 1]
            data = pb.fetch_original(image)
        except pb.PhotoError as exc:
            return str(exc), 400
        except Exception:  # noqa: BLE001
            log.exception("photo download failed")
            return "Shopify 暂时没有回应，请再试一次", 502
        ext = image["file_name"].rsplit(".", 1)[-1]
        mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "gif": "image/gif"}.get(
            ext, "application/octet-stream")
        response = Response(data, mimetype=mime)
        response.headers["Content-Disposition"] = _attachment(image["file_name"])
        response.headers["Cache-Control"] = "no-store"
        return response

    def _zip_response(ids, first_only, name):
        response = Response(stream_with_context(pb.zip_stream(ids, first_only=first_only, items=items)),
                            mimetype="application/zip")
        response.headers["Content-Disposition"] = _attachment(name)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Accel-Buffering"] = "no"        # nginx: pass the zip through as it is made
        return response

    @app.get("/photo-backgrounds/p/<pid>/zip")
    @require_roles(ROLE_ADMIN)
    def photo_backgrounds_product_zip(pid):
        first_only = request.args.get("first") == "1"
        return _zip_response([pid], first_only, f"product_{pb.short_id(pid)}{'_first' if first_only else ''}.zip")

    @app.post("/photo-backgrounds/zip")
    @require_roles(ROLE_ADMIN)
    def photo_backgrounds_zip():
        ids = [i for i in (request.form.get("ids") or "").replace(" ", "").split(",") if i.isdigit()]
        if not ids:
            return "没有选中商品", 400
        first_only = request.form.get("first") == "1"
        stamp = time.strftime("%Y%m%d-%H%M")
        return _zip_response(ids, first_only, f"photos_{stamp}_{min(len(ids), pb.MAX_PRODUCTS_PER_ZIP)}"
                                              f"{'_first' if first_only else ''}.zip")
