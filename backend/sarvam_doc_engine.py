"""Sarvam Vision Document Intelligence + Bounding-Box Grounded Extraction Engine.

Flow:
1. Normalize mobile images (EXIF transpose) or render PDF pages to PNG via PyMuPDF.
2. Upload raw document + rendered page PNGs to private encrypted S3 (ap-south-1).
3. Run Sarvam Document Intelligence (`output_format="html"`) and parse `metadata/page_*.json`
   blocks containing `block_id`, `bbox_norm`, `coordinates`, `confidence`, and `text`.
4. Structure fields with Groq JSON mode, linking every extracted field to source `block_id`s
   and computing combined bounding boxes for the side-by-side validation UI.
"""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
import zipfile
import asyncio
from typing import Any, Dict, List, Optional, Tuple

import pymupdf
from PIL import Image, ImageOps
from groq import AsyncGroq
from sarvamai import SarvamAI

from backend import doc_storage


MAX_RENDER_PAGES = 10


def _get_sarvam_key() -> str:
    return (
        os.environ.get("SARVAM_TTS_API_KEY")
        or os.environ.get("SARVAM_API_KEY")
        or os.environ.get("SARVAM_STT_API_KEY")
        or ""
    ).strip()


def normalize_and_render_pages(
    *,
    file_bytes: bytes,
    filename: str,
    mime_type: str,
    s3_prefix: str,
) -> Tuple[str, bytes, str, List[str]]:
    """
    Upload original file and rendered PNG pages to Supabase Storage.
    Returns: (raw_storage_key, sarvam_upload_bytes, sarvam_filename, page_image_keys)
    """
    ext = os.path.splitext(filename or "")[1].lower()
    is_pdf = ext == ".pdf" or "pdf" in (mime_type or "").lower()

    page_image_keys: List[str] = []

    if is_pdf:
        raw_key = f"{s3_prefix}/original.pdf"
        doc_storage.upload_bytes(raw_key, file_bytes, content_type="application/pdf")

        doc = pymupdf.open(stream=file_bytes, filetype="pdf")
        try:
            total = min(len(doc), MAX_RENDER_PAGES)
            for idx in range(total):
                page = doc.load_page(idx)
                pix = page.get_pixmap(dpi=150, alpha=False)
                png_bytes = pix.tobytes("png")
                page_key = f"{s3_prefix}/page_{idx + 1:03d}.png"
                doc_storage.upload_bytes(page_key, png_bytes, content_type="image/png")
                page_image_keys.append(page_key)
        finally:
            doc.close()

        return raw_key, file_bytes, "document.pdf", page_image_keys

    # Image path: fix phone EXIF rotation so Sarvam bounding boxes align 1:1 with browser display
    img = Image.open(io.BytesIO(file_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")

    out_buf = io.BytesIO()
    img.save(out_buf, format="PNG")
    oriented_png = out_buf.getvalue()

    raw_key = f"{s3_prefix}/original.png"
    page_key = f"{s3_prefix}/page_001.png"
    doc_storage.upload_bytes(raw_key, oriented_png, content_type="image/png")
    doc_storage.upload_bytes(page_key, oriented_png, content_type="image/png")
    page_image_keys.append(page_key)

    return raw_key, oriented_png, "document.png", page_image_keys


def _run_sarvam_sync(
    file_bytes: bytes,
    upload_filename: str,
    language: str = "en-IN",
) -> Tuple[str, List[Dict[str, Any]]]:
    """Run Sarvam Document Intelligence synchronously and extract page block metadata."""
    api_key = _get_sarvam_key()
    if not api_key:
        raise RuntimeError("SARVAM_API_KEY is not configured")

    client = SarvamAI(api_subscription_key=api_key)
    job = client.document_intelligence.create_job(language=language, output_format="html")

    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = os.path.join(tmpdir, upload_filename)
        out_zip = os.path.join(tmpdir, "sarvam_output.zip")
        with open(in_path, "wb") as f:
            f.write(file_bytes)

        job.upload_file(in_path)
        job.start()
        status = job.wait_until_complete(poll_interval=2.0, timeout=120.0)
        if status.job_state == "Failed":
            raise RuntimeError(f"Sarvam Document Intelligence job {job.job_id} failed")

        job.download_output(out_zip)

        pages: List[Dict[str, Any]] = []
        if zipfile.is_zipfile(out_zip):
            with zipfile.ZipFile(out_zip, "r") as zf:
                meta_files = sorted(
                    n for n in zf.namelist() if re.search(r"metadata/page_\d+\.json$", n)
                )
                for mf in meta_files:
                    page_data = json.loads(zf.read(mf).decode("utf-8"))
                    pages.append(
                        {
                            "page_num": page_data.get("page_num", len(pages) + 1),
                            "image_width": page_data.get("image_width"),
                            "image_height": page_data.get("image_height"),
                            "blocks": page_data.get("blocks", []),
                        }
                    )

        return job.job_id, pages


VALID_DOC_TYPES = (
    "prescription",
    "lab_report",
    "imaging_report",
    "discharge_summary",
    "referral",
    "consent_form",
    "id_insurance",
    "bill_invoice",
    "other",
)


async def structure_blocks_with_llm(
    pages: List[Dict[str, Any]],
    doc_type_hint: str = "",
) -> Dict[str, Any]:
    """Classify document and extract structured fields grounded to Sarvam block_ids."""
    compact_blocks: List[Dict[str, Any]] = []
    block_lookup: Dict[str, Dict[str, Any]] = {}

    for p in pages:
        pnum = p.get("page_num", 1)
        for b in p.get("blocks", []):
            bid = b.get("block_id")
            text = (b.get("text") or "").strip()
            if not bid or not text:
                continue
            block_lookup[bid] = {
                "page": pnum,
                "bbox_norm": b.get("bbox_norm"),
                "coordinates": b.get("coordinates"),
                "confidence": b.get("confidence", 0.0),
                "text": text,
            }
            compact_blocks.append({"block_id": bid, "page": pnum, "text": text})

    hint_clean = (doc_type_hint or "").strip().lower()
    if hint_clean not in VALID_DOC_TYPES:
        hint_clean = ""

    if not compact_blocks:
        return {
            "doc_type": hint_clean or "other",
            "patient_name": None,
            "patient_phone": None,
            "patient_email": None,
            "doctor_name": None,
            "handwritten_notes": None,
            "important_highlights": [],
            "clinical_brief": "No readable text blocks detected in document.",
            "critical_flag": False,
            "fields": [],
            "avg_confidence": 0.0,
        }

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not groq_key:
        # Fallback without LLM if GROQ_API_KEY missing
        all_text = " ".join(b["text"] for b in compact_blocks)[:300]
        return {
            "doc_type": hint_clean or "other",
            "patient_name": None,
            "patient_phone": None,
            "patient_email": None,
            "doctor_name": None,
            "handwritten_notes": None,
            "important_highlights": [],
            "clinical_brief": all_text,
            "critical_flag": False,
            "fields": [
                {
                    "key": b["block_id"],
                    "label": f"Text Block ({b['block_id']})",
                    "value": b["text"],
                    "flag": "normal",
                    "is_handwritten": False,
                    "block_ids": [b["block_id"]],
                    "confidence": block_lookup[b["block_id"]]["confidence"],
                    "boxes": [
                        {
                            "block_id": b["block_id"],
                            "page": block_lookup[b["block_id"]]["page"],
                            "bbox_norm": block_lookup[b["block_id"]]["bbox_norm"],
                        }
                    ],
                }
                for b in compact_blocks[:20]
            ],
            "avg_confidence": round(
                sum(v["confidence"] for v in block_lookup.values()) / max(len(block_lookup), 1),
                3,
            ),
        }

    hint_clause = (
        f"\nStaff indicated this document is likely '{hint_clean}' — use it unless the OCR clearly contradicts it."
        if hint_clean else ""
    )

    system_prompt = (
        "You are a clinical & billing document extraction engine for an Indian clinic / hospital. "
        "Given OCR blocks with block_id, page, and text, classify the document and extract structured fields. "
        "Every extracted field MUST cite exact block_id(s) from the input so the UI can draw bounding boxes.\n"
        f"{hint_clause}\n"
        "Return strict JSON matching:\n"
        "{\n"
        '  "doc_type": "prescription|lab_report|imaging_report|discharge_summary|referral|consent_form|id_insurance|bill_invoice|other",\n'
        '  "patient_name": string or null,\n'
        '  "patient_phone": string or null,\n'
        '  "patient_email": string or null,\n'
        '  "doctor_name": string or null,\n'
        '  "document_date": string or null,\n'
        '  "follow_up_instruction": string or null,\n'
        '  "handwritten_notes": "Summary of any handwritten doctor/clinical notes, dosages, signatures, or margin remarks (null if none)",\n'
        '  "important_highlights": ["Up to 5 short bullet strings calling out the most important medical, handwritten, or payment facts"],\n'
        '  "clinical_brief": "Concise 1-2 line doctor/desk cheat-sheet summary of key clinical/billing takeaways",\n'
        '  "critical_flag": boolean (true if severely abnormal lab value, emergency, or urgent discrepancy),\n'
        '  "fields": [\n'
        '    {"key": "snake_case_key", "label": "Human Label", "value": "Extracted Value", "flag": "normal|check|critical", "is_handwritten": boolean, "block_ids": ["p1-b1"]}\n'
        "  ]\n"
        "}\n"
        "Extraction priorities by document type:\n"
        "- prescription: diagnosis, chief complaints, medications (drug + dose + frequency + duration), advised tests, handwritten doctor notes.\n"
        "- bill_invoice: invoice_no, payer_name, total_amount, paid_amount, balance_due, payment_mode (UPI/Card/Cash), utr_or_txn_id, payment_status.\n"
        "- id_insurance: insurer_or_tpa, policy_number, member_id, insured_name, valid_until, id_number.\n"
        "- lab_report / imaging_report: test names, numeric values, units, reference ranges, abnormal/critical findings.\n"
        "Never invent values not present in blocks. Set is_handwritten=true and flag='check' for handwritten or low-clarity entries, and flag='critical' for urgent/abnormal findings."
    )

    client = AsyncGroq(api_key=groq_key)
    resp = await client.chat.completions.create(
        model=os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile"),
        temperature=0.1,
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps({"blocks": compact_blocks[:220]})},
        ],
    )
    parsed = json.loads(resp.choices[0].message.content)

    doc_type = str(parsed.get("doc_type") or "").strip().lower()
    if doc_type not in VALID_DOC_TYPES:
        doc_type = hint_clean or "other"
    if hint_clean and doc_type == "other":
        doc_type = hint_clean
    parsed["doc_type"] = doc_type

    enriched_fields: List[Dict[str, Any]] = []
    confs: List[float] = []

    for f in parsed.get("fields", []):
        bids = [bid for bid in (f.get("block_ids") or []) if bid in block_lookup]
        boxes = [
            {
                "block_id": bid,
                "page": block_lookup[bid]["page"],
                "bbox_norm": block_lookup[bid]["bbox_norm"],
            }
            for bid in bids
            if block_lookup[bid].get("bbox_norm")
        ]
        f_confs = [float(block_lookup[bid]["confidence"]) for bid in bids]
        f_conf = round(sum(f_confs) / len(f_confs), 3) if f_confs else 0.75
        confs.append(f_conf)

        is_hw = bool(f.get("is_handwritten", False))
        flag = f.get("flag", "normal")
        if flag == "normal" and (f_conf < 0.72 or is_hw):
            flag = "check"

        enriched_fields.append(
            {
                "key": f.get("key") or f"field_{len(enriched_fields)+1}",
                "label": f.get("label") or "Field",
                "value": f.get("value") or "",
                "flag": flag if flag in ("normal", "check", "critical") else "normal",
                "is_handwritten": is_hw,
                "confidence": f_conf,
                "block_ids": bids,
                "boxes": boxes,
            }
        )

    all_block_confs = [float(v["confidence"]) for v in block_lookup.values()]
    avg_conf = round(
        (sum(confs) / len(confs)) if confs else (sum(all_block_confs) / max(len(all_block_confs), 1)),
        3,
    )

    parsed["fields"] = enriched_fields
    parsed["avg_confidence"] = avg_conf
    if not isinstance(parsed.get("important_highlights"), list):
        parsed["important_highlights"] = []
    return parsed


async def process_document_pipeline(
    *,
    file_bytes: bytes,
    filename: str,
    mime_type: str,
    s3_prefix: str,
    language: str = "en-IN",
    doc_type_hint: str = "",
) -> Dict[str, Any]:
    """Full pipeline: Supabase upload + PDF/image normalization -> Sarvam OCR -> LLM field grounding."""
    raw_key, upload_bytes, upload_name, page_keys = await asyncio.to_thread(
        normalize_and_render_pages,
        file_bytes=file_bytes,
        filename=filename,
        mime_type=mime_type,
        s3_prefix=s3_prefix,
    )
    job_id, pages = await asyncio.to_thread(
        _run_sarvam_sync,
        upload_bytes,
        upload_name,
        language,
    )
    structured = await structure_blocks_with_llm(pages, doc_type_hint=doc_type_hint)

    return {
        "storage_key": raw_key,
        "page_image_keys": page_keys,
        "page_count": len(page_keys),
        "sarvam_job_id": job_id,
        "raw_ocr_blocks": pages,
        "extracted_json": structured,
        "doc_type": structured.get("doc_type", "other"),
        "patient_name": structured.get("patient_name"),
        "patient_phone": structured.get("patient_phone"),
        "patient_email": structured.get("patient_email"),
        "doctor_name": structured.get("doctor_name"),
        "handwritten_notes": structured.get("handwritten_notes"),
        "important_highlights": structured.get("important_highlights", []),
        "clinical_brief": structured.get("clinical_brief"),
        "critical_flag": bool(structured.get("critical_flag", False)),
        "confidence_score": float(structured.get("avg_confidence", 0.0)),
    }

