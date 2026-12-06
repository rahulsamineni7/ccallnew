"""Supabase Storage helper for patient documents (PDFs & rendered page PNGs)."""

import os
from backend.supabase_client import supabase

DEFAULT_BUCKET = os.environ.get("SUPABASE_DOCS_BUCKET", "patient-documents").strip() or "patient-documents"
_BUCKET_READY = False


def ensure_bucket(bucket_name: str = DEFAULT_BUCKET) -> str:
    """Ensure the Supabase Storage bucket exists (best-effort)."""
    global _BUCKET_READY
    if _BUCKET_READY:
        return bucket_name
    try:
        buckets = supabase.storage.list_buckets()
        names = [getattr(b, "name", "") for b in (buckets or [])]
        if bucket_name not in names:
            supabase.storage.create_bucket(bucket_name, options={"public": True})
        _BUCKET_READY = True
    except Exception as exc:
        print(f"[DOC_STORAGE] Bucket check warning: {exc}")
    return bucket_name


def upload_bytes(key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
    """Upload raw bytes to Supabase Storage and return the storage key."""
    bucket = ensure_bucket()
    supabase.storage.from_(bucket).upload(
        path=key,
        file=data,
        file_options={"content-type": content_type, "upsert": "true"},
    )
    return key


def download_bytes(key: str) -> bytes:
    """Download object bytes from Supabase Storage."""
    bucket = ensure_bucket()
    return supabase.storage.from_(bucket).download(key)


def get_file_url(key: str) -> str:
    """Return the Supabase Storage URL for viewing the document or page image."""
    bucket = ensure_bucket()
    return supabase.storage.from_(bucket).get_public_url(key)

