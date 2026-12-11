"""Upload images to Shopify Content > Files through staged uploads."""

import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from .shopify_maintenance import shopify_gql


MAX_IMAGE_BYTES = 20_000_000
ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic"}
ALLOWED_MIME_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/heic",
    "image/heif",
}
MIME_BY_EXTENSION = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".heic": "image/heic",
}

# A single browser also limits itself to three. This server-side guard protects
# the store if several tabs start uploading at the same time in one worker.
SHOPIFY_FILE_UPLOAD_SLOTS = threading.BoundedSemaphore(3)


STAGED_UPLOAD_MUTATION = """
mutation CreateImageStagedUpload($input: [StagedUploadInput!]!) {
  stagedUploadsCreate(input: $input) {
    stagedTargets {
      url
      resourceUrl
      parameters { name value }
    }
    userErrors { field message }
  }
}
"""


FILE_CREATE_MUTATION = """
mutation CreateShopifyFile($files: [FileCreateInput!]!) {
  fileCreate(files: $files) {
    files { id fileStatus alt createdAt }
    userErrors { field message code }
  }
}
"""


FILE_STATUS_QUERY = """
query ShopifyFileStatus($id: ID!) {
  node(id: $id) {
    ... on MediaImage { id fileStatus }
  }
}
"""


RECENT_FILES_QUERY = """
query RecentShopifyFiles($query: String!) {
  files(first: 10, query: $query, sortKey: CREATED_AT, reverse: true) {
    nodes {
      id
      createdAt
      fileStatus
      ... on MediaImage { image { url } }
    }
  }
}
"""


FILES_STATUS_QUERY = """
query ShopifyFilesStatus($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on MediaImage { id fileStatus }
  }
}
"""

STATUS_BATCH = 100


class ShopifyFileUploadError(RuntimeError):
    pass


def _clean_filename(value: str) -> str:
    filename = os.path.basename((value or "").replace("\\", "/")).strip()
    filename = re.sub(r"[\x00-\x1f\x7f]", "", filename)
    if not filename or filename.startswith("."):
        raise ValueError("Invalid image filename.")
    if len(filename) > 200:
        raise ValueError("Image filename is too long (maximum 200 characters).")
    return filename


def validate_image_metadata(
    filename_value: str, mime_value: str, size_value: Any
) -> Dict[str, Any]:
    filename = _clean_filename(filename_value)
    extension = os.path.splitext(filename)[1].lower()
    supplied_mime = (mime_value or "").lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError(
            "Unsupported image type. Use JPEG, PNG, WEBP, HEIC, or GIF."
        )
    # Some mobile browsers send HEIC as application/octet-stream. Shopify
    # validates the actual file, so use the known MIME for an allowed suffix.
    mime_type = (
        supplied_mime
        if supplied_mime in ALLOWED_MIME_TYPES
        else MIME_BY_EXTENSION[extension]
    )

    try:
        size = int(size_value)
    except (TypeError, ValueError):
        raise ValueError("Invalid image size.")
    if size <= 0:
        raise ValueError("The image is empty.")
    if size > MAX_IMAGE_BYTES:
        raise ValueError("The image exceeds Shopify's 20 MB limit.")
    return {"filename": filename, "mime_type": mime_type, "size": size}


def _first_user_error(payload: Dict[str, Any]) -> str:
    errors = payload.get("userErrors") or []
    if not errors:
        return ""
    return "; ".join(
        (error.get("message") or "Shopify rejected the image")
        for error in errors
    )[:800]


def _create_staged_target(filename: str, mime_type: str) -> Dict[str, Any]:
    data = shopify_gql(
        STAGED_UPLOAD_MUTATION,
        {
            "input": [{
                "filename": filename,
                "mimeType": mime_type,
                "httpMethod": "POST",
                "resource": "IMAGE",
            }]
        },
    )
    payload = data.get("stagedUploadsCreate") or {}
    error = _first_user_error(payload)
    if error:
        raise ShopifyFileUploadError(error)
    targets = payload.get("stagedTargets") or []
    if len(targets) != 1:
        raise ShopifyFileUploadError(
            "Shopify did not return an image upload target."
        )
    return targets[0]


def _create_shopify_file(target, metadata) -> Dict[str, Any]:
    data = shopify_gql(
        FILE_CREATE_MUTATION,
        {
            "files": [{
                "contentType": "IMAGE",
                "originalSource": target["resourceUrl"],
                "filename": metadata["filename"],
            }]
        },
    )
    payload = data.get("fileCreate") or {}
    error = _first_user_error(payload)
    if error:
        raise ShopifyFileUploadError(error)
    files = payload.get("files") or []
    if len(files) != 1 or not files[0]:
        raise ShopifyFileUploadError(
            "Shopify accepted the upload but did not create a Content file."
        )
    created = files[0]
    if created.get("fileStatus") == "FAILED":
        raise ShopifyFileUploadError("Shopify could not process the image.")
    return created


def _wait_for_file_status(created: Dict[str, Any]) -> Dict[str, Any]:
    """Briefly confirm asynchronous processing without turning polling into load."""
    if created.get("fileStatus") in {"READY", "FAILED"}:
        return created
    file_id = created.get("id")
    if not file_id:
        return created
    for _ in range(3):
        time.sleep(0.6)
        try:
            node = shopify_gql(FILE_STATUS_QUERY, {"id": file_id}).get("node")
        except Exception:
            # fileCreate already succeeded. A status-query failure must not
            # encourage the user to retry and create a duplicate file.
            return created
        if isinstance(node, dict):
            created.update(node)
        if created.get("fileStatus") == "FAILED":
            raise ShopifyFileUploadError("Shopify could not process the image.")
        if created.get("fileStatus") == "READY":
            break
    return created


def create_staged_image_upload(
    filename: str, mime_type: str, size: Any
) -> Dict[str, Any]:
    """Return a temporary Shopify target; image bytes bypass this web app."""
    metadata = validate_image_metadata(filename, mime_type, size)
    with SHOPIFY_FILE_UPLOAD_SLOTS:
        target = _create_staged_target(
            metadata["filename"], metadata["mime_type"]
        )
    if not target.get("url") or not target.get("resourceUrl"):
        raise ShopifyFileUploadError("Shopify returned an incomplete upload target.")
    return {"metadata": metadata, "target": target}


def _name_prefix(filename: str) -> str:
    """Searchable start of a file name. Shopify adds a suffix (photo_ab12cd34.png)
    and turns spaces and other characters into underscores."""
    stem = os.path.splitext(filename)[0]
    match = re.match(r"[A-Za-z0-9_-]+", stem)
    return match.group(0) if match else ""


def find_recent_file(filename: str, since: datetime) -> Optional[Dict[str, Any]]:
    """A Content file with this name created after ``since``, if Shopify already has one.

    Used only when the browser retries the same upload: the first fileCreate may have
    succeeded even though its answer never reached the phone (app switched, network
    dropped). Returning that file avoids a duplicate.
    """
    prefix = _name_prefix(filename)
    if len(prefix) < 3:
        return None
    since_text = (since - timedelta(seconds=5)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = shopify_gql(RECENT_FILES_QUERY, {"query": f"filename:{prefix}* created_at:>='{since_text}'"})
    expected = re.sub(r"[^a-z0-9]+", "_", os.path.splitext(filename)[0].lower()).strip("_")
    for node in ((data.get("files") or {}).get("nodes") or []):
        url = ((node.get("image") or {}).get("url") or "")
        name = os.path.basename(url.split("?", 1)[0]).lower()
        if not url or re.sub(r"[^a-z0-9]+", "_", name).startswith(expected):
            return node
    return None


def create_shopify_content_file(
    resource_url: str, metadata: Dict[str, Any], retry_since: Optional[datetime] = None,
    wait: bool = True,
) -> Dict[str, Any]:
    """Register a browser-uploaded staged image in Content > Files.

    ``retry_since``: the browser is retrying this same upload (token issued then);
    if Shopify already created the file, return it instead of creating another.
    ``wait=False``: return as soon as the file exists (its place in the list is fixed
    at that moment); the browser checks processing later with ``file_statuses``.
    """
    if not resource_url:
        raise ValueError("Missing Shopify staged resource URL.")
    metadata = validate_image_metadata(
        metadata.get("filename"),
        metadata.get("mime_type"),
        metadata.get("size"),
    )
    if retry_since is not None:
        try:
            existing = find_recent_file(metadata["filename"], retry_since)
        except Exception:  # noqa: BLE001 – the lookup only prevents duplicates
            existing = None
        if existing:
            return {
                "filename": metadata["filename"],
                "size": metadata["size"],
                "shopify_file_id": existing.get("id"),
                "file_status": existing.get("fileStatus") or "PROCESSING",
                "already_created": True,
            }
    with SHOPIFY_FILE_UPLOAD_SLOTS:
        target = {"resourceUrl": resource_url}
        created = _create_shopify_file(target, metadata)
        if wait:
            created = _wait_for_file_status(created)
    return {
        "filename": metadata["filename"],
        "size": metadata["size"],
        "shopify_file_id": created.get("id"),
        "file_status": created.get("fileStatus") or "PROCESSING",
    }


def file_statuses(file_ids) -> Dict[str, str]:
    """Processing status of Content files, by id (READY / PROCESSING / UPLOADED / FAILED)."""
    ids = [str(i) for i in (file_ids or []) if isinstance(i, str) and i.startswith("gid://shopify/")]
    found: Dict[str, str] = {}
    for start in range(0, len(ids), STATUS_BATCH):
        data = shopify_gql(FILES_STATUS_QUERY, {"ids": ids[start:start + STATUS_BATCH]})
        for node in data.get("nodes") or []:
            if isinstance(node, dict) and node.get("id"):
                found[node["id"]] = node.get("fileStatus") or "PROCESSING"
    return found
