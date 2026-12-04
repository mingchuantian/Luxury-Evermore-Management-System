"""Instagram 上新 — product photos from Shopify, padded for an Instagram carousel.

All roles may use it (it only reads public product photos from Shopify).
Nothing is written to the database.
"""

import logging

from flask import Response, jsonify, render_template, request, session, stream_with_context

from .. import ig_images as ig
from ..auth import ROLE_MANAGEMENT
from ..shopify_maintenance import ShopifyAuthenticationError, ShopifyConfigurationError

logger = logging.getLogger(__name__)


def register(app):

    def _english():
        return session.get("role") == ROLE_MANAGEMENT

    def _ratio_choice():
        choice = (request.args.get("ratio") or "auto").strip()
        return choice if choice in ig.RATIOS else "auto"

    def _error(message, status=400):
        return jsonify({"ok": False, "message": message}), status

    def _product(pid):
        return ig.load_product(pid)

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
                logger.exception("Instagram 上新 failed")
                return _error("处理失败，请稍后再试", 502)
        wrapper.__name__ = fn.__name__
        return wrapper

    @app.get("/ig-images")
    def ig_images_page():
        return render_template(
            "ig_images.html",
            english=_english(),
            initial_query=(request.args.get("q") or "").strip(),
            setup_error=ig.pillow_missing(),
        )

    @app.get("/ig-images/lookup")
    @_guard
    def ig_images_lookup():
        kind, value = ig.parse_input(request.args.get("q") or "")
        info = _product(ig.find_product_id(kind, value))
        if not info["images"]:
            raise ig.IgImageError("这个商品在 Shopify 上还没有图片")
        choice = _ratio_choice()
        ratio = ig.target_ratio(choice, info["images"][0])
        auto_ratio = ig.target_ratio("auto", info["images"][0])
        first = info["images"][0]
        base = f"/ig-images/p/{info['id']}"
        slides = []
        for row in ig.describe(info, ratio):
            i = row["index"]
            ext = ig.output_ext(i, row["padded"], info["images"][i]["url"])
            slides.append(dict(row,
                preview=f"{base}/{i}?ratio={choice}&w=480",
                full=f"{base}/{i}?ratio={choice}",
                name=ig.file_name(info, i, ext)))
        title, brand_words = ig.strip_brand(info.get("title", ""), info.get("vendor", ""))
        try:
            rates, rates_error = ig.get_rates(), None
        except Exception as exc:     # the caption still works; prices can be filled in later
            logger.warning("Exchange rates unavailable: %s", exc)
            rates, rates_error = None, "汇率读取失败，价格行暂时空着，稍后点“获取图片”重试"
        # The caption uses the Bank Transfer Price (metafield custom.sgd_price), not the
        # Shopify selling price. Missing: left empty for the user to type.
        try:
            price = float(info.get("transfer_price")) if info.get("transfer_price") not in (None, "") else None
        except (TypeError, ValueError):
            price = None
        if price is not None and price <= 0:
            price = None
        caption = {
            "title": title,
            "brand_words": brand_words,
            "description": ig.html_to_text(info.get("description_html", "")),
            "header": ig.CAPTION_HEADER,
            "footer": ig.CAPTION_FOOTER,
            "price": price,
            "currencies": list(ig.PRICE_CURRENCIES),
            "markup": ig.PRICE_MARKUP,
            "rates": (rates or {}).get("rates"),
            "rates_updated": (rates or {}).get("updated", ""),
            "rates_error": rates_error,
        }
        return jsonify({
            "ok": True,
            "caption": caption,
            "product": {k: info[k] for k in ("id", "title", "sku", "handle", "status")},
            "ratio": ig.ratio_label(ratio),
            "auto_ratio": ig.ratio_label(auto_ratio),
            "first_square_or_wide": bool(first.get("width") and first.get("height") and first["width"] >= first["height"]),
            "slides": slides,
            "zip": f"{base}/zip?ratio={choice}",
        })

    @app.get("/ig-images/p/<pid>/<int:index>")
    @_guard
    def ig_images_one(pid, index):
        info = _product(pid)
        if not 0 <= index < len(info["images"]):
            raise ig.IgImageError("没有这张图")
        ratio = ig.target_ratio(_ratio_choice(), info["images"][0])
        width = request.args.get("w", type=int)
        if width:
            width = max(120, min(width, ig.MAX_PREVIEW_WIDTH))
        data, ext = ig.render(ig.fetch_bytes(info["images"][index]["url"]), index, ratio, preview_width=width)
        mimetype = "image/png" if ext == "png" else "image/jpeg"
        response = Response(data, mimetype=mimetype)
        disposition = "attachment" if request.args.get("download") else "inline"
        response.headers["Content-Disposition"] = f'{disposition}; filename="{ig.file_name(info, index, ext)}"'
        response.headers["Cache-Control"] = "private, max-age=600"
        return response

    @app.get("/ig-images/p/<pid>/zip")
    @_guard
    def ig_images_zip(pid):
        info = _product(pid)
        if not info["images"]:
            raise ig.IgImageError("这个商品在 Shopify 上还没有图片")
        ratio = ig.target_ratio(_ratio_choice(), info["images"][0])
        name = (info.get("sku") or info.get("handle") or info["id"]) + "_IG.zip"
        response = Response(stream_with_context(ig.zip_stream(info, ratio)), mimetype="application/zip")
        response.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return response
