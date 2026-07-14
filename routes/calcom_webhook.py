"""Cal.com webhook handler.

Cal.com fires HTTP POST to /calcom/webhook on booking events.
We translate those events into rows in `scheduled_calls`.

Subscribed events:
  - BOOKING_CREATED      → insert reminder + (optional) followup row(s)
  - BOOKING_CANCELLED    → mark pending rows cancelled
  - BOOKING_RESCHEDULED  → recompute trigger_at on pending reminder row(s)
  - BOOKING_NO_SHOW_UPDATED → insert no_show row to dial later

Security: HMAC-SHA256 of raw body, secret stored in CALCOM_WEBHOOK_SECRET.
Cal.com sends the signature in the `X-Cal-Signature-256` header (hex).
"""
from __future__ import annotations

import os
import hmac
import hashlib
import datetime
import logging
from typing import Optional

from fastapi import APIRouter, Request, HTTPException, Header
from fastapi.responses import JSONResponse

from backend.supabase_client import supabase as sb

log = logging.getLogger("calcom_webhook")

router = APIRouter(prefix="/calcom", tags=["calcom"])

CALCOM_WEBHOOK_SECRET = os.environ.get("CALCOM_WEBHOOK_SECRET", "").strip()

# Map Cal.com event_type_id → (tenant user_id, agent_id) so we know which
# agent handles a booking. Today we have ONE event type for the test agent.
# In the future this is a `cal_event_routes` table.
_EVENT_TYPE_ROUTES = {
    6144093: {
        "user_id": "655b1b48-66b6-4455-9a92-3fcac8c377eb",
        "agent_id": "176c22ff-0a97-4f6a-9a39-e4887dfc965b",
        "doctor_name": "శ్రీనివాస్ కిషోర్",
    },
}


def _verify_signature(body: bytes, signature: Optional[str]) -> bool:
    """HMAC-SHA256 of raw request body. Returns True if signature matches.
    If no secret configured, return True (dev mode) but log a warning."""
    if not CALCOM_WEBHOOK_SECRET:
        log.warning("CALCOM_WEBHOOK_SECRET not set — accepting all webhooks (dev only)")
        return True
    if not signature:
        return False
    expected = hmac.new(CALCOM_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    # Cal.com sends raw hex; some versions prefix "sha256=". Accept either.
    sig = signature.replace("sha256=", "").strip()
    return hmac.compare_digest(expected, sig)


def _route_for(payload: dict) -> Optional[dict]:
    """Resolve which tenant/agent should handle this Cal.com booking."""
    et_id = (payload.get("eventTypeId") or
             (payload.get("eventType") or {}).get("id"))
    if et_id and int(et_id) in _EVENT_TYPE_ROUTES:
        return _EVENT_TYPE_ROUTES[int(et_id)]
    return None


def _extract_phone(payload: dict) -> Optional[str]:
    """Cal.com puts phone in `responses.phone` (when booking form has phone field)
    or sometimes `attendees[0].phoneNumber`. Try a few keys."""
    responses = payload.get("responses") or {}
    phone = responses.get("phone") or responses.get("smsReminderNumber") or ""
    if isinstance(phone, dict):
        phone = phone.get("value", "")
    if not phone:
        attendees = payload.get("attendees") or []
        if attendees:
            phone = attendees[0].get("phoneNumber") or ""
    return (phone or "").strip() or None


def _build_context(payload: dict, route: dict) -> dict:
    """Render context dict that the voice agent will receive at call time."""
    attendees = payload.get("attendees") or []
    patient_name = attendees[0].get("name") if attendees else "Patient"
    start_iso = payload.get("startTime") or ""
    appointment_time = ""
    appointment_date = ""
    try:
        dt = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
        # Convert to IST for the spoken time
        ist = dt.astimezone(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
        appointment_date = ist.strftime("%Y-%m-%d")
        h12 = ist.strftime("%I:%M %p").lstrip("0")
        appointment_time = h12
    except Exception:
        pass
    return {
        "patient_name": patient_name,
        "doctor_name": route.get("doctor_name", "Doctor"),
        "appointment_time": appointment_time,
        "appointment_date": appointment_date,
        "hospital_name": "AIG Hospital ENT",
        "cal_booking_uid": payload.get("uid") or "",
    }


def _compute_trigger_at(start_iso: str, kind: str, offset_value: int, offset_unit: str) -> Optional[datetime.datetime]:
    """Compute when the call should fire, given the appointment start and template offset."""
    try:
        dt = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    except Exception:
        return None
    delta = datetime.timedelta()
    if offset_unit == "minutes_before":
        delta = -datetime.timedelta(minutes=offset_value)
    elif offset_unit == "hours_before":
        delta = -datetime.timedelta(hours=offset_value)
    elif offset_unit == "days_before":
        delta = -datetime.timedelta(days=offset_value)
    elif offset_unit == "days_after":
        delta = datetime.timedelta(days=offset_value)
    else:
        return None
    return dt + delta


def _insert_lead(payload: dict, route: dict, reason: str) -> bool:
    """Create a follow_up_leads row for staff to review and action.
    Returns True if a new lead was created (False if duplicate or no phone)."""
    agent_id = route["agent_id"]
    user_id = route["user_id"]
    phone = _extract_phone(payload)
    if not phone:
        log.warning(f"[CALCOM] no phone in payload uid={payload.get('uid')!r}, skipping")
        return False

    booking_uid = payload.get("uid") or None
    context = _build_context(payload, route)
    patient_name = context.get("patient_name") or "Patient"

    # Parse appointment time for date filtering
    appointment_at = None
    start_iso = payload.get("startTime") or ""
    if start_iso:
        try:
            appointment_at = datetime.datetime.fromisoformat(start_iso.replace("Z", "+00:00")).isoformat()
        except Exception:
            pass

    user_agent_id = agent_id
    if not user_agent_id:
        agent_res = sb.table("agents").select("id").eq("user_id", user_id).limit(1).execute()
        if agent_res.data:
            user_agent_id = agent_res.data[0]["id"]

    try:
        sb.table("follow_up_leads").insert({
            "user_id": user_id,
            "agent_id": user_agent_id,
            "source": "cal.com",
            "reason": reason,
            "source_uid": booking_uid,
            "patient_name": patient_name,
            "phone": phone,
            "context_json": context,
            "appointment_at": appointment_at,
            "status": "pending",
        }).execute()
        log.info(f"[CALCOM] lead created reason={reason} patient={patient_name!r} phone={phone}")
        return True
    except Exception as e:
        # Likely unique-constraint violation on source_uid (duplicate webhook)
        log.info(f"[CALCOM] lead insert skipped (likely dup) uid={booking_uid!r}: {e}")
        return False


@router.post("/webhook")
async def calcom_webhook(
    request: Request,
    x_cal_signature_256: Optional[str] = Header(None, alias="X-Cal-Signature-256"),
):
    """Cal.com webhook endpoint."""
    raw = await request.body()
    if not _verify_signature(raw, x_cal_signature_256):
        log.warning(f"[CALCOM] signature MISMATCH (hdr={x_cal_signature_256!r})")
        raise HTTPException(401, "Invalid signature")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON")

    trigger_event = body.get("triggerEvent") or body.get("type") or ""
    payload = body.get("payload") or body
    route = _route_for(payload)
    if not route:
        log.warning(f"[CALCOM] no route for eventTypeId={payload.get('eventTypeId')!r}")
        return JSONResponse({"ok": True, "skipped": "no_route"})

    log.info(f"[CALCOM] event={trigger_event} uid={payload.get('uid')!r}")

    if trigger_event in ("BOOKING_CREATED", "BOOKING.CREATED"):
        ok = _insert_lead(payload, route, reason="booking_created")
        return {"ok": True, "lead_created": ok}

    if trigger_event in ("BOOKING_CANCELLED", "BOOKING.CANCELLED"):
        uid = payload.get("uid") or ""
        # Mark any pending lead for this booking as dismissed
        if uid:
            sb.table("follow_up_leads").update({"status": "dismissed"}) \
                .eq("source_uid", uid).eq("status", "pending").execute()
        # Also create a cancellation lead so staff can do a recovery call if desired
        ok = _insert_lead(payload, route, reason="cancellation")
        return {"ok": True, "lead_created": ok}

    if trigger_event in ("BOOKING_RESCHEDULED", "BOOKING.RESCHEDULED"):
        # Replace any pending lead with a new one carrying the new startTime
        uid = payload.get("uid") or ""
        if uid:
            sb.table("follow_up_leads").update({"status": "dismissed"}) \
                .eq("source_uid", uid).eq("status", "pending").execute()
        ok = _insert_lead(payload, route, reason="booking_created")  # treat as fresh booking
        return {"ok": True, "lead_created": ok}

    if trigger_event in ("BOOKING_NO_SHOW_UPDATED", "BOOKING.NO_SHOW_UPDATED"):
        ok = _insert_lead(payload, route, reason="no_show")
        return {"ok": True, "lead_created": ok}

    return {"ok": True, "ignored_event": trigger_event}
