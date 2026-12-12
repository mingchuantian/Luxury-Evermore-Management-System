"""Files kept on the server's own disk (instead of OSS).

Where: DATA_DIR (default: the `data/` folder in the project). In Docker, compose.yaml mounts the
server's ./data folder there, so files survive rebuilds and restarts. To move servers or back up,
copy the `data/` folder together with `.env`.

Layout:  data/<key>                      the original file, exactly as uploaded
         data/.cache/<size>/<key>.jpg    small/medium JPEG copies made on first view (safe to delete)

A key is a relative path made only of safe characters (e.g. "appointments/<id>/<name>.jpg");
anything that could leave the data folder is refused.
"""

import io
import logging
import os
import re
import shutil
import tempfile
import threading
from pathlib import Path
from typing import IO, Optional

log = logging.getLogger(__name__)

SIZES = {"thumb": 400, "preview": 1600}       # longest side in pixels; "original" = the file itself
KEY_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*$")
_lock = threading.Lock()


class TooBig(ValueError):
    pass


def data_dir() -> Path:
    configured = (os.getenv("DATA_DIR") or "").strip()
    root = Path(configured) if configured else Path(__file__).resolve().parents[1] / "data"
    root.mkdir(parents=True, exist_ok=True)
    return root


def path_for(key: str) -> Path:
    if not key or not KEY_SHAPE.match(key) or ".." in key.split("/"):
        raise ValueError(f"bad file key: {key!r}")
    root = data_dir().resolve()
    path = (root / key).resolve()
    if root not in path.parents:
        raise ValueError(f"bad file key: {key!r}")
    return path


def save(key: str, stream: IO[bytes], max_bytes: int) -> int:
    """Copy an upload to disk (atomically: a half-written file never appears). Returns its size."""
    target = path_for(key)
    target.parent.mkdir(parents=True, exist_ok=True)
    size = 0
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".upload-")
    try:
        with os.fdopen(fd, "wb") as out:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise TooBig(key)
                out.write(chunk)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return size


def exists(key: str) -> bool:
    try:
        return path_for(key).is_file()
    except ValueError:
        return False


def delete(key: str) -> None:
    path = path_for(key)
    for p in [path] + [data_dir() / ".cache" / size / (key + ".jpg") for size in SIZES]:
        try:
            p.unlink()
        except FileNotFoundError:
            pass


def delete_folder(prefix: str) -> None:
    """Remove a whole folder (e.g. every photo of a deleted appointment) and its cached copies."""
    prefix = prefix.strip("/")
    for base in [data_dir()] + [data_dir() / ".cache" / size for size in SIZES]:
        try:
            folder = (base / prefix).resolve()
            if base.resolve() in folder.parents:
                shutil.rmtree(folder, ignore_errors=True)
        except ValueError:
            pass


def sized(key: str, size: str) -> Path:
    """The file to send for a view size: the original, or a JPEG copy no larger than SIZES[size]."""
    original = path_for(key)
    if size not in SIZES or not original.is_file():
        return original
    cached = data_dir() / ".cache" / size / (key + ".jpg")
    if cached.is_file() and cached.stat().st_mtime >= original.stat().st_mtime:
        return cached
    try:
        from PIL import Image, ImageOps
        with Image.open(original) as image:
            image = ImageOps.exif_transpose(image)
            image.thumbnail((SIZES[size], SIZES[size]))
            if image.mode not in ("RGB", "L"):
                rgba = image.convert("RGBA")                      # transparent parts become white
                background = Image.new("RGB", rgba.size, (255, 255, 255))
                background.paste(rgba, mask=rgba.split()[-1])
                image = background
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=82, optimize=True)
    except Exception:  # noqa: BLE001 - a format Pillow cannot read (e.g. HEIC): send the original
        log.info("No %s copy for %s; sending the original", size, key)
        return original
    with _lock:
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(".tmp")
        tmp.write_bytes(buffer.getvalue())
        os.replace(tmp, cached)
    return cached


def guess_mimetype(path: Path) -> str:
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
            ".gif": "image/gif", ".heic": "image/heic", ".heif": "image/heif"}.get(path.suffix.lower(),
                                                                                   "application/octet-stream")


def free_bytes() -> Optional[int]:
    try:
        return shutil.disk_usage(str(data_dir())).free
    except OSError:
        return None
