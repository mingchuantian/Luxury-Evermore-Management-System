"""批量图传 Shopify: images go from the browser straight to Shopify Files, created in the chosen order.

With "同时创建商品" ticked, the photos of each bag are followed by a photo of its QR tag; the page
reads the QR codes and, after a bag's photos are in Shopify, creates a draft product for it
(shopify_listings.py). The QR photos themselves are not uploaded.
"""

import logging

from flask import jsonify, render_template, request
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from ..shopify_files import (
    ShopifyFileUploadError,
    create_shopify_content_file,
    create_staged_image_upload,
    file_statuses,
)
from .. import shopify_listings as listings
from ..shopify_maintenance import (
    ShopifyAuthenticationError,
    ShopifyConfigurationError,
)


logger = logging.getLogger(__name__)


def _scope_message(message):
    if (
        "ACCESS_DENIED" in message
        or "access denied" in message.lower()
        or "write_files" in message
    ):
        return (
            "The Shopify app needs the write_files access scope. "
            "Add the scope, release the app configuration, and reinstall "
            "or update the app on the store."
        )
    return message


def register(app, items=None):
    signer = URLSafeTimedSerializer(
        app.secret_key, salt="shopify-staged-image-upload"
    )

    @app.get("/shopify/files/bulk-upload")
    def shopify_files_bulk_upload_page():
        return render_template("shopify_files_bulk_upload.html")

    @app.post("/shopify/files/bulk-upload/stage")
    def shopify_files_bulk_upload_stage():
        payload = request.get_json(silent=True) or {}
        try:
            staged = create_staged_image_upload(
                payload.get("filename"),
                payload.get("mime_type"),
                payload.get("size"),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        except (ShopifyConfigurationError, ShopifyAuthenticationError) as exc:
            logger.warning("Shopify file upload authentication failed: %s", exc)
            return jsonify({"ok": False, "message": str(exc)}), 503
        except ShopifyFileUploadError as exc:
            return jsonify({"ok": False, "message": _scope_message(str(exc))}), 502
        except Exception as exc:
            logger.exception("Unexpected Shopify file upload failure.")
            message = str(exc)
            if "ACCESS_DENIED" in message or "write_files" in message:
                message = _scope_message(message)
            else:
                message = "Unexpected Shopify upload error. Please retry this image."
            return jsonify({"ok": False, "message": message}), 502
        token = signer.dumps({
            "resource_url": staged["target"]["resourceUrl"],
            "metadata": staged["metadata"],
        })
        return jsonify({
            "ok": True,
            "upload_token": token,
            "target": {
                "url": staged["target"]["url"],
                "parameters": staged["target"].get("parameters") or [],
            },
        })

    @app.post("/shopify/files/bulk-upload/complete")
    def shopify_files_bulk_upload_complete():
        payload = request.get_json(silent=True) or {}
        try:
            signed, issued_at = signer.loads(
                payload.get("upload_token") or "", max_age=30 * 60, return_timestamp=True
            )
        except (BadSignature, SignatureExpired):
            return jsonify({
                "ok": False,
                "message": "The temporary Shopify upload token expired. Retry this image.",
            }), 400
        try:
            result = create_shopify_content_file(
                signed.get("resource_url"), signed.get("metadata") or {},
                retry_since=issued_at if payload.get("retry") else None,
                wait=payload.get("wait") is not False,
            )
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        except (ShopifyConfigurationError, ShopifyAuthenticationError) as exc:
            logger.warning("Shopify file creation authentication failed: %s", exc)
            return jsonify({"ok": False, "message": str(exc)}), 503
        except ShopifyFileUploadError as exc:
            return jsonify({"ok": False, "message": _scope_message(str(exc))}), 502
        except Exception as exc:
            logger.exception("Unexpected Shopify file creation failure.")
            message = _scope_message(str(exc))
            if message == str(exc):
                message = "Unexpected Shopify file creation error. Retry this image."
            return jsonify({"ok": False, "message": message}), 502
        return jsonify({"ok": True, **result})

    @app.post("/shopify/files/bulk-upload/status")
    def shopify_files_bulk_upload_status():
        payload = request.get_json(silent=True) or {}
        ids = payload.get("ids") or []
        if not isinstance(ids, list) or len(ids) > 1000:
            return jsonify({"ok": False, "message": "Invalid file list."}), 400
        try:
            statuses = file_statuses(ids)
        except Exception as exc:  # noqa: BLE001 – only a status check; nothing to undo
            logger.warning("Shopify file status check failed: %s", exc)
            return jsonify({"ok": False, "message": "Could not check Shopify processing status."}), 502
        return jsonify({"ok": True, "statuses": statuses})

    @app.post("/shopify/files/bulk-upload/check-skus")
    def shopify_files_bulk_upload_check_skus():
        """Before uploading: which SKUs are already on Shopify (the batch must not start) or unknown here."""
        payload = request.get_json(silent=True) or {}
        skus = payload.get("skus") or []
        try:
            if not isinstance(skus, list) or not skus or len(skus) > 500:
                raise ValueError("Invalid SKU list.")
            skus = [listings.clean_sku(s) for s in skus]
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        try:
            existing = listings.existing_products(skus)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Checking SKUs on Shopify failed: %s", exc)
            return jsonify({"ok": False, "message": "Could not check the SKUs on Shopify. Please try again."}), 502
        try:
            not_in_system = listings.lookup_in_system(items, skus)
        except Exception:  # noqa: BLE001 - only a warning
            not_in_system = []
        return jsonify({"ok": True, "existing": existing, "not_in_system": not_in_system})

    @app.post("/shopify/files/bulk-upload/create-listing")
    def shopify_files_bulk_upload_create_listing():
        payload = request.get_json(silent=True) or {}
        try:
            result = listings.create_listing(payload.get("sku"), payload.get("file_ids"),
                                             retry=bool(payload.get("retry")))
        except ValueError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 400
        except listings.DuplicateSku as exc:
            return jsonify({"ok": False, "code": "duplicate", "message": str(exc),
                            "product": exc.product}), 409
        except listings.NotReady as exc:
            return jsonify({"ok": False, "code": "not_ready", "message": str(exc)}), 503
        except listings.ListingError as exc:
            return jsonify({"ok": False, "message": str(exc)}), 502
        except (ShopifyConfigurationError, ShopifyAuthenticationError) as exc:
            logger.warning("Shopify listing creation authentication failed: %s", exc)
            return jsonify({"ok": False, "message": str(exc)}), 503
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unexpected Shopify listing creation failure.")
            message = str(exc)
            if "ACCESS_DENIED" in message or "write_products" in message:
                message = "The Shopify app needs the write_products access scope."
            else:
                message = "Unexpected Shopify error while creating the product."
            return jsonify({"ok": False, "message": message}), 502
        return jsonify({"ok": True, **result})
