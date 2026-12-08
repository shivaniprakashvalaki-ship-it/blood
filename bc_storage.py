"""Supabase Storage client (standard library only). Used for hospital licence documents.

Uploads happen server-side: the browser never talks to Supabase except when an admin opens a document link.
Every function degrades gracefully - a storage outage must never break registration or verification.
"""
import logging
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request

from flask import current_app

log = logging.getLogger("bloodconnect")

MAX_BYTES = 2 * 1024 * 1024
ALLOWED = {  # extension -> (magic bytes, mime type)
    ".pdf": (b"%PDF-", "application/pdf"),
    ".jpg": (b"\xff\xd8\xff", "image/jpeg"),
    ".jpeg": (b"\xff\xd8\xff", "image/jpeg"),
    ".png": (b"\x89PNG\r\n\x1a\n", "image/png"),
}
# smallest valid PNG, used by the `supabase-check` command
TINY_PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
            b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xdc\xccY\xe7\x00\x00\x00\x00IEND\xaeB`\x82")


def enabled():
    cfg = current_app.config
    return bool(cfg.get("SUPABASE_URL") and cfg.get("SUPABASE_KEY") and cfg.get("SUPABASE_BUCKET"))


def _base():
    return current_app.config["SUPABASE_URL"].rstrip("/")


def _headers(content_type=None):
    key = current_app.config["SUPABASE_KEY"]
    headers = {"apikey": key}
    if key.count(".") == 2:  # legacy JWT-style anon key also needs the Bearer header; sb_publishable_ keys must not
        headers["Authorization"] = "Bearer " + key
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def object_url(path):
    """Public URL of a stored object (or None). Registered as the `storage_url` template global."""
    if not path or not enabled():
        return None
    bucket = current_app.config["SUPABASE_BUCKET"]
    return f"{_base()}/storage/v1/object/public/{urllib.parse.quote(bucket)}/{urllib.parse.quote(path, safe='/')}"


def validate_upload(filename, data):
    """Return (mime_type, error_message). Checks extension, size and real file signature."""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in ALLOWED:
        return None, "Licence document must be a PDF, JPG or PNG file."
    if not data:
        return None, "The selected file is empty."
    if len(data) > MAX_BYTES:
        return None, "The licence document is larger than 2 MB."
    magic, mime = ALLOWED[ext]
    if not data.startswith(magic):
        return None, "The file content does not match its extension. Upload a genuine PDF, JPG or PNG."
    return mime, None


def upload(folder, filename, data):
    """Upload bytes. Returns (object_path, None) on success or (None, user_message) on failure."""
    mime, err = validate_upload(filename, data)
    if err:
        return None, err
    if not enabled():
        return None, "Document storage is not configured on this server."
    ext = os.path.splitext(filename)[1].lower()
    path = f"{folder}/{secrets.token_urlsafe(24)}{ext}"  # unguessable name: the bucket is public-read
    bucket = urllib.parse.quote(current_app.config["SUPABASE_BUCKET"])
    url = f"{_base()}/storage/v1/object/{bucket}/{urllib.parse.quote(path, safe='/')}"
    req = urllib.request.Request(url, data=data, method="POST", headers=_headers(mime))
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            if 200 <= resp.status < 300:
                return path, None
            log.warning("Supabase upload unexpected status %s", resp.status)
            return None, "The storage service returned an unexpected response."
    except urllib.error.HTTPError as exc:
        body = exc.read(300).decode("utf-8", "replace")
        log.warning("Supabase upload rejected: HTTP %s %s", exc.code, body)
        if exc.code in (400, 401, 403, 404):
            return None, (f"The storage service rejected the upload (HTTP {exc.code}). The administrator must run "
                          "supabase_setup.sql in the Supabase SQL editor (bucket + upload policy).")
        return None, f"The storage service failed (HTTP {exc.code}). Please try again later."
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        log.warning("Supabase upload failed: %s", exc)
        return None, "Could not reach the document storage service. Please try again later."


def delete(path):
    """Best-effort delete (needs the delete policy in supabase_setup.sql). Never raises."""
    if not path or not enabled():
        return False
    bucket = urllib.parse.quote(current_app.config["SUPABASE_BUCKET"])
    url = f"{_base()}/storage/v1/object/{bucket}/{urllib.parse.quote(path, safe='/')}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="DELETE", headers=_headers()), timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        log.warning("Supabase delete failed for %s: %s", path, exc)
        return False
