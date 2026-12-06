"""Gmail & IMAP Document Intake for Current Connected Email.

Lets the clinic's currently connected Google account (or optional IMAP inbox)
automatically receive patient prescriptions, bills, insurance cards, and lab reports
sent via email and route them into Sarvam OCR + agentic appointment matching.
"""

from __future__ import annotations

import base64
import email as email_stdlib
import imaplib
import os
import re
import urllib.parse
from email.header import decode_header
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from backend.doc_matcher import normalize_email
from backend.supabase_client import supabase, supabase_adapter
from backend.whatsapp_client import normalize_recipient_msisdn

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GOOGLE_OAUTH_SCOPES = (
    "openid email profile "
    "https://www.googleapis.com/auth/spreadsheets "
    "https://www.googleapis.com/auth/calendar "
    "https://www.googleapis.com/auth/drive.readonly "
    f"{GMAIL_READONLY_SCOPE}"
)

SUPPORTED_EXTS = (".pdf", ".png", ".jpg", ".jpeg", ".webp")


def _extract_sender_and_phone(sender_raw: str, subject: str, body_text: str) -> Tuple[Optional[str], str, Optional[str]]:
    sender_email = normalize_email(sender_raw)
    name_hint = None
    if "<" in (sender_raw or ""):
        cand = sender_raw.split("<")[0].strip().strip('"').strip("'")
        if cand and "@" not in cand:
            name_hint = cand

    phone_hint = None
    m_phone = re.search(r"(?:\+91[\s\-]?)?[6-9]\d{9}", f"{subject} {body_text}")
    if m_phone:
        norm_p = normalize_recipient_msisdn(m_phone.group(0))
        if norm_p:
            phone_hint = f"+{norm_p}" if not norm_p.startswith("+") else norm_p

    return name_hint, sender_email, phone_hint


def _is_supported_attachment(filename: str, mime_type: str) -> bool:
    fn = (filename or "").lower()
    mt = (mime_type or "").lower()
    if "pdf" in mt or "image/" in mt:
        return True
    return any(fn.endswith(ext) for ext in SUPPORTED_EXTS)


def build_gmail_connect_url(user_id: str, redirect_uri: str) -> str:
    """Build Google OAuth consent URL adding gmail.readonly to the user's current account."""
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    if not client_id:
        raise RuntimeError("GOOGLE_CLIENT_ID is not configured")

    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_OAUTH_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": str(user_id),
    }
    return f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"


async def _refresh_google_token_info(user_id: str) -> Dict[str, Any]:
    tokens = supabase_adapter.get_google_tokens(str(user_id))
    if not tokens or not tokens.get("refresh_token"):
        return {"connected": False, "gmail_scope_granted": False, "access_token": None, "email": None}

    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        return {"connected": False, "gmail_scope_granted": False, "access_token": None, "email": None}

    async with httpx.AsyncClient(timeout=15.0) as client:
        tok_resp = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": tokens["refresh_token"],
                "grant_type": "refresh_token",
            },
        )
        if tok_resp.status_code != 200:
            return {"connected": False, "gmail_scope_granted": False, "access_token": None, "email": None}
        tok_data = tok_resp.json()
        access_token = tok_data.get("access_token")
        scope_str = tok_data.get("scope", "")

        info_resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo",
            params={"access_token": access_token},
        )
        email_addr = None
        if info_resp.status_code == 200:
            ij = info_resp.json()
            scope_str = ij.get("scope") or scope_str
            email_addr = ij.get("email")

        has_gmail = GMAIL_READONLY_SCOPE in scope_str or "https://mail.google.com/" in scope_str
        return {
            "connected": True,
            "gmail_scope_granted": has_gmail,
            "access_token": access_token,
            "email": email_addr,
            "scope": scope_str,
        }


def is_imap_configured() -> bool:
    return bool(
        os.environ.get("IMAP_HOST", "").strip()
        and os.environ.get("IMAP_USER", "").strip()
        and os.environ.get("IMAP_PASSWORD", "").strip()
    )


async def get_email_intake_status(user_id: str) -> Dict[str, Any]:
    info = await _refresh_google_token_info(user_id)
    return {
        "google_connected": bool(info.get("connected")),
        "gmail_scope_granted": bool(info.get("gmail_scope_granted")),
        "email_address": info.get("email") or os.environ.get("IMAP_USER", "").strip() or None,
        "imap_configured": is_imap_configured(),
    }


def _already_ingested_message_ids(user_id: str) -> set[str]:
    seen: set[str] = set()
    if not supabase:
        return seen
    try:
        rows = (
            supabase.table("patient_documents")
            .select("extracted_json")
            .eq("user_id", str(user_id))
            .eq("source_channel", "email")
            .order("created_at", desc=True)
            .limit(250)
            .execute()
        ).data or []
        for r in rows:
            ex = r.get("extracted_json") or {}
            mid = ex.get("email_message_id")
            if mid:
                seen.add(str(mid))
    except Exception:
        pass
    return seen


def _walk_gmail_parts(payload: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """Extract plain body snippet and attachment descriptors from a Gmail message payload."""
    body_chunks: List[str] = []
    attachments: List[Dict[str, Any]] = []

    def _visit(part: Dict[str, Any]):
        mime = (part.get("mimeType") or "").lower()
        filename = (part.get("filename") or "").strip()
        body = part.get("body") or {}

        if filename and (body.get("attachmentId") or body.get("data")):
            attachments.append({
                "filename": filename,
                "mime_type": mime or "application/octet-stream",
                "attachment_id": body.get("attachmentId"),
                "inline_data": body.get("data"),
            })
        elif mime == "text/plain" and body.get("data"):
            try:
                raw = base64.urlsafe_b64decode(body["data"] + "==")
                body_chunks.append(raw.decode("utf-8", errors="ignore"))
            except Exception:
                pass

        for sub in (part.get("parts") or []):
            _visit(sub)

    _visit(payload or {})
    return "\n".join(body_chunks), attachments


async def sync_gmail_documents_for_user(
    *,
    user_id: str,
    queue_fn: Callable[..., str],
    days_back: int = 7,
    max_messages: int = 15,
) -> Dict[str, Any]:
    """Fetch recent email attachments from the user's connected Gmail and queue Sarvam OCR."""
    info = await _refresh_google_token_info(user_id)
    if not info.get("connected"):
        return {"ok": False, "needs_reauth": True, "reason": "google_not_connected", "queued": 0}
    if not info.get("gmail_scope_granted"):
        return {
            "ok": False,
            "needs_reauth": True,
            "reason": "gmail_scope_missing",
            "email_address": info.get("email"),
            "queued": 0,
        }

    access_token = info["access_token"]
    headers = {"Authorization": f"Bearer {access_token}"}
    seen_ids = _already_ingested_message_ids(user_id)

    queued_ids: List[str] = []
    skipped = 0
    scanned = 0

    async with httpx.AsyncClient(timeout=25.0) as client:
        list_resp = await client.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            headers=headers,
            params={"q": f"has:attachment newer_than:{int(days_back)}d", "maxResults": int(max_messages)},
        )
        if list_resp.status_code in (401, 403):
            return {
                "ok": False,
                "needs_reauth": True,
                "reason": f"gmail_api_{list_resp.status_code}",
                "email_address": info.get("email"),
                "queued": 0,
            }
        list_resp.raise_for_status()
        messages = list_resp.json().get("messages") or []

        for m_ref in messages:
            msg_id = str(m_ref.get("id") or "")
            if not msg_id:
                continue
            scanned += 1
            if msg_id in seen_ids:
                skipped += 1
                continue

            msg_resp = await client.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}",
                headers=headers,
                params={"format": "full"},
            )
            if msg_resp.status_code != 200:
                continue
            msg_data = msg_resp.json()
            payload = msg_data.get("payload") or {}
            hdrs = {
                (h.get("name") or "").lower(): (h.get("value") or "")
                for h in (payload.get("headers") or [])
            }
            sender_raw = hdrs.get("from", "")
            subject = hdrs.get("subject", "")
            body_text, attachments = _walk_gmail_parts(payload)
            name_hint, sender_email, phone_hint = _extract_sender_and_phone(sender_raw, subject, body_text)

            for att in attachments:
                if not _is_supported_attachment(att["filename"], att["mime_type"]):
                    continue
                raw_bytes = b""
                if att.get("inline_data"):
                    raw_bytes = base64.urlsafe_b64decode(att["inline_data"] + "==")
                elif att.get("attachment_id"):
                    att_resp = await client.get(
                        f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{msg_id}/attachments/{att['attachment_id']}",
                        headers=headers,
                    )
                    if att_resp.status_code == 200 and att_resp.json().get("data"):
                        raw_bytes = base64.urlsafe_b64decode(att_resp.json()["data"] + "==")

                if not raw_bytes or len(raw_bytes) > 25 * 1024 * 1024:
                    continue

                did = queue_fn(
                    clinic_user_id=str(user_id),
                    file_bytes=raw_bytes,
                    filename=att["filename"],
                    mime_type=att["mime_type"],
                    source_channel="email",
                    patient_name=name_hint,
                    patient_phone=phone_hint,
                    sender_email=sender_email,
                    email_message_id=msg_id,
                )
                queued_ids.append(did)

    return {
        "ok": True,
        "needs_reauth": False,
        "email_address": info.get("email"),
        "scanned_messages": scanned,
        "skipped_duplicates": skipped,
        "queued": len(queued_ids),
        "doc_ids": queued_ids,
    }


def _decode_mime_str(raw: str) -> str:
    if not raw:
        return ""
    parts = []
    for chunk, enc in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="ignore"))
        else:
            parts.append(str(chunk))
    return "".join(parts)


def fetch_imap_attachments_sync(seen_ids: set[str], limit: int = 15) -> List[Dict[str, Any]]:
    """Synchronously read recent email attachments via IMAP if IMAP_* env vars are set."""
    host = os.environ.get("IMAP_HOST", "").strip()
    port = int(os.environ.get("IMAP_PORT", "993") or 993)
    user = os.environ.get("IMAP_USER", "").strip()
    password = os.environ.get("IMAP_PASSWORD", "").strip()
    if not (host and user and password):
        return []

    results: List[Dict[str, Any]] = []
    mail = imaplib.IMAP4_SSL(host, port)
    try:
        mail.login(user, password)
        mail.select(os.environ.get("IMAP_FOLDER", "INBOX"))
        typ, data = mail.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()[-limit:]
        for num in reversed(ids):
            t_msg, msg_data = mail.fetch(num, "(RFC822)")
            if t_msg != "OK" or not msg_data:
                continue
            raw_email = None
            for item in msg_data:
                if isinstance(item, tuple):
                    raw_email = item[1]
                    break
            if not raw_email:
                continue
            msg = email_stdlib.message_from_bytes(raw_email)
            msg_id = (msg.get("Message-ID") or f"imap-{num.decode()}").strip()
            if msg_id in seen_ids:
                continue
            sender_raw = _decode_mime_str(msg.get("From", ""))
            subject = _decode_mime_str(msg.get("Subject", ""))
            body_chunks: List[str] = []
            atts: List[Dict[str, Any]] = []
            for part in msg.walk():
                cdisp = str(part.get("Content-Disposition") or "").lower()
                fname = _decode_mime_str(part.get_filename() or "")
                ctype = (part.get_content_type() or "application/octet-stream").lower()
                if fname and ("attachment" in cdisp or _is_supported_attachment(fname, ctype)):
                    payload_bytes = part.get_payload(decode=True)
                    if payload_bytes and len(payload_bytes) <= 25 * 1024 * 1024 and _is_supported_attachment(fname, ctype):
                        atts.append({"filename": fname, "mime_type": ctype, "bytes": payload_bytes})
                elif ctype == "text/plain" and "attachment" not in cdisp:
                    b = part.get_payload(decode=True)
                    if b:
                        body_chunks.append(b.decode(part.get_content_charset() or "utf-8", errors="ignore"))

            if atts:
                name_hint, sender_email, phone_hint = _extract_sender_and_phone(sender_raw, subject, "\n".join(body_chunks))
                results.append({
                    "message_id": msg_id,
                    "patient_name": name_hint,
                    "sender_email": sender_email,
                    "patient_phone": phone_hint,
                    "attachments": atts,
                })
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return results
