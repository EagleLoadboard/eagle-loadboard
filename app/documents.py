"""BOL / POD file storage: content sniffing (not trusting the filename), size limit, random on-disk names, thumbnails."""
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from . import config

MAX_BYTES = 10 * 1024 * 1024
DOC_TYPES = ("BOL", "POD")
THUMB_PX = 320


class UploadError(ValueError):
    pass


def upload_dir() -> Path:
    d = Path(os.environ.get("EAGLE_UPLOAD_DIR") or (Path(config.DB_PATH).parent / "uploads"))
    (d / "thumbs").mkdir(parents=True, exist_ok=True)
    return d


def sniff(data: bytes):
    """Return (ext, mime) from magic bytes, or None if it isn't a photo/PDF we accept."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif", "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    if data[:5] == b"%PDF-":
        return "pdf", "application/pdf"
    return None


def clean_filename(name: str) -> str:
    name = os.path.basename((name or "upload").replace("\\", "/"))
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .") or "upload"
    return name[-80:]


def validate(data: bytes, filename: str):
    if not data:
        raise UploadError("The file is empty - choose a photo or PDF")
    if len(data) > MAX_BYTES:
        raise UploadError(f"File is too large ({len(data)/1e6:.1f} MB). Limit is {MAX_BYTES//1_000_000} MB")
    kind = sniff(data)
    if not kind:
        raise UploadError("Only photos (JPEG, PNG, WebP, GIF) and PDFs are accepted")
    return kind


def make_thumb(path: Path, ext: str):
    """Returns the thumb file name (inside uploads/thumbs) or None if one couldn't be made."""
    out = upload_dir() / "thumbs" / (path.stem + ".jpg")
    try:
        if ext == "pdf":
            if not shutil.which("pdftoppm"):
                return None
            with tempfile.TemporaryDirectory() as td:
                subprocess.run(["pdftoppm", "-jpeg", "-f", "1", "-l", "1", "-scale-to", str(THUMB_PX), str(path), os.path.join(td, "p")],
                               check=True, timeout=15, capture_output=True)
                made = sorted(Path(td).glob("p*.jpg"))
                if not made:
                    return None
                shutil.copy(made[0], out)
            return out.name
        from PIL import Image, ImageOps
        Image.MAX_IMAGE_PIXELS = 60_000_000
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((THUMB_PX, THUMB_PX))
            im.convert("RGB").save(out, "JPEG", quality=80)
        return out.name
    except Exception:
        return None


def store(data: bytes, filename: str):
    """Validate + write to disk. Returns dict(stored_name, thumb_name, mime, size_bytes, sha256, filename)."""
    ext, mime = validate(data, filename)
    stored = f"{uuid.uuid4().hex}.{ext}"
    path = upload_dir() / stored
    path.write_bytes(data)
    return {"stored_name": stored, "thumb_name": make_thumb(path, ext), "mime": mime, "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "filename": clean_filename(filename)}


def remove(info: dict):
    for sub, key in (("", "stored_name"), ("thumbs", "thumb_name")):
        if info.get(key):
            try:
                (upload_dir() / sub / info[key]).unlink()
            except OSError:
                pass


def path_of(stored_name: str) -> Path:
    p = (upload_dir() / os.path.basename(stored_name))
    return p


def thumb_path_of(thumb_name: str) -> Path:
    return upload_dir() / "thumbs" / os.path.basename(thumb_name)
