"""生成 Telegram 图 — price-tagged main photos of the newest "Available" products.

Admin and Staff. Reads Shopify only; nothing is written anywhere.
"""

import logging

from flask import Response, jsonify, render_template, request, stream_with_context

from .. import ig_images as ig
from .. import telegram_images as tg
from ..auth import ROLE_ADMIN, ROLE_STAFF, require_roles
from ..shopify_maintenance import ShopifyAuthenticationError, ShopifyConfigurationError

logger = logging.getLogger(__name__)
MAX_ITEMS = 60


def register(app):

    def _error(message, status=400):
        return jsonify({"ok": False, "message": message}), status

    def _guard(fn):
        def wrapper(*args, **kwargs):
            missing = ig.pillow_missing()
            if missing:
                return _error(missing, 503)
            try:
                return fn(*args, **kwargs)
            except ig.IgImageError as exc:
                return _error(str(exc), 404)
            except (ShopifyConfigurationError, ShopifyAuthenticationError) as exc:
                return _error(f"Shopify 连接失败：{exc}", 503)
            except Exception:
                logger.exception("生成 Telegram 图 failed")
                return _error("处理失败，请稍后再试", 502)
        wrapper.__name__ = fn.__name__
        return wrapper

    def _sgd(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ig.IgImageError("价格不对，请填 Bank Transfer Price（新币）")
        if number <= 0:
            raise ig.IgImageError("价格不对，请填 Bank Transfer Price（新币）")
        return number

    @app.get("/telegram-images")
    @require_roles(ROLE_ADMIN, ROLE_STAFF)
    def telegram_images_page():
        return render_template("telegram_images.html", setup_error=ig.pillow_missing())

    @app.get("/telegram-images/list")
    @require_roles(ROLE_ADMIN, ROLE_STAFF)
    @_guard
    def telegram_images_list():
        data = tg.list_products(after=request.args.get("after") or None)
        try:
            rates, rates_error = ig.get_rates()["rates"], ""
        except Exception as exc:  # noqa: BLE001
            logger.warning("Exchange rates unavailable: %s", exc)
            rates, rates_error = None, "汇率读取失败，暂时生成不了 USD / EUR 价格，请稍后刷新"
        for row in data["products"]:
            if row["image"] and "cdn.shopify.com" in row["image"]:
                row["thumb"] = row["image"] + ("&" if "?" in row["image"] else "?") + "width=600"
            else:
                row["thumb"] = row["image"]
        return jsonify({"ok": True, **data, "rates": rates, "rates_error": rates_error,
                        "markup": ig.PRICE_MARKUP, "currencies": list(tg.CURRENCIES)})

    @app.get("/telegram-images/img/<pid>")
    @require_roles(ROLE_ADMIN, ROLE_STAFF)
    @_guard
    def telegram_images_one(pid):
        product = tg.get_product(pid)
        if not product["image"]:
            raise ig.IgImageError("这个商品没有首图")
        lines = tg.prices(_sgd(request.args.get("sgd")), ig.get_rates()["rates"])
        width = request.args.get("w", type=int)
        if width:
            width = max(200, min(width, 900))
        shift = (tg.clamp_shift(request.args.get("dx")), tg.clamp_shift(request.args.get("dy")))
        data, ext = tg.render(ig.fetch_bytes(product["image"]), lines, preview_width=width, shift=shift)
        index = max(0, request.args.get("n", 1, type=int) - 1)
        response = Response(data, mimetype="image/png" if ext == "png" else "image/jpeg")
        disposition = "attachment" if request.args.get("download") else "inline"
        response.headers["Content-Disposition"] = f'{disposition}; filename="{tg.file_name(index, product)}"'
        response.headers["Cache-Control"] = "private, max-age=600"
        return response

    @app.get("/telegram-images/zip")
    @require_roles(ROLE_ADMIN, ROLE_STAFF)
    @_guard
    def telegram_images_zip():
        """?sel=<product id>:<SGD>[:<right>:<down>],… in the order wanted."""
        rates = ig.get_rates()["rates"]
        entries = []
        for part in (request.args.get("sel") or "").split(",")[:MAX_ITEMS]:
            fields = part.split(":")
            pid = fields[0].strip()
            if not pid:
                continue
            product = tg.get_product(pid)
            shift = (tg.clamp_shift(fields[2] if len(fields) > 2 else 0),
                     tg.clamp_shift(fields[3] if len(fields) > 3 else 0))
            if product["image"]:
                entries.append((product, tg.prices(_sgd(fields[1] if len(fields) > 1 else ""), rates), shift))
        if not entries:
            raise ig.IgImageError("没有选中商品")
        response = Response(stream_with_context(tg.zip_stream(entries)), mimetype="application/zip")
        response.headers["Content-Disposition"] = 'attachment; filename="telegram.zip"'
        response.headers["X-Accel-Buffering"] = "no"
        return response
