"""Document Automation & Sarvam Bounding-Box Validation API.

Supports:
- Authenticated doctor/staff document queue, upload, bounding-box inspection, verification,
  Google Calendar brief sync, and CSV export (replacing Google Sheets).
- Meta WhatsApp Cloud API inbound media webhook (receives patient/doctor photos & PDFs).
- No-login patient magic-link validation & upload page (/verify-doc/{magic_token}).
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
import os
import secrets
import uuid
from typing import Any, Dict, List, Optional

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from backend import doc_storage
from backend.sarvam_doc_engine import process_document_pipeline
from backend.supabase_client import supabase, supabase_adapter
from backend.whatsapp_client import normalize_recipient_msisdn, send_whatsapp_text_message
from dependencies import get_current_user
from google_calendar_integration import gcal_client

router = APIRouter(tags=["documents"])
templates = Jinja2Templates(directory="templates")

PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://zyphralabs.in").rstrip("/")
GRAPH_VERSION = os.environ.get("META_WA_GRAPH_VERSION", "v20.0")


def _extract_user_id(user: Any) -> str:
    return str(getattr(user, "id", None) or (user.get("id") if isinstance(user, dict) else user))


def _is_missing_table_error(exc: Exception) -> bool:
    msg = str(exc)
    return "PGRST205" in msg or "patient_documents" in msg and "does not exist" in msg


async def _run_doc_job(
    *,
    doc_id: str,
    user_id: str,
    file_bytes: bytes,
    filename: str,
    mime_type: str,
    language: str = "en-IN",
    notify_phone: Optional[str] = None,
    magic_token: Optional[str] = None,
) -> None:
    """Run Supabase Storage + Sarvam Vision + LLM structuring in the background and persist to Supabase."""
    s3_prefix = f"clinics/{user_id}/{dt.datetime.now(dt.timezone.utc).strftime('%Y/%m')}/{doc_id}"
    try:
        result = await process_document_pipeline(
            file_bytes=file_bytes,
            filename=filename,
            mime_type=mime_type,
            s3_prefix=s3_prefix,
            language=language,
        )

        # Preserve user-supplied name/phone if Sarvam didn't detect one
        existing = (
            supabase.table("patient_documents")
            .select("patient_name, patient_phone, doctor_name, source_channel")
            .eq("id", doc_id)
            .single()
            .execute()
        ).data or {}

        patient_name = result.get("patient_name") or existing.get("patient_name")
        patient_phone = result.get("patient_phone") or existing.get("patient_phone")
        doctor_name = result.get("doctor_name") or existing.get("doctor_name")
        next_status = "pending_doctor" if existing.get("source_channel") == "portal" else "pending_patient"

        update_payload = {
            "storage_key": result["storage_key"],
            "page_image_keys": result["page_image_keys"],
            "page_count": result["page_count"],
            "sarvam_job_id": result["sarvam_job_id"],
            "raw_ocr_blocks": result["raw_ocr_blocks"],
            "extracted_json": result["extracted_json"],
            "doc_type": result["doc_type"],
            "patient_name": patient_name,
            "patient_phone": patient_phone,
            "doctor_name": doctor_name,
            "clinical_brief": result["clinical_brief"],
            "critical_flag": result["critical_flag"],
            "confidence_score": result["confidence_score"],
            "validation_status": next_status,
            "error_message": None,
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        supabase.table("patient_documents").update(update_payload).eq("id", doc_id).execute()

        # Notify patient via WhatsApp if uploaded from WhatsApp
        if notify_phone and magic_token:
            verify_url = f"{PUBLIC_BASE_URL}/verify-doc/{magic_token}"
            brief = result.get("clinical_brief") or "Document processed."
            msg = (
                f"✅ *Document Received & Read*\n"
                f"Type: *{result['doc_type'].replace('_', ' ').title()}*\n"
                f"Summary: {brief[:180]}\n\n"
                f"Tap below to verify the highlighted boxes:\n{verify_url}"
            )
            await send_whatsapp_text_message(
                to_phone=notify_phone,
                message_text=msg,
                event_id=f"doc_ready_{doc_id}",
            )

        # Alert doctor immediately if critical lab/referral detected
        if result["critical_flag"]:
            doc_phone = os.environ.get("DOCTOR_PHONE_NUMBER", "").strip()
            if doc_phone:
                alert_url = f"{PUBLIC_BASE_URL}/verify-doc/{magic_token}" if magic_token else PUBLIC_BASE_URL
                alert_msg = (
                    f"🚨 *CRITICAL DOCUMENT FLAG*\n"
                    f"Patient: {patient_name or 'Unknown'} ({patient_phone or 'No phone'})\n"
                    f"Brief: {result.get('clinical_brief', '')[:220]}\n"
                    f"Review boxes: {alert_url}"
                )
                await send_whatsapp_text_message(
                    to_phone=doc_phone,
                    message_text=alert_msg,
                    event_id=f"doc_crit_{doc_id}",
                )

    except Exception as exc:
        print(f"[DOCS] Pipeline error for {doc_id}: {exc}")
        try:
            supabase.table("patient_documents").update(
                {
                    "validation_status": "failed",
                    "error_message": str(exc)[:500],
                    "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
            ).eq("id", doc_id).execute()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════════════════
# 1. AUTHENTICATED DOCTOR / CLINIC ENDPOINTS
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/api/docs/queue")
async def list_documents_queue(
    status: Optional[str] = Query(None),
    doc_type: Optional[str] = Query(None),
    q: Optional[str] = Query(None),
    critical_only: bool = Query(False),
    user: dict = Depends(get_current_user),
):
    """List documents for the sheet-free doctor dashboard."""
    user_id = _extract_user_id(user)
    try:
        query = (
            supabase.table("patient_documents")
            .select(
                "id, patient_name, patient_phone, doctor_name, source_channel, doc_type, "
                "original_filename, page_count, clinical_brief, critical_flag, confidence_score, "
                "validation_status, error_message, magic_token, calendar_event_id, created_at, updated_at"
            )
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(150)
        )
        if status and status != "all":
            query = query.eq("validation_status", status)
        if doc_type and doc_type != "all":
            query = query.eq("doc_type", doc_type)
        if critical_only:
            query = query.eq("critical_flag", True)

        rows = query.execute().data or []

        if q:
            needle = q.strip().lower()
            rows = [
                r for r in rows
                if needle in f"{r.get('patient_name','')} {r.get('patient_phone','')} {r.get('clinical_brief','')} {r.get('doc_type','')} {r.get('original_filename','')}".lower()
            ]

        return {"status": "success", "documents": rows}
    except Exception as exc:
        if _is_missing_table_error(exc):
            return {
                "status": "migration_required",
                "table_missing": True,
                "migration": "migrations/011_patient_documents.sql",
                "documents": [],
            }
        raise HTTPException(500, f"Failed to load documents: {exc}")


@router.get("/api/docs/export.csv")
async def export_documents_csv(user: dict = Depends(get_current_user)):
    """1-click CSV export replacing Google Sheets for accountants / backups."""
    user_id = _extract_user_id(user)
    try:
        rows = (
            supabase.table("patient_documents")
            .select("*")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(500)
            .execute()
        ).data or []
    except Exception as exc:
        raise HTTPException(500, f"Export error: {exc}")

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Created At", "Patient Name", "Phone", "Doctor", "Doc Type",
        "Source", "Clinical Brief", "Critical Flag", "Confidence",
        "Validation Status", "Magic Link",
    ])
    for r in rows:
        writer.writerow([
            r.get("created_at", ""),
            r.get("patient_name") or "",
            r.get("patient_phone") or "",
            r.get("doctor_name") or "",
            r.get("doc_type") or "",
            r.get("source_channel") or "",
            r.get("clinical_brief") or "",
            "YES" if r.get("critical_flag") else "NO",
            r.get("confidence_score") or "",
            r.get("validation_status") or "",
            f"{PUBLIC_BASE_URL}/verify-doc/{r.get('magic_token')}" if r.get("magic_token") else "",
        ])

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="zyphra_documents_export.csv"'},
    )


@router.post("/api/docs/upload")
async def upload_document(
    file: UploadFile = File(...),
    patient_name: str = Form(""),
    patient_phone: str = Form(""),
    doctor_name: str = Form(""),
    language: str = Form("en-IN"),
    calendar_event_id: str = Form(""),
    calendar_id: str = Form("primary"),
    user: dict = Depends(get_current_user),
):
    """Upload a document from the doctor/staff portal and start Sarvam OCR in background."""
    user_id = _extract_user_id(user)
    file_bytes = await file.read()
    if not file_bytes:
        raise HTTPException(400, "Empty file uploaded")
    if len(file_bytes) > 25 * 1024 * 1024:
        raise HTTPException(400, "File exceeds 25 MB limit")

    doc_id = str(uuid.uuid4())
    magic_token = secrets.token_urlsafe(18)
    placeholder_key = f"clinics/{user_id}/pending/{doc_id}_{file.filename or 'doc'}"

    record = {
        "id": doc_id,
        "user_id": user_id,
        "patient_name": patient_name.strip() or None,
        "patient_phone": patient_phone.strip() or None,
        "doctor_name": doctor_name.strip() or None,
        "source_channel": "portal",
        "original_filename": file.filename or "upload",
        "mime_type": file.content_type or "application/octet-stream",
        "storage_key": placeholder_key,
        "validation_status": "processing",
        "magic_token": magic_token,
        "calendar_event_id": calendar_event_id.strip() or None,
        "calendar_id": calendar_id.strip() or "primary",
    }

    try:
        supabase.table("patient_documents").insert(record).execute()
    except Exception as exc:
        if _is_missing_table_error(exc):
            raise HTTPException(500, "Run migrations/011_patient_documents.sql in Supabase first.")
        raise HTTPException(500, f"DB insert failed: {exc}")

    asyncio.create_task(
        _run_doc_job(
            doc_id=doc_id,
            user_id=user_id,
            file_bytes=file_bytes,
            filename=file.filename or "upload.png",
            mime_type=file.content_type or "application/octet-stream",
            language=language or "en-IN",
            magic_token=magic_token,
        )
    )

    return {"status": "accepted", "id": doc_id, "magic_token": magic_token, "validation_status": "processing"}


class CreateMagicLinkReq(BaseModel):
    patient_name: str = ""
    patient_phone: str
    doctor_name: str = ""
    calendar_event_id: Optional[str] = None
    calendar_id: Optional[str] = "primary"
    send_whatsapp: bool = True


@router.post("/api/docs/request-upload")
async def create_patient_upload_link(req: CreateMagicLinkReq, user: dict = Depends(get_current_user)):
    """Create a pre-visit upload magic link and optionally send it on WhatsApp."""
    user_id = _extract_user_id(user)
    doc_id = str(uuid.uuid4())
    magic_token = secrets.token_urlsafe(18)

    supabase.table("patient_documents").insert(
        {
            "id": doc_id,
            "user_id": user_id,
            "patient_name": req.patient_name.strip() or None,
            "patient_phone": req.patient_phone.strip(),
            "doctor_name": req.doctor_name.strip() or None,
            "source_channel": "web",
            "storage_key": f"clinics/{user_id}/awaiting/{doc_id}",
            "validation_status": "pending_patient",
            "magic_token": magic_token,
            "calendar_event_id": req.calendar_event_id,
            "calendar_id": req.calendar_id or "primary",
        }
    ).execute()

    link = f"{PUBLIC_BASE_URL}/verify-doc/{magic_token}"
    wa_sent = False
    if req.send_whatsapp and req.patient_phone:
        msg = (
            f"🏥 *Pre-Visit Document Check-In*\n"
            f"Dear {req.patient_name or 'Patient'},\n"
            f"Please upload your previous prescription or lab reports before seeing "
            f"{req.doctor_name or 'your doctor'}:\n\n"
            f"🔗 {link}\n\n"
            f"_No login required. Takes 15 seconds._"
        )
        wa_sent = await send_whatsapp_text_message(
            to_phone=req.patient_phone,
            message_text=msg,
            event_id=f"req_doc_{doc_id}",
        )

    return {"status": "success", "id": doc_id, "magic_token": magic_token, "url": link, "whatsapp_sent": wa_sent}


@router.get("/api/docs/{doc_id}")
async def get_document_detail(doc_id: str, user: dict = Depends(get_current_user)):
    """Fetch full document metadata, Sarvam bounding boxes, and Supabase Storage URLs."""
    user_id = _extract_user_id(user)
    res = (
        supabase.table("patient_documents")
        .select("*")
        .eq("id", doc_id)
        .eq("user_id", user_id)
        .single()
        .execute()
    )
    doc = res.data
    if not doc:
        raise HTTPException(404, "Document not found")

    page_urls: List[str] = []
    for k in (doc.get("page_image_keys") or []):
        try:
            page_urls.append(doc_storage.get_file_url(k))
        except Exception:
            pass

    raw_url = None
    if doc.get("storage_key") and "/awaiting/" not in doc["storage_key"] and "/pending/" not in doc["storage_key"]:
        try:
            raw_url = doc_storage.get_file_url(doc["storage_key"])
        except Exception:
            pass

    doc["page_urls"] = page_urls
    doc["raw_url"] = raw_url
    return {"status": "success", "document": doc}


class VerifyDocumentReq(BaseModel):
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    doctor_name: Optional[str] = None
    clinical_brief: Optional[str] = None
    critical_flag: Optional[bool] = None
    fields: Optional[List[Dict[str, Any]]] = None
    sync_calendar: bool = True


@router.post("/api/docs/{doc_id}/verify")
async def verify_document(doc_id: str, req: VerifyDocumentReq, user: dict = Depends(get_current_user)):
    """Save verified fields/brief and optionally sync the 3-line summary to Google Calendar."""
    user_id = _extract_user_id(user)
    existing = (
        supabase.table("patient_documents")
        .select("*")
        .eq("id", doc_id)
        .eq("user_id", user_id)
        .single()
        .execute()
    ).data
    if not existing:
        raise HTTPException(404, "Document not found")

    extracted = dict(existing.get("extracted_json") or {})
    if req.fields is not None:
        extracted["fields"] = req.fields
    if req.clinical_brief is not None:
        extracted["clinical_brief"] = req.clinical_brief

    update_data = {
        "patient_name": req.patient_name if req.patient_name is not None else existing.get("patient_name"),
        "patient_phone": req.patient_phone if req.patient_phone is not None else existing.get("patient_phone"),
        "doctor_name": req.doctor_name if req.doctor_name is not None else existing.get("doctor_name"),
        "clinical_brief": req.clinical_brief if req.clinical_brief is not None else existing.get("clinical_brief"),
        "critical_flag": req.critical_flag if req.critical_flag is not None else existing.get("critical_flag"),
        "extracted_json": extracted,
        "validation_status": "verified",
        "verified_by": f"doctor:{user_id}",
        "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    supabase.table("patient_documents").update(update_data).eq("id", doc_id).execute()

    calendar_synced = False
    if req.sync_calendar and existing.get("calendar_event_id"):
        try:
            from automation_engine import get_google_access_token
            tokens = supabase_adapter.get_google_tokens(user_id)
            if tokens:
                access_token = await get_google_access_token(tokens)
                cal_id = existing.get("calendar_id") or "primary"
                ev = await gcal_client.get_event(access_token, existing["calendar_event_id"], calendar_id=cal_id)
                if ev:
                    prev_desc = ev.get("description") or ""
                    magic_url = f"{PUBLIC_BASE_URL}/verify-doc/{existing.get('magic_token')}"
                    tag = "🚨 CRITICAL DOC" if update_data["critical_flag"] else "✅ DOCS READY"
                    addition = f"\n\n[{tag}] {update_data['clinical_brief'] or ''}\nBoxes: {magic_url}"
                    await gcal_client.patch_event(
                        access_token,
                        existing["calendar_event_id"],
                        description=(prev_desc + addition).strip(),
                        calendar_id=cal_id,
                    )
                    calendar_synced = True
        except Exception as cal_exc:
            print(f"[DOCS] Calendar brief sync warning: {cal_exc}")

    return {"status": "success", "validation_status": "verified", "calendar_synced": calendar_synced}


@router.post("/api/docs/{doc_id}/send-patient-link")
async def send_patient_verify_link(doc_id: str, user: dict = Depends(get_current_user)):
    """Send the document bounding-box verification link to the patient on WhatsApp."""
    user_id = _extract_user_id(user)
    doc = (
        supabase.table("patient_documents")
        .select("*")
        .eq("id", doc_id)
        .eq("user_id", user_id)
        .single()
        .execute()
    ).data
    if not doc:
        raise HTTPException(404, "Document not found")
    phone = doc.get("patient_phone")
    if not phone:
        raise HTTPException(400, "Patient phone number is missing on this document")

    link = f"{PUBLIC_BASE_URL}/verify-doc/{doc['magic_token']}"
    msg = (
        f"📋 *Please Confirm Your Document Details*\n"
        f"Dear {doc.get('patient_name') or 'Patient'},\n"
        f"Tap below to verify the highlighted details read from your uploaded document:\n{link}"
    )
    ok = await send_whatsapp_text_message(to_phone=phone, message_text=msg)
    return {"status": "success" if ok else "failed", "whatsapp_sent": ok, "url": link}


# ═══════════════════════════════════════════════════════════════════════════════
# 2. NO-LOGIN PATIENT MAGIC-LINK ENDPOINTS (/verify-doc/{magic_token})
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/verify-doc/{magic_token}", response_class=HTMLResponse)
async def verify_doc_page(request: Request, magic_token: str):
    return templates.TemplateResponse(request, "verify_doc.html", context={"magic_token": magic_token})


@router.get("/api/public/verify-doc/{magic_token}")
async def get_public_doc(magic_token: str):
    res = (
        supabase.table("patient_documents")
        .select(
            "id, patient_name, patient_phone, doctor_name, doc_type, original_filename, "
            "page_count, page_image_keys, extracted_json, clinical_brief, critical_flag, "
            "validation_status, error_message, magic_token"
        )
        .eq("magic_token", magic_token)
        .single()
        .execute()
    )
    doc = res.data
    if not doc:
        raise HTTPException(404, "Invalid or expired verification link")

    page_urls: List[str] = []
    for k in (doc.get("page_image_keys") or []):
        try:
            page_urls.append(doc_storage.get_file_url(k))
        except Exception:
            pass

    doc["page_urls"] = page_urls
    doc.pop("page_image_keys", None)
    return {"status": "success", "document": doc}


@router.post("/api/public/verify-doc/{magic_token}/upload")
async def public_upload_for_token(magic_token: str, file: UploadFile = File(...)):
    """Allows a patient with a magic upload link to submit a photo/PDF without logging in."""
    existing = (
        supabase.table("patient_documents")
        .select("id, user_id, magic_token")
        .eq("magic_token", magic_token)
        .single()
        .execute()
    ).data
    if not existing:
        raise HTTPException(404, "Invalid link")

    file_bytes = await file.read()
    if not file_bytes or len(file_bytes) > 25 * 1024 * 1024:
        raise HTTPException(400, "Invalid or oversized file (max 25 MB)")

    supabase.table("patient_documents").update(
        {
            "original_filename": file.filename or "patient_upload",
            "mime_type": file.content_type or "application/octet-stream",
            "validation_status": "processing",
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    ).eq("id", existing["id"]).execute()

    asyncio.create_task(
        _run_doc_job(
            doc_id=existing["id"],
            user_id=str(existing["user_id"]),
            file_bytes=file_bytes,
            filename=file.filename or "upload.png",
            mime_type=file.content_type or "application/octet-stream",
            magic_token=magic_token,
        )
    )
    return {"status": "accepted", "validation_status": "processing"}


class PatientConfirmReq(BaseModel):
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    fields: Optional[List[Dict[str, Any]]] = None


@router.post("/api/public/verify-doc/{magic_token}/confirm")
async def public_confirm_doc(magic_token: str, req: PatientConfirmReq):
    existing = (
        supabase.table("patient_documents")
        .select("*")
        .eq("magic_token", magic_token)
        .single()
        .execute()
    ).data
    if not existing:
        raise HTTPException(404, "Invalid link")

    extracted = dict(existing.get("extracted_json") or {})
    if req.fields is not None:
        extracted["fields"] = req.fields

    next_status = "pending_doctor" if existing.get("critical_flag") else "verified"
    supabase.table("patient_documents").update(
        {
            "patient_name": req.patient_name or existing.get("patient_name"),
            "patient_phone": req.patient_phone or existing.get("patient_phone"),
            "extracted_json": extracted,
            "validation_status": next_status,
            "verified_by": "patient",
            "verified_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
    ).eq("id", existing["id"]).execute()

    return {"status": "success", "validation_status": next_status}


# ═══════════════════════════════════════════════════════════════════════════════
# 3. META WHATSAPP INBOUND MEDIA WEBHOOK
# ═══════════════════════════════════════════════════════════════════════════════

@router.get("/api/webhooks/whatsapp")
async def verify_whatsapp_webhook(request: Request):
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge", "")
    expected = os.environ.get("META_WA_VERIFY_TOKEN", "REDACTED_WA_VERIFY_TOKEN")
    if mode == "subscribe" and token == expected:
        return Response(content=challenge, media_type="text/plain")
    raise HTTPException(403, "Invalid WhatsApp verify token")


def _resolve_default_clinic_user_id() -> Optional[str]:
    env_uid = os.environ.get("DEFAULT_CLINIC_USER_ID", "").strip()
    if env_uid:
        return env_uid
    try:
        res = supabase.table("agents").select("user_id").eq("enabled", True).limit(1).execute()
        if res.data:
            return str(res.data[0]["user_id"])
    except Exception:
        pass
    return None


async def _download_meta_media(media_id: str) -> tuple[bytes, str]:
    token = os.environ.get("META_WA_ACCESS_TOKEN", "").strip()
    if not token:
        raise RuntimeError("META_WA_ACCESS_TOKEN not configured")

    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=30.0) as client:
        meta_resp = await client.get(f"https://graph.facebook.com/{GRAPH_VERSION}/{media_id}", headers=headers)
        meta_resp.raise_for_status()
        meta_json = meta_resp.json()
        media_url = meta_json.get("url")
        mime_type = meta_json.get("mime_type", "application/octet-stream")
        if not media_url:
            raise RuntimeError("Missing media download URL from Meta")

        file_resp = await client.get(media_url, headers=headers)
        file_resp.raise_for_status()
        return file_resp.content, mime_type


@router.post("/api/webhooks/whatsapp")
async def receive_whatsapp_webhook(request: Request):
    """Ingest incoming WhatsApp images & PDFs directly into Sarvam Document Intelligence."""
    body = await request.json()
    entries = body.get("entry") or []
    clinic_user_id = _resolve_default_clinic_user_id()
    if not clinic_user_id:
        return {"status": "ignored", "reason": "no_clinic_user"}

    queued = 0
    for entry in entries:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            contacts = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in (value.get("contacts") or [])}
            for msg in value.get("messages") or []:
                mtype = msg.get("type")
                if mtype not in ("image", "document"):
                    continue

                sender_phone = msg.get("from", "")
                sender_name = contacts.get(sender_phone) or ""
                media_obj = msg.get(mtype) or {}
                media_id = media_obj.get("id")
                if not media_id:
                    continue

                filename = media_obj.get("filename") or (f"whatsapp_{media_id}.jpg" if mtype == "image" else f"whatsapp_{media_id}.pdf")
                try:
                    file_bytes, mime_type = await _download_meta_media(media_id)
                except Exception as dl_err:
                    print(f"[WA-DOC] Media download failed ({media_id}): {dl_err}")
                    continue

                doc_id = str(uuid.uuid4())
                magic_token = secrets.token_urlsafe(18)
                norm_phone = normalize_recipient_msisdn(sender_phone) or sender_phone

                supabase.table("patient_documents").insert(
                    {
                        "id": doc_id,
                        "user_id": clinic_user_id,
                        "patient_name": sender_name or None,
                        "patient_phone": f"+{norm_phone}" if norm_phone and not norm_phone.startswith("+") else norm_phone,
                        "source_channel": "whatsapp",
                        "original_filename": filename,
                        "mime_type": mime_type,
                        "storage_key": f"clinics/{clinic_user_id}/pending/{doc_id}_{filename}",
                        "validation_status": "processing",
                        "magic_token": magic_token,
                    }
                ).execute()

                asyncio.create_task(
                    _run_doc_job(
                        doc_id=doc_id,
                        user_id=clinic_user_id,
                        file_bytes=file_bytes,
                        filename=filename,
                        mime_type=mime_type,
                        notify_phone=sender_phone,
                        magic_token=magic_token,
                    )
                )
                queued += 1

    return {"status": "ok", "queued": queued}

