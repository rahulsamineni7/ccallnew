"""REST API for the Scheduled Calls UI.

Endpoints (all auth-required, scoped to current user):
  GET    /api/scheduled_calls                 — list rows (filterable by status)
  POST   /api/scheduled_calls/{id}/cancel     — cancel a pending row
  POST   /api/scheduled_calls/{id}/retry      — retry a failed row now
  POST   /api/scheduled_calls/manual          — schedule a manual one-off call

  GET    /api/scheduled_call_templates        — list current user's templates
  PATCH  /api/scheduled_call_templates/{id}   — edit a template

  GET    /api/follow_ups                      — leads (filter by date/status/reason)
  POST   /api/follow_ups/run                  — schedule N selected leads as a campaign
  POST   /api/follow_ups/{id}/dismiss         — drop a lead without calling
  POST   /api/follow_ups/manual               — create a manual lead

  GET    /api/scheduled_call_campaigns        — list campaigns with progress
"""
from __future__ import annotations

import datetime as dt
from typing import Optional, Literal, List

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.supabase_client import supabase as sb, supabase_adapter
from dependencies import get_current_user
from cal_com_integration import calcom
from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_calendar_integration import gcal_client
import re

router = APIRouter(prefix="/api", tags=["scheduled_calls"])


# ─────────────────────────────────────────────────────────────────────
# Models
# ─────────────────────────────────────────────────────────────────────
class TemplateUpdate(BaseModel):
    enabled: Optional[bool] = None
    offset_value: Optional[int] = None
    offset_unit: Optional[Literal["minutes_before","hours_before","days_before","days_after"]] = None
    greeting: Optional[str] = None
    instructions: Optional[str] = None


class ManualSchedule(BaseModel):
    agent_id: str
    phone: str
    trigger_at: str                         # ISO8601 timestamp
    patient_name: str
    reason: Optional[str] = "Consultation"
    appointment_time: Optional[str] = None
    doctor_name: Optional[str] = None
    greeting: Optional[str] = None          # if provided, overrides template greeting
    instructions: Optional[str] = None      # appended to system prompt for this call


class FetchCalcomBookings(BaseModel):
    agent_id: str
    date: str                               # YYYY-MM-DD
    offset_minutes: Optional[int] = 60      # minutes before appointment to call


def _format_12h(time_str: str) -> str:
    """Convert '10:00' -> '10:00 AM', '18:00' -> '6:00 PM'"""
    try:
        parts = time_str.strip().split(":")
        h = int(parts[0])
        m = int(parts[1]) if len(parts) > 1 else 0
        suffix = "PM" if h >= 12 else "AM"
        h12 = h if h <= 12 else h - 12
        if h12 == 0:
            h12 = 12
        return f"{h12}:{m:02d} {suffix}" if m != 0 else f"{h12}:00 {suffix}"
    except Exception:
        return time_str


# ─────────────────────────────────────────────────────────────────────
# List + cancel + retry + manual
# ─────────────────────────────────────────────────────────────────────
@router.get("/scheduled_calls")
async def list_scheduled_calls(
    status: Optional[str] = Query(None, description="pending|dialing|dialed|cancelled|failed"),
    limit: int = Query(100, le=500),
    user = Depends(get_current_user),
):
    q = sb.table("scheduled_calls").select("*").eq("user_id", user.id) \
        .order("trigger_at").limit(limit)
    if status:
        q = q.eq("status", status)
    r = q.execute()
    return {"rows": r.data or []}


@router.post("/scheduled_calls/{row_id}/cancel")
async def cancel_scheduled_call(row_id: str, user = Depends(get_current_user)):
    r = sb.table("scheduled_calls").select("status,user_id").eq("id", row_id).single().execute()
    if not r.data or r.data["user_id"] != user.id:
        raise HTTPException(404, "Not found")
    if r.data["status"] not in ("pending",):
        raise HTTPException(400, f"Cannot cancel a row in status '{r.data['status']}'")
    sb.table("scheduled_calls").update({"status": "cancelled"}).eq("id", row_id).execute()
    return {"ok": True}


@router.post("/scheduled_calls/{row_id}/retry")
async def retry_scheduled_call(row_id: str, user = Depends(get_current_user)):
    r = sb.table("scheduled_calls").select("status,user_id").eq("id", row_id).single().execute()
    if not r.data or r.data["user_id"] != user.id:
        raise HTTPException(404, "Not found")
    sb.table("scheduled_calls").update({
        "status": "pending",
        "trigger_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "retries": 0,
        "last_error": None,
    }).eq("id", row_id).execute()
    return {"ok": True}


@router.post("/scheduled_calls/manual")
async def manual_schedule(body: ManualSchedule, user = Depends(get_current_user)):
    # Verify agent belongs to this user
    a = sb.table("agents").select("id,user_id,name").eq("id", body.agent_id).single().execute()
    if not a.data or a.data["user_id"] != user.id:
        raise HTTPException(404, "Agent not found")

    try:
        trigger = dt.datetime.fromisoformat(body.trigger_at.replace("Z","+00:00"))
    except Exception:
        raise HTTPException(400, "trigger_at must be ISO8601")

    # Get the 'custom' template if exists, else fall back to any template for this agent
    tpl = sb.table("scheduled_call_templates").select("*") \
        .eq("agent_id", body.agent_id).eq("kind", "custom").limit(1).execute()
    tpl_row = (tpl.data or [None])[0]
    template_id = tpl_row["id"] if tpl_row else None

    context = {
        "patient_name": body.patient_name,
        "reason": body.reason or "Consultation",
        "appointment_time": body.appointment_time or body.trigger_at,
        "appointment_at": body.appointment_time or body.trigger_at,
        "doctor_name": body.doctor_name or "",
    }
    # If caller provided a greeting/instructions override, attach them in context_json
    # under reserved keys; worker reads template first, then overlays these.
    if body.greeting:
        context["_override_greeting"] = body.greeting
    if body.instructions:
        context["_override_instructions"] = body.instructions

    ins = sb.table("scheduled_calls").insert({
        "user_id": user.id,
        "agent_id": body.agent_id,
        "template_id": template_id,
        "phone": body.phone,
        "trigger_at": trigger.isoformat(),
        "kind": "custom",
        "context_json": context,
        "status": "pending",
        "created_by": user.id,
    }).execute()
    return {"ok": True, "id": (ins.data or [{}])[0].get("id")}


@router.post("/scheduled_calls/fetch_calcom_reminders")
async def fetch_calcom_reminders(body: FetchCalcomBookings, user = Depends(get_current_user)):
    # Verify agent belongs to user
    a = sb.table("agents").select("user_id").eq("id", body.agent_id).single().execute()
    if not a.data or a.data["user_id"] != user.id:
        raise HTTPException(404, "Agent not found")
        
    # Get user token for GCal
    user_token = None
    try:
        user_token = supabase_adapter.get_google_tokens(user.id)
    except Exception as e:
        print(f"[RECALL] Error getting google tokens: {e}")
        
    if not user_token or not user_token.get("refresh_token"):
        raise HTTPException(400, "Google Calendar is not connected for this account.")
        
    try:
        creds = Credentials(
            token=None,
            refresh_token=user_token["refresh_token"],
            token_uri=TOKEN_URI,
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
        )
        creds.refresh(Request())
        access_token = creds.token
    except Exception as e:
        raise HTTPException(400, f"Failed to refresh Google token: {e}")

    cal_ids = set(["primary"])
    # Resolve calendars from metadata or settings
    agent_data = sb.table("agents").select("metadata").eq("id", body.agent_id).single().execute()
    if agent_data.data:
        meta_json = agent_data.data.get("metadata") or {}
        docs = meta_json.get("google_sheets_config", {}).get("doctors", [])
        for doc in docs:
            cid = doc.get("calendar_id")
            if cid:
                cal_ids.add(cid)
                
    try:
        settings_full = supabase_adapter.get_app_options(user.id) or {}
        docs = settings_full.get("doctors", [])
        for doc in docs:
            cid = doc.get("calendar_id")
            if cid:
                cal_ids.add(cid)
    except Exception as e:
        print(f"[RECALL] Error reading settings: {e}")

    # Query events for target day in IST
    day_start = f"{body.date}T00:00:00+05:30"
    day_end = f"{body.date}T23:59:59+05:30"
    
    all_events = []
    seen_ids = set()
    for cal_id in cal_ids:
        try:
            events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
            for ev in events:
                ev_id = ev.get("id")
                if ev_id and ev_id not in seen_ids and ev.get("status") != "cancelled":
                    seen_ids.add(ev_id)
                    # Remember WHICH calendar this event came from. An event id alone is not
                    # addressable in the Google API — every later get/patch needs the calendar
                    # too, and these events come from the doctors' calendars, not `primary`.
                    # Dropping it made the post-call write-back 404 on "primary".
                    ev["_source_calendar_id"] = cal_id
                    all_events.append(ev)
        except Exception as e:
            print(f"[RECALL] Error fetching calendar {cal_id}: {e}")

    bookings = []
    for ev in all_events:
        summary = ev.get("summary") or ""
        desc = ev.get("description") or ""
        
        patient_name = "Patient"
        patient_phone = None

        # The DOCTOR is in the event we are already reading ("Doctor: X" in the description,
        # or "(X)" at the end of the summary) and was being thrown away — so the follow-up
        # lead carried no doctor_name and every scheduled call said "Dr. the doctor" out
        # loud. Same class of loss as the calendar id: the value is free right here.
        doctor_name = _doctor_from_desc(summary, desc)

        # Search description for "Patient: [name]" or "Name: [name]"
        m_patient = re.search(r'(?i)(?:Patient|Name):\s*(.*)', desc)
        if m_patient:
            patient_name = m_patient.group(1).split('\n')[0].strip()
        else:
            # Fallback parsing summary
            if " - " in summary:
                parts = summary.split(" - ", 1)
                tail = parts[1]
                if " (" in tail:
                    patient_name = tail.split(" (", 1)[0].strip()
                else:
                    patient_name = tail.strip()
            else:
                patient_name = summary.strip()
                
        # Search description for "Number: [phone]" or "Phone: [phone]"
        m_phone = re.search(r'(?i)(?:Number|Phone):\s*([+\d\s-]+)', desc)
        if m_phone:
            patient_phone = re.sub(r'[^\d+]', '', m_phone.group(1).strip())
        else:
            # Search for loose 10 digit or +91 number in description
            m_phone_loose = re.search(r'\b(\d{10})\b', desc)
            if m_phone_loose:
                patient_phone = m_phone_loose.group(1)
            else:
                m_phone_loose2 = re.search(r'(\+91\d{10})', desc)
                if m_phone_loose2:
                    patient_phone = m_phone_loose2.group(1)
                    
        # Check attendees
        if not patient_phone:
            attendees = ev.get("attendees", [])
            for att in attendees:
                ph = att.get("phoneNumber")
                if ph:
                    patient_phone = ph
                    break
                    
        # Check location
        if not patient_phone and ev.get("location"):
            m_loc = re.search(r'\b(\d{10})\b', ev.get("location", ""))
            if m_loc:
                patient_phone = m_loc.group(1)
                
        if not patient_phone:
            continue
            
        start_time = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
        if not start_time:
            continue
            
        # Normalize phone
        patient_phone = re.sub(r'\D', '', patient_phone)
        if len(patient_phone) == 10:
            patient_phone = f"+91{patient_phone}"
        elif len(patient_phone) > 10 and not patient_phone.startswith("+"):
            patient_phone = f"+{patient_phone}"
            
        bookings.append({
            "uid": ev.get("id"),
            "calendar_id": ev.get("_source_calendar_id") or "primary",
            "start_time": start_time,
            "patient_name": patient_name,
            "patient_phone": patient_phone,
            "doctor_name": doctor_name,
        })

    if not bookings:
        return {"ok": True, "created": 0, "message": "No bookings found on Google Calendar for this date."}
        
    # Get custom template
    tpl = sb.table("scheduled_call_templates").select("*") \
        .eq("agent_id", body.agent_id).eq("kind", "custom").limit(1).execute()
    tpl_row = (tpl.data or [None])[0]
    template_id = tpl_row["id"] if tpl_row else None
 
    # Fetch existing scheduled calls to avoid duplicates
    existing = sb.table("scheduled_calls").select("context_json").eq("user_id", user.id).execute()
    existing_uids = set()
    for row in (existing.data or []):
        ctx = row.get("context_json") or {}
        uid = ctx.get("_calcom_uid") or ctx.get("_gcal_event_id")
        if uid:
            existing_uids.add(uid)
 
    created = 0
    inserts = []
    for b in bookings:
        uid = b["uid"]
        if uid in existing_uids:
            continue
            
        try:
            if "+" in b["start_time"] or b["start_time"].count("-") > 2:
                start_dt = dt.datetime.fromisoformat(b["start_time"])
            else:
                start_dt = dt.datetime.fromisoformat(b["start_time"]).replace(
                    tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))
                )
            trigger = start_dt - dt.timedelta(minutes=body.offset_minutes)
        except:
            continue
            
        context = {
            "patient_name": b["patient_name"],
            # Carried so the spoken greeting can name the doctor instead of "Dr. the doctor".
            "doctor_name": b.get("doctor_name") or "",
            "reason": "Appointment Reminder",
            "appointment_at": b["start_time"],
            "appointment_time": b["start_time"],
            "_gcal_event_id": uid,
            "_calcom_uid": uid,  # Map to both fields for safety
            # The calendar the event actually lives on — required to read or patch it later
            # (post-call feedback/rating write-back). Without it the write-back has to guess.
            "_gcal_calendar_id": b.get("calendar_id") or "primary",
        }
        
        inserts.append({
            "user_id": user.id,
            "agent_id": body.agent_id,
            "template_id": template_id,
            "phone": b["patient_phone"],
            "trigger_at": trigger.isoformat(),
            "kind": "custom",
            "context_json": context,
            "status": "pending",
            "created_by": user.id,
        })
        
    if inserts:
        sb.table("scheduled_calls").insert(inserts).execute()
        created = len(inserts)
        
    return {"ok": True, "created": created, "message": f"Successfully imported {created} reminders from Google Calendar."}


# ─────────────────────────────────────────────────────────────────────
# Templates
# ─────────────────────────────────────────────────────────────────────
@router.get("/scheduled_call_templates")
async def list_templates(user = Depends(get_current_user)):
    r = sb.table("scheduled_call_templates").select("*").eq("user_id", user.id) \
        .order("agent_id").order("kind").execute()
    return {"templates": r.data or []}


@router.patch("/scheduled_call_templates/{tpl_id}")
async def update_template(tpl_id: str, body: TemplateUpdate, user = Depends(get_current_user)):
    r = sb.table("scheduled_call_templates").select("user_id").eq("id", tpl_id).single().execute()
    if not r.data or r.data["user_id"] != user.id:
        raise HTTPException(404, "Not found")
    payload = {k: v for k, v in body.model_dump().items() if v is not None}
    if not payload:
        return {"ok": True, "noop": True}
    payload["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    sb.table("scheduled_call_templates").update(payload).eq("id", tpl_id).execute()
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────
# Follow-up leads (Cal.com inbox)
# ─────────────────────────────────────────────────────────────────────
class ManualLead(BaseModel):
    agent_id: str
    patient_name: str
    phone: str
    reason: Optional[str] = "manual"
    appointment_at: Optional[str] = None
    category: Optional[str] = "post_surgery"
    context: Optional[dict] = None
    status: Optional[str] = "scheduled"


class RunBody(BaseModel):
    lead_ids: List[str]
    agent_id: str
    mode: Literal["sequential", "parallel"] = "sequential"
    trigger_at: Optional[str] = None              # ISO; None = "now"
    greeting: str
    instructions: str = ""
    campaign_name: Optional[str] = None
    campaign_type: Optional[str] = None           # feedback/lab_results/no_show/... drives per-kind prompt+tools+write-back


@router.get("/scheduled_call_prompts")
async def get_scheduled_call_prompt(kind: str, lang: str = "en", clinic: str = "", user = Depends(get_current_user)):
    """Return the premade greeting + instructions for a campaign category, straight from
    the code we built (scheduled_calls_worker._KIND_GREETINGS / _KIND_PROMPTS) — single
    source of truth so the dashboard preview matches what the live call actually uses.
    Also returns the canonical list of categories when kind is empty/unknown."""
    try:
        from routes.scheduled_calls_worker import (
            _canon_kind, _kind_greeting, _kind_prompt_block, _KIND_PROMPTS,
        )
    except Exception as e:
        raise HTTPException(500, f"prompt module unavailable: {e}")

    canon = _canon_kind(kind)
    if lang not in ("en", "te", "hi"):
        lang = "en"
    # Preview context — real values are merged per-lead at call time; here we show tokens.
    # keep_tokens=True is ESSENTIAL: whatever this returns is what the dashboard puts in the
    # textarea and then stores verbatim as `_override_greeting`. Rendered with an empty ctx
    # the per-lead fallbacks bake in permanently and every patient on the campaign hears
    # "Hi , this is the clinic — ... with Dr. the doctor". The tokens must survive to the
    # worker, which fills them per lead via _render().
    ctx = {"language": lang}
    greeting = _kind_greeting(canon, ctx, clinic or "the clinic", keep_tokens=True)
    instructions = _kind_prompt_block(canon, ctx, clinic or "the clinic", keep_tokens=True)
    return {
        "kind": canon,
        "known": canon in _KIND_PROMPTS,
        "greeting": greeting or "",
        "instructions": instructions or "",
        "categories": sorted(_KIND_PROMPTS.keys()),
    }


def _dedupe_lead_list(raw_leads: list) -> list:
    """Deduplicates appointments by normalized phone number and appointment time slot (+/- 15 mins)."""
    if not raw_leads:
        return []
    seen = {}
    deduped = []
    for l in raw_leads:
        phone_digits = re.sub(r'\D', '', str(l.get("phone") or ""))
        p10 = phone_digits[-10:] if len(phone_digits) >= 10 else phone_digits
        appt_str = l.get("appointment_at")
        slot_key = None
        if p10 and appt_str:
            try:
                t = dt.datetime.fromisoformat(appt_str.replace("Z", "+00:00"))
                # 15-minute slot index
                slot_mins = int(t.timestamp() // 900)
                slot_key = (p10, slot_mins)
            except Exception:
                slot_key = (p10, appt_str)
        
        if not slot_key:
            deduped.append(l)
            continue
            
        if slot_key in seen:
            existing = seen[slot_key]
            # Preference criteria:
            # 1. 'scheduled' status over 'pending'
            # 2. 'bahmni_ehr' source over other sources
            prefer_new = False
            if l.get("status") == "scheduled" and existing.get("status") != "scheduled":
                prefer_new = True
            elif l.get("source") == "bahmni_ehr" and existing.get("source") != "bahmni_ehr":
                prefer_new = True
            
            merged_ctx = {}
            if isinstance(existing.get("context_json"), dict):
                merged_ctx.update(existing["context_json"])
            if isinstance(l.get("context_json"), dict):
                merged_ctx.update(l["context_json"])
                
            if prefer_new:
                l["context_json"] = merged_ctx
                if existing.get("patient_name") and existing["patient_name"] != "Patient" and (not l.get("patient_name") or l["patient_name"] == "Patient"):
                    l["patient_name"] = existing["patient_name"]
                try:
                    idx = deduped.index(existing)
                    deduped[idx] = l
                except ValueError:
                    deduped.append(l)
                seen[slot_key] = l
            else:
                existing["context_json"] = merged_ctx
                if l.get("patient_name") and l["patient_name"] != "Patient" and (not existing.get("patient_name") or existing["patient_name"] == "Patient"):
                    existing["patient_name"] = l["patient_name"]
        else:
            seen[slot_key] = l
            deduped.append(l)
    return deduped


@router.get("/follow_ups")
async def list_follow_ups(
    date: Optional[str] = Query(None, description="YYYY-MM-DD; filter leads whose appointment_at falls on this date"),
    filter_type: Optional[str] = Query(None, description="due_today | due_this_week | scheduled | completed | all"),
    status: Optional[str] = Query(None, description="Filter by lead status; omit or 'all' to return every lead regardless of status"),
    reason: Optional[str] = Query(None),
    agent_id: Optional[str] = Query(None),
    walkins_only: bool = Query(False, description="If True, only return leads created as or converted to walk-ins"),
    limit: int = Query(300, le=1000),
    user = Depends(get_current_user),
):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    status_str = str(status) if (status is not None and isinstance(status, str)) else None
    reason_str = str(reason) if (reason is not None and isinstance(reason, str)) else None
    filter_type_str = str(filter_type) if (filter_type is not None and isinstance(filter_type, str)) else None
    date_str = str(date) if (date is not None and isinstance(date, str)) else None
    agent_id_str = str(agent_id) if (agent_id is not None and isinstance(agent_id, str)) else None

    print(f"[FOLLOW-UPS GET] user_id={user_id}, date={date_str!r}, filter_type={filter_type_str!r}, status={status_str!r}, reason={reason_str!r}, walkins_only={walkins_only}")
    
    # Base query for user leads
    q = sb.table("follow_up_leads").select("*").eq("user_id", str(user_id))
    if status_str and status_str.lower() != "all":
        q = q.eq("status", status_str)
    if reason_str and reason_str.lower() != "all":
        q = q.eq("reason", reason_str)
    if agent_id_str:
        q = q.eq("agent_id", agent_id_str)

    # --- AUTO-SYNC BAHMNI EHR APPOINTMENTS & LAB REPORTS (Only for appointments view, never for walk-ins) ---
    if not walkins_only:
        try:
            from backend.bahmni_openmrs_client import bahmni_client
            user_agent_id = agent_id
            if not user_agent_id:
                ag_r = sb.table("agents").select("id").eq("user_id", str(user_id)).limit(1).execute()
                if ag_r.data:
                    user_agent_id = ag_r.data[0]["id"]
                else:
                    user_agent_id = "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"

            # 1. Sync appointments
            ehr_appts = bahmni_client.list_appointments(date_str)
            for appt in (ehr_appts or []):
                if appt.get("status") == "CANCELLED":
                    continue
                b_id = appt.get("booking_id") or appt.get("token")
                p_name = appt.get("patient_name") or "Patient"
                p_phone = appt.get("phone") or "+919876543210"
                clean_p = re.sub(r'\D', '', str(p_phone))
                if len(clean_p) == 10:
                    p_phone = f"+91{clean_p}"
                elif len(clean_p) > 10 and not str(p_phone).startswith("+"):
                    p_phone = f"+{clean_p}"

                start_iso = appt.get("start_time") or f"{appt.get('date')}T{appt.get('time')}:00+05:30"
                doc_name = appt.get("doctor") or "Dr. Srinivas Kishore"
                uhid = appt.get("uhid") or ""

                try:
                    # Check if lead exists by source_uid first
                    existing = sb.table("follow_up_leads").select("id,source,source_uid,patient_name,context_json").eq("user_id", str(user_id)).eq("source_uid", b_id).limit(1).execute()
                    matched_lead_id = None
                    existing_ctx = {}
                    
                    if existing.data:
                        matched_lead_id = existing.data[0]["id"]
                        existing_ctx = existing.data[0].get("context_json") or {}
                    else:
                        # Check by matching phone (last 10 digits) and appointment time within 15 minutes
                        c_p10 = clean_p[-10:] if len(clean_p) >= 10 else clean_p
                        if c_p10 and start_iso:
                            try:
                                a_dt = dt.datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
                                win_start = (a_dt - dt.timedelta(minutes=15)).isoformat()
                                win_end = (a_dt + dt.timedelta(minutes=15)).isoformat()
                                cand_res = sb.table("follow_up_leads").select("id,source,source_uid,phone,patient_name,context_json")\
                                    .eq("user_id", str(user_id))\
                                    .gte("appointment_at", win_start)\
                                    .lte("appointment_at", win_end)\
                                    .execute()
                                for cand in (cand_res.data or []):
                                    cand_p = re.sub(r'\D', '', str(cand.get("phone") or ""))[-10:]
                                    if cand_p == c_p10:
                                        matched_lead_id = cand["id"]
                                        existing_ctx = cand.get("context_json") or {}
                                        break
                            except Exception:
                                pass

                    merged_ctx = dict(existing_ctx) if isinstance(existing_ctx, dict) else {}
                    merged_ctx.update({
                        "doctor_name": doc_name,
                        "token": appt.get("token") or merged_ctx.get("token"),
                        "uhid": uhid or merged_ctx.get("uhid"),
                        "booking_id": b_id,
                        "service": appt.get("service", "ENT Consultation"),
                        "is_concierge": False
                    })

                    if matched_lead_id:
                        # Update existing appointment lead with Bahmni clinical details and ensure scheduled status
                        upd_data = {
                            "source_uid": b_id,
                            "source": "bahmni_ehr",
                            "status": "scheduled",
                            "reason": appt.get("reason") or "OPD Consultation",
                            "context_json": merged_ctx
                        }
                        if p_name and p_name != "Patient":
                            upd_data["patient_name"] = p_name
                        sb.table("follow_up_leads").update(upd_data).eq("id", matched_lead_id).execute()
                    else:
                        sb.table("follow_up_leads").insert({
                            "user_id": str(user_id),
                            "agent_id": str(user_agent_id),
                            "source": "bahmni_ehr",
                            "reason": appt.get("reason") or "OPD Consultation",
                            "source_uid": b_id,
                            "patient_name": p_name,
                            "phone": p_phone,
                            "appointment_at": start_iso,
                            "status": "scheduled",
                            "context_json": merged_ctx
                        }).execute()
                except Exception as _ins_e:
                    pass

            # 2. Sync patients with ready lab reports
            ehr_patients = bahmni_client.list_patients()
            for p in (ehr_patients or []):
                reports = p.get("lab_reports") or []
                if reports:
                    lab_uid = f"LAB-{p.get('identifier', 'P')}"
                    p_phone = p.get("phone") or "+919876543210"
                    clean_p = re.sub(r'\D', '', str(p_phone))
                    if len(clean_p) == 10:
                        p_phone = f"+91{clean_p}"
                    elif len(clean_p) > 10 and not str(p_phone).startswith("+"):
                        p_phone = f"+{clean_p}"

                    try:
                        existing_lab = sb.table("follow_up_leads").select("id").eq("source_uid", lab_uid).limit(1).execute()
                        if not existing_lab.data:
                            rep_names = ", ".join(r.get("test_name", "Test") for r in reports)
                            sb.table("follow_up_leads").insert({
                                "user_id": str(user_id),
                                "agent_id": str(user_agent_id),
                                "source": "bahmni_ehr",
                                "reason": "lab_results",
                                "source_uid": lab_uid,
                                "patient_name": p.get("name", "Patient"),
                                "phone": p_phone,
                                "appointment_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                                "status": "pending",
                                "context_json": {
                                    "doctor_name": "Dr. Srinivas Kishore",
                                    "uhid": p.get("identifier"),
                                    "lab_tests": rep_names,
                                    "reports": reports,
                                    "notes": f"Diagnostic reports ready: {rep_names}"
                                }
                            }).execute()
                    except Exception as _ins_l:
                        pass
        except Exception as _ehr_err:
            print(f"[FOLLOW-UPS] Bahmni sync error: {_ehr_err}")

    if date_str:
        try:
            d = dt.date.fromisoformat(date_str)
        except Exception as e:
            print(f"[FOLLOW-UPS GET] Invalid date format: {date_str!r}")
            raise HTTPException(400, "date must be YYYY-MM-DD")
            
        # --- AUTO-SYNC GOOGLE CALENDAR EVENTS (Only for appointments view, never for walk-ins) ---
        if not walkins_only:
            try:
                print(f"[AUTO-SYNC] Starting sync for date {date_str}")
                user_agent_id = agent_id_str
                if not user_agent_id:
                    agent_res = sb.table("agents").select("id").eq("user_id", str(user_id)).limit(1).execute()
                    if agent_res.data:
                        user_agent_id = agent_res.data[0]["id"]
                
                if user_agent_id:
                    user_token = supabase_adapter.get_google_tokens(str(user_id))
                    if user_token and user_token.get("refresh_token"):
                        creds = Credentials(
                            token=None,
                            refresh_token=user_token["refresh_token"],
                            token_uri=TOKEN_URI,
                            client_id=CLIENT_ID,
                            client_secret=CLIENT_SECRET,
                        )
                        creds.refresh(Request())
                        access_token = creds.token
                        
                        cal_ids = set(["primary"])
                        agent_rec = sb.table("agents").select("metadata").eq("id", user_agent_id).single().execute()
                        if agent_rec.data:
                            meta_json = agent_rec.data.get("metadata") or {}
                            docs = meta_json.get("google_sheets_config", {}).get("doctors", [])
                            for doc in docs:
                                cid = doc.get("calendar_id")
                                if cid:
                                    cal_ids.add(cid)
                        try:
                            settings_full = supabase_adapter.get_app_options(user.id) or {}
                            docs = settings_full.get("doctors", [])
                            for doc in docs:
                                cid = doc.get("calendar_id")
                                if cid:
                                    cal_ids.add(cid)
                        except Exception as _se:
                            print(f"[AUTO-SYNC] Error reading app options: {_se}")
                            
                        day_start = f"{date}T00:00:00+05:30"
                        day_end = f"{date}T23:59:59+05:30"
                        all_events = []
                        seen_ids = set()
                        for cal_id in cal_ids:
                            try:
                                events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
                                for ev in events:
                                    ev_id = ev.get("id")
                                    if ev_id and ev_id not in seen_ids and ev.get("status") != "cancelled":
                                        seen_ids.add(ev_id)
                                        ev["_source_calendar_id"] = cal_id
                                        all_events.append(ev)
                            except Exception as _fe:
                                print(f"[AUTO-SYNC] Error listing calendar {cal_id}: {_fe}")
                                
                        bookings = []
                        for ev in all_events:
                            summary = ev.get("summary") or ""
                            desc = ev.get("description") or ""
                            patient_name = "Patient"
                            patient_phone = None
                            doctor_name = _doctor_from_desc(summary, desc)

                            m_patient = re.search(r'(?i)(?:Patient|Name):\s*(.*)', desc)
                            if m_patient:
                                patient_name = m_patient.group(1).split('\n')[0].strip()
                            else:
                                if " - " in summary:
                                    parts = summary.split(" - ", 1)
                                    tail = parts[1]
                                    if " (" in tail:
                                        patient_name = tail.split(" (", 1)[0].strip()
                                    else:
                                        patient_name = tail.strip()
                                else:
                                    patient_name = summary.strip()
                                    
                            m_phone = re.search(r'(?i)(?:Number|Phone):\s*([+\d\s-]+)', desc)
                            if m_phone:
                                patient_phone = re.sub(r'[^\d+]', '', m_phone.group(1).strip())
                            else:
                                m_phone_loose = re.search(r'\b(\d{10})\b', desc)
                                if m_phone_loose:
                                    patient_phone = m_phone_loose.group(1)
                                else:
                                    m_phone_loose2 = re.search(r'(\+91\d{10})', desc)
                                    if m_phone_loose2:
                                        patient_phone = m_phone_loose2.group(1)
                                        
                            if not patient_phone:
                                attendees = ev.get("attendees", [])
                                for att in attendees:
                                    ph = att.get("phoneNumber")
                                    if ph:
                                        patient_phone = ph
                                        break
                                        
                            if not patient_phone and ev.get("location"):
                                m_loc = re.search(r'\b(\d{10})\b', ev.get("location", ""))
                                if m_loc:
                                    patient_phone = m_loc.group(1)
                                    
                            if not patient_phone:
                                continue
                                
                            start_time = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
                            if not start_time:
                                continue
                                
                            patient_phone = re.sub(r'\D', '', patient_phone)
                            if len(patient_phone) == 10:
                                patient_phone = f"+91{patient_phone}"
                            elif len(patient_phone) > 10 and not patient_phone.startswith("+"):
                                patient_phone = f"+{patient_phone}"
                                
                            bookings.append({
                                "uid": ev.get("id"),
                                "calendar_id": ev.get("_source_calendar_id") or "primary",
                                "start_time": start_time,
                                "patient_name": patient_name,
                                "patient_phone": patient_phone,
                                "doctor_name": doctor_name,
                            })

                        print(f"[AUTO-SYNC] Fetched {len(bookings)} bookings from Google Calendar")
                        if bookings:
                            existing = sb.table("follow_up_leads").select("id,source,source_uid,phone,appointment_at,context_json").eq("user_id", str(user.id)).execute()
                            existing_rows = existing.data or []
                            existing_uids = set()
                            for row in existing_rows:
                                if row.get("source_uid"):
                                    existing_uids.add(str(row["source_uid"]))
                                ctx = row.get("context_json")
                                if isinstance(ctx, dict):
                                    for k in ("_gcal_event_id", "gcal_event_id", "_calcom_uid", "calcom_uid"):
                                        val = ctx.get(k)
                                        if val:
                                            existing_uids.add(str(val))
                                            
                            inserts = []
                            for b in bookings:
                                uid = str(b["uid"])
                                if uid in existing_uids:
                                    continue
                                
                                # Check if lead already exists for same patient phone and time (+/- 15 mins)
                                b_phone_10 = re.sub(r'\D', '', str(b.get("patient_phone") or ""))[-10:]
                                b_time_str = b.get("start_time")
                                b_dt = None
                                if b_time_str:
                                    try:
                                        b_dt = dt.datetime.fromisoformat(b_time_str.replace("Z", "+00:00"))
                                    except Exception:
                                        b_dt = None

                                matched_lead = None
                                if b_phone_10 and b_dt:
                                    for row in existing_rows:
                                        r_phone_10 = re.sub(r'\D', '', str(row.get("phone") or ""))[-10:]
                                        if r_phone_10 == b_phone_10 and row.get("appointment_at"):
                                            try:
                                                r_dt = dt.datetime.fromisoformat(row["appointment_at"].replace("Z", "+00:00"))
                                                if abs((r_dt - b_dt).total_seconds()) <= 900:  # 15 minutes window
                                                    matched_lead = row
                                                    break
                                            except Exception:
                                                pass

                                if matched_lead:
                                    # Lead already exists (e.g. from Bahmni EHR or prior booking)
                                    # Merge GCal event ID and calendar ID into context_json without duplicating row
                                    ctx = matched_lead.get("context_json") or {}
                                    if not isinstance(ctx, dict):
                                        ctx = {}
                                    ctx["_gcal_event_id"] = uid
                                    ctx["_gcal_calendar_id"] = b.get("calendar_id") or "primary"
                                    if b.get("doctor_name") and not ctx.get("doctor_name"):
                                        ctx["doctor_name"] = b["doctor_name"]
                                    try:
                                        sb.table("follow_up_leads").update({"context_json": ctx}).eq("id", matched_lead["id"]).execute()
                                    except Exception as _upd_e:
                                        pass
                                    existing_uids.add(uid)
                                    continue
                                    
                                inserts.append({
                                    "user_id": user.id,
                                    "agent_id": agent_id or user_agent_id,
                                    "source": "calendar",
                                    "source_uid": uid,
                                    "patient_name": b["patient_name"],
                                    "phone": b["patient_phone"],
                                    "reason": "Appointment",
                                    "appointment_at": b["start_time"],
                                    "context_json": {"_gcal_event_id": uid, "_calcom_uid": uid,
                                                     "_gcal_calendar_id": b.get("calendar_id") or "primary",
                                                     "doctor_name": b.get("doctor_name") or ""},
                                    "status": "pending"
                                })
                            if inserts:
                                print(f"[AUTO-SYNC] Inserting {len(inserts)} new leads to DB")
                                sb.table("follow_up_leads").insert(inserts).execute()
            except Exception as e:
                print(f"[AUTO-SYNC] Google Calendar sync failed: {e}")
        # ----------------------------------
        
        # Use IST (Asia/Kolkata, UTC+5:30) day boundaries — appointments are IST-local
        ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
        start = dt.datetime.combine(d, dt.time(0, 0), tzinfo=ist).astimezone(dt.timezone.utc).isoformat()
        end   = dt.datetime.combine(d + dt.timedelta(days=1), dt.time(0, 0), tzinfo=ist).astimezone(dt.timezone.utc).isoformat()
        q = q.gte("appointment_at", start).lt("appointment_at", end)

    # Order and execute query
    q = q.order("appointment_at", desc=False).limit(limit)
    r = q.execute()
    leads = _dedupe_lead_list(r.data or [])

    # Calculate live counts across the full user leads pool for filter chips
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    now_ist = dt.datetime.now(ist)
    today_start_ist = dt.datetime.combine(now_ist.date(), dt.time(0, 0), tzinfo=ist)
    today_end_ist = dt.datetime.combine(now_ist.date() + dt.timedelta(days=1), dt.time(0, 0), tzinfo=ist)
    w_start_ist = dt.datetime.combine(now_ist.date() - dt.timedelta(days=now_ist.weekday()), dt.time(0, 0), tzinfo=ist)
    w_end_ist = dt.datetime.combine(now_ist.date() + dt.timedelta(days=7 - now_ist.weekday()), dt.time(0, 0), tzinfo=ist)

    # Fetch pool for accurate counts
    all_q = sb.table("follow_up_leads").select("id,phone,appointment_at,status,source,reason,context_json").eq("user_id", str(user_id)).limit(1000).execute()
    all_rows = _dedupe_lead_list(all_q.data or [])

    def _is_walkin_lead(l: dict) -> bool:
        if not isinstance(l, dict):
            return False
        source = (l.get("source") or "").lower()
        if source == "walk_in":
            return True
        ctx = l.get("context_json") or {}
        if isinstance(ctx, dict) and ctx.get("is_walkin") is True:
            return True
        reason = (l.get("reason") or "").lower()
        if "walk-in" in reason or "walkin" in reason:
            return True
        return False

    if walkins_only:
        all_rows = [row for row in all_rows if _is_walkin_lead(row)]
        leads = [row for row in leads if _is_walkin_lead(row)]

    due_today_cnt = 0
    due_week_cnt = 0
    scheduled_cnt = 0
    completed_cnt = 0
    today_booked_cnt = 0
    selected_day_booked_cnt = 0

    for row in all_rows:
        st = (row.get("status") or "").lower()
        appt_str = row.get("appointment_at")
        appt_dt = None
        if appt_str:
            try:
                appt_dt = dt.datetime.fromisoformat(appt_str.replace("Z", "+00:00"))
                if appt_dt.tzinfo is None:
                    appt_dt = appt_dt.replace(tzinfo=dt.timezone.utc)
                appt_dt = appt_dt.astimezone(ist)
            except Exception:
                appt_dt = None

        if st == "scheduled":
            scheduled_cnt += 1
        elif st in ("completed", "dialed"):
            completed_cnt += 1
        
        # Pending / active due checks
        if st in ("pending", "scheduled"):
            if appt_dt:
                if appt_dt < today_end_ist or appt_dt.date() == now_ist.date():
                    due_today_cnt += 1
                if appt_dt < w_end_ist:
                    due_week_cnt += 1
            else:
                due_today_cnt += 1
                due_week_cnt += 1

        # Count appointments booked for today and for selected day (excluding cancelled/dismissed)
        if st not in ("cancelled", "dismissed"):
            if appt_dt:
                if appt_dt.date() == now_ist.date():
                    today_booked_cnt += 1
                if d and appt_dt.date() == d:
                    selected_day_booked_cnt += 1
            elif appt_str:
                if str(appt_str).startswith(now_ist.strftime("%Y-%m-%d")):
                    today_booked_cnt += 1
                if d and str(appt_str).startswith(d.strftime("%Y-%m-%d")):
                    selected_day_booked_cnt += 1

    counts = {
        "due_today": due_today_cnt,
        "due_this_week": due_week_cnt,
        "scheduled": scheduled_cnt,
        "completed": completed_cnt,
        "all": len(all_rows),
        "today_booked": today_booked_cnt,
        "day_booked": selected_day_booked_cnt if d else today_booked_cnt,
    }

    # Filter by filter_type if provided
    if filter_type_str:
        filtered = []
        for l in leads:
            st = (l.get("status") or "").lower()
            appt_str = l.get("appointment_at")
            appt_dt = None
            if appt_str:
                try:
                    appt_dt = dt.datetime.fromisoformat(appt_str.replace("Z", "+00:00"))
                    if appt_dt.tzinfo is None:
                        appt_dt = appt_dt.replace(tzinfo=dt.timezone.utc)
                    appt_dt = appt_dt.astimezone(ist)
                except Exception:
                    pass

            if filter_type_str == "due_today":
                if st in ("pending", "scheduled") and (not appt_dt or appt_dt < today_end_ist or appt_dt.date() == now_ist.date()):
                    filtered.append(l)
            elif filter_type_str == "due_this_week":
                if st in ("pending", "scheduled") and (not appt_dt or appt_dt < w_end_ist):
                    filtered.append(l)
            elif filter_type_str == "scheduled":
                if st == "scheduled":
                    filtered.append(l)
            elif filter_type_str == "completed":
                if st in ("completed", "dialed"):
                    filtered.append(l)
            elif filter_type_str == "all":
                filtered.append(l)
        leads = filtered

    print(f"[FOLLOW-UPS GET] Returning {len(leads)} leads with counts: {counts}")
    return {"leads": leads, "counts": counts}


@router.get("/appointments/stats")
async def get_appointments_stats(
    date: Optional[str] = Query(None, description="YYYY-MM-DD; defaults to current date in IST"),
    user = Depends(get_current_user),
):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    now_ist = dt.datetime.now(ist)
    target_date_str = date.strip() if date else now_ist.strftime("%Y-%m-%d")

    # 1. Total Calls Received (Inbound)
    total_calls_received = 0
    today_calls_received = 0
    try:
        calls_res = sb.table("calls").select("id,created_at,direction").eq("user_id", str(user_id)).execute()
        all_calls = calls_res.data or []
        inbound_calls = [c for c in all_calls if (c.get("direction") or "").lower() in ("inbound", "incoming")]
        total_calls_received = len(inbound_calls)
        for c in inbound_calls:
            c_at = c.get("created_at") or ""
            if not c_at:
                continue
            try:
                c_dt = dt.datetime.fromisoformat(c_at.replace("Z", "+00:00")).astimezone(ist)
                if c_dt.strftime("%Y-%m-%d") == target_date_str:
                    today_calls_received += 1
            except Exception:
                if c_at.startswith(target_date_str):
                    today_calls_received += 1
    except Exception as e:
        print(f"[Appointments Stats] Calls error: {e}")

    # 2. Total Appointments Booked (Follow-up Leads not cancelled or dismissed)
    total_appointments_booked = 0
    today_appointments_booked = 0
    try:
        leads_res = sb.table("follow_up_leads").select("id,phone,appointment_at,status,source,context_json").eq("user_id", str(user_id)).execute()
        all_leads = _dedupe_lead_list(leads_res.data or [])
        valid_leads = [l for l in all_leads if (l.get("status") or "").lower() not in ("cancelled", "dismissed")]
        total_appointments_booked = len(valid_leads)
        for l in valid_leads:
            l_at = l.get("appointment_at") or ""
            if not l_at:
                continue
            try:
                l_dt = dt.datetime.fromisoformat(l_at.replace("Z", "+00:00"))
                if l_dt.tzinfo is None:
                    l_dt = l_dt.replace(tzinfo=dt.timezone.utc)
                l_dt = l_dt.astimezone(ist)
                if l_dt.strftime("%Y-%m-%d") == target_date_str:
                    today_appointments_booked += 1
            except Exception:
                if l_at.startswith(target_date_str):
                    today_appointments_booked += 1
    except Exception as e:
        print(f"[Appointments Stats] Leads error: {e}")

    return {
        "date": target_date_str,
        "total_calls_received": total_calls_received,
        "today_calls_received": today_calls_received,
        "total_appointments_booked": total_appointments_booked,
        "today_appointments_booked": today_appointments_booked,
    }


@router.get("/follow_ups/monthly_stats")
async def get_monthly_follow_up_stats(
    month: Optional[str] = Query(None, description="YYYY-MM; defaults to current month"),
    user = Depends(get_current_user),
):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    now_ist = dt.datetime.now(ist)

    target_month = month.strip() if month else now_ist.strftime("%Y-%m")
    try:
        y, m = map(int, target_month.split("-"))
        m_start = dt.datetime(y, m, 1, 0, 0, 0, tzinfo=ist)
        m_end = dt.datetime(y + 1, 1, 1, 0, 0, 0, tzinfo=ist) if m == 12 else dt.datetime(y, m + 1, 1, 0, 0, 0, tzinfo=ist)
    except Exception:
        y, m = now_ist.year, now_ist.month
        target_month = f"{y:04d}-{m:02d}"
        m_start = dt.datetime(y, m, 1, 0, 0, 0, tzinfo=ist)
        m_end = dt.datetime(y + 1, 1, 1, 0, 0, 0, tzinfo=ist) if m == 12 else dt.datetime(y, m + 1, 1, 0, 0, 0, tzinfo=ist)

    month_label = m_start.strftime("%B %Y")

    # Fetch leads
    r = sb.table("follow_up_leads").select("*").eq("user_id", str(user_id)).execute()
    leads = r.data or []

    month_leads = []
    for l in leads:
        d_str = l.get("appointment_at") or l.get("created_at")
        if not d_str:
            continue
        try:
            d_dt = dt.datetime.fromisoformat(d_str.replace("Z", "+00:00"))
            if d_dt.tzinfo is None:
                d_dt = d_dt.replace(tzinfo=dt.timezone.utc)
            d_ist = d_dt.astimezone(ist)
            if m_start <= d_ist < m_end:
                month_leads.append(l)
        except Exception:
            continue

    total_follow_ups = len(month_leads)
    executed_count = 0
    not_executed_leads = []
    status_counts = {"pending": 0, "snoozed": 0, "dismissed": 0, "failed": 0, "scheduled": 0}

    for l in month_leads:
        st = (l.get("status") or "pending").lower()
        ctx = l.get("context_json") or {}
        doc_name = ctx.get("doctor_name") or "Dr. Srinivas Kishore"
        is_snoozed = bool(ctx.get("snoozed_at") or ctx.get("snooze_count"))

        if st in ("dialed", "completed"):
            executed_count += 1
        else:
            if is_snoozed:
                status_counts["snoozed"] += 1
                unexecuted_reason = f"Postponed — remind tomorrow ({ctx.get('snooze_count', 1)}x)"
            elif st == "dismissed":
                status_counts["dismissed"] += 1
                unexecuted_reason = ctx.get("dismissed_reason") or "Marked: No follow-up needed"
            elif st == "failed":
                status_counts["failed"] += 1
                unexecuted_reason = "Outbound call failed / patient unreachable"
            elif st == "scheduled":
                status_counts["scheduled"] += 1
                unexecuted_reason = "Scheduled in campaign queue"
            else:
                status_counts["pending"] += 1
                unexecuted_reason = "Pending staff check-in decision"

            not_executed_leads.append({
                "id": l.get("id"),
                "patient_name": l.get("patient_name") or "Patient",
                "phone": l.get("phone") or "—",
                "doctor_name": doc_name,
                "reason": l.get("reason") or "OPD Follow-up",
                "appointment_at": l.get("appointment_at"),
                "status": st,
                "is_snoozed": is_snoozed,
                "unexecuted_reason": unexecuted_reason,
                "context_json": ctx
            })

    not_executed_count = len(not_executed_leads)
    rate = round((executed_count / total_follow_ups * 100), 1) if total_follow_ups > 0 else 0.0

    return {
        "month": target_month,
        "month_label": month_label,
        "total_follow_ups": total_follow_ups,
        "calls_executed": executed_count,
        "executed_count": executed_count,
        "calls_not_executed": not_executed_count,
        "not_executed_count": not_executed_count,
        "execution_rate": rate,
        "status_breakdown": status_counts,
        "unexecuted_leads": not_executed_leads,
        "not_executed_leads": not_executed_leads
    }


@router.post("/follow_ups/{lead_id}/snooze")
async def snooze_lead(lead_id: str, days: int = 1, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    r = sb.table("follow_up_leads").select("*").eq("id", lead_id).single().execute()
    if not r.data or str(r.data["user_id"]) != str(user_id):
        raise HTTPException(404, "Not found")

    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    now_ist = dt.datetime.now(ist)
    tomorrow_ist = dt.datetime.combine(now_ist.date() + dt.timedelta(days=days), dt.time(10, 0), tzinfo=ist)

    ctx = dict(r.data.get("context_json") or {})
    ctx["snoozed_at"] = now_ist.isoformat()
    ctx["snooze_count"] = int(ctx.get("snooze_count") or 0) + 1

    sb.table("follow_up_leads").update({
        "appointment_at": tomorrow_ist.astimezone(dt.timezone.utc).isoformat(),
        "status": "pending",
        "context_json": ctx,
    }).eq("id", lead_id).execute()
    return {"ok": True, "appointment_at": tomorrow_ist.isoformat(), "snooze_count": ctx["snooze_count"]}


@router.post("/follow_ups/{lead_id}/dismiss")
async def dismiss_lead(lead_id: str, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    r = sb.table("follow_up_leads").select("user_id,status,context_json").eq("id", lead_id).single().execute()
    if not r.data or str(r.data["user_id"]) != str(user_id):
        raise HTTPException(404, "Not found")
    ctx = dict(r.data.get("context_json") or {})
    ctx["dismissed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    ctx["dismissed_reason"] = "No follow-up needed"
    sb.table("follow_up_leads").update({"status": "dismissed", "context_json": ctx}).eq("id", lead_id).execute()
    return {"ok": True}


@router.delete("/follow_ups/{lead_id}")
@router.post("/follow_ups/{lead_id}/delete")
async def delete_follow_up_lead(lead_id: str, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    r = sb.table("follow_up_leads").select("*").eq("id", lead_id).execute()
    if not r.data:
        raise HTTPException(404, "Appointment not found")
    lead = r.data[0]
    if str(lead.get("user_id")) != str(user_id):
        raise HTTPException(403, "Not authorized to delete this appointment")

    # If linked to Google Calendar, delete the event from Google Calendar so it does not auto-sync back
    ctx = lead.get("context_json") or {}
    gcal_id = ctx.get("_gcal_event_id") or lead.get("source_uid")
    cal_id = ctx.get("_gcal_calendar_id") or "primary"
    if gcal_id and not str(gcal_id).startswith("BAH-"):
        try:
            user_token = supabase_adapter.get_google_tokens(str(user_id))
            if user_token and user_token.get("refresh_token"):
                creds = Credentials(
                    token=None,
                    refresh_token=user_token["refresh_token"],
                    token_uri=TOKEN_URI,
                    client_id=CLIENT_ID,
                    client_secret=CLIENT_SECRET,
                )
                creds.refresh(Request())
                at = creds.token
                if at:
                    await gcal_client.delete_event(at, gcal_id, calendar_id=cal_id)
                    print(f"[DELETE APPOINTMENT] Deleted event {gcal_id} from Google Calendar {cal_id}")
        except Exception as _ge:
            print(f"[DELETE APPOINTMENT] Google Calendar deletion warning: {_ge}")

    # If linked to scheduled_calls, delete that row too
    sc_id = lead.get("scheduled_call_id")
    if sc_id:
        try:
            sb.table("scheduled_calls").delete().eq("id", sc_id).execute()
        except Exception:
            pass

    # Delete from follow_up_leads
    sb.table("follow_up_leads").delete().eq("id", lead_id).execute()
    return {"ok": True, "message": "Appointment deleted successfully"}


@router.post("/follow_ups/manual")
async def create_manual_lead(body: ManualLead, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    a = sb.table("agents").select("id,user_id,name").eq("id", body.agent_id).single().execute()
    if not a.data or str(a.data["user_id"]) != str(user_id):
        ag_r = sb.table("agents").select("id").eq("user_id", str(user_id)).limit(1).execute()
        if ag_r.data:
            body.agent_id = ag_r.data[0]["id"]
        else:
            raise HTTPException(404, "Agent not found")
    ctx = body.context or {}
    ctx.setdefault("patient_name", body.patient_name)
    ctx.setdefault("phone", body.phone)
    cat = body.category or "post_surgery"
    ctx["is_walkin"] = True
    ctx["category"] = cat
    ctx["campaign_type"] = cat
    if "consent_on_file" not in ctx:
        ctx["consent_on_file"] = True
    if "department" not in ctx:
        ctx["department"] = "ENT Dept."
    appt_at = body.appointment_at or dt.datetime.now(dt.timezone.utc).isoformat()
    lead_status = body.status or "scheduled"
    
    # Check if lead already exists for same user, phone, and appointment_at
    p_clean = re.sub(r'\D', '', str(body.phone or ''))
    p_last10 = p_clean[-10:] if len(p_clean) >= 10 else p_clean
    existing_id = None
    existing = sb.table("follow_up_leads").select("id,phone").eq("user_id", str(user_id)).eq("appointment_at", appt_at).execute()
    for row in (existing.data or []):
        r_clean = re.sub(r'\D', '', str(row.get("phone") or ""))
        r_last10 = r_clean[-10:] if len(r_clean) >= 10 else r_clean
        if r_last10 and r_last10 == p_last10:
            existing_id = row["id"]
            break

    if existing_id:
        sb.table("follow_up_leads").update({
            "patient_name": body.patient_name,
            "reason": body.reason or "Walk-in consultation",
            "context_json": ctx,
            "status": lead_status,
        }).eq("id", existing_id).execute()
        return {"ok": True, "id": existing_id, "updated": True}

    ins = sb.table("follow_up_leads").insert({
        "user_id": str(user_id),
        "agent_id": body.agent_id,
        "source": "walk_in",
        "reason": body.reason or "Walk-in consultation",
        "patient_name": body.patient_name,
        "phone": body.phone,
        "context_json": ctx,
        "appointment_at": appt_at,
        "status": lead_status,
    }).execute()
    return {"ok": True, "id": (ins.data or [{}])[0].get("id")}


class AddToWalkinsBody(BaseModel):
    lead_ids: List[str]
    category: Optional[str] = "post_surgery"
    greeting: Optional[str] = None
    instructions: Optional[str] = None


@router.post("/follow_ups/add_to_walkins")
async def add_to_walkins(body: AddToWalkinsBody, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    if not body.lead_ids:
        raise HTTPException(400, "lead_ids cannot be empty")
    
    r = sb.table("follow_up_leads").select("*").in_("id", body.lead_ids).eq("user_id", str(user_id)).execute()
    leads = r.data or []
    if not leads:
        raise HTTPException(400, "No matching leads found")
    
    now_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    updated = 0
    cat = body.category or "post_surgery"

    user_options = supabase_adapter.get_app_options(str(user_id)) or {}
    doc_label = user_options.get("opd_hours_label")
    if not doc_label:
        from_12h = _format_12h(user_options.get("doctor_available_from") or "10:00")
        to_12h = _format_12h(user_options.get("doctor_available_to") or "18:00")
        doc_label = f"{from_12h} - {to_12h}"

    for lead in leads:
        ctx = dict(lead.get("context_json") or {})
        ctx["is_walkin"] = True
        ctx["category"] = cat
        ctx["campaign_type"] = cat
        ctx["consent_on_file"] = True
        ctx["doctor_timings"] = doc_label
        ctx["available_timings"] = doc_label
        ctx["opd_hours"] = doc_label
        ctx["doctor_hours"] = doc_label
        if body.greeting:
            ctx["custom_greeting"] = body.greeting
        if body.instructions:
            ctx["custom_instructions"] = body.instructions
        if not ctx.get("department"):
            ctx["department"] = "ENT Dept."
        
        orig_reason = lead.get("reason") or "OPD Consultation"
        if "walk-in" not in orig_reason.lower():
            orig_reason = f"Walk-in · {orig_reason}"

        sb.table("follow_up_leads").update({
            "status": "pending",
            "source": "walk_in",
            "reason": orig_reason,
            "appointment_at": now_utc,
            "context_json": ctx,
        }).eq("id", lead["id"]).execute()
        updated += 1
        
    return {"ok": True, "count": updated}


class DirectCallBody(BaseModel):
    greeting: Optional[str] = None
    instructions: Optional[str] = None


@router.post("/follow_ups/{lead_id}/call_now")
async def call_lead_now(lead_id: str, body: Optional[DirectCallBody] = None, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    r = sb.table("follow_up_leads").select("*").eq("id", lead_id).eq("user_id", str(user_id)).single().execute()
    if not r.data:
        raise HTTPException(404, "Lead not found")
    lead = r.data
    
    # Resolve agent
    agent_id = lead.get("agent_id")
    if not agent_id:
        ag_r = sb.table("agents").select("id,name").eq("user_id", str(user_id)).execute()
        agents = ag_r.data or []
        lakshmi = next((a for a in agents if "lakshmi" in (a.get("name") or "").lower()), None)
        if lakshmi:
            agent_id = lakshmi["id"]
        elif agents:
            agent_id = agents[0]["id"]
        else:
            agent_id = "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"

    now_utc = dt.datetime.now(dt.timezone.utc)
    ctx = dict(lead.get("context_json") or {})
    p_name = lead.get("patient_name") or "Patient"
    ctx["patient_name"] = p_name
    ctx["phone"] = lead.get("phone") or ""
    ctx["reason"] = lead.get("reason") or "Follow-up check-in"
    if lead.get("appointment_at"):
        ctx["appointment_at"] = lead["appointment_at"]
        ctx["appointment_time"] = lead["appointment_at"]
    if not ctx.get("doctor_name"):
        ctx["doctor_name"] = "Dr. Srinivas Kishore"
        
    category = ctx.get("category") or ctx.get("campaign_type") or "post_surgery"
    
    # Load canonical category greeting & instructions
    try:
        from routes.scheduled_calls_worker import _canon_kind, _kind_greeting, _kind_prompt_block
        canon = _canon_kind(category)
        c_ctx = {
            "language": "en",
            "doctor_name": ctx.get("doctor_name") or "Dr. Srinivas Kishore",
            "doctor": ctx.get("doctor_name") or "Dr. Srinivas Kishore",
            "patient": p_name,
            "patient_name": p_name,
            "appointment_time": lead.get("appointment_at") or "recent visit",
            "clinic": "AIG Hospital ENT Dept."
        }
        auto_greeting = _kind_greeting(canon, c_ctx, "AIG Hospital ENT Dept.", keep_tokens=False)
        auto_instr = _kind_prompt_block(canon, c_ctx, "AIG Hospital ENT Dept.", keep_tokens=False)
    except Exception as e:
        auto_greeting = f"Hi {p_name}, this is Dr. Srinivas Kishore's clinic calling to check in on your recovery and health. How are you feeling today?"
        auto_instr = f"You are calling {p_name} on behalf of Dr. Srinivas Kishore from the clinic to check on their recovery. Speak warmly and empathetically in concise sentences."
        canon = "post_surgery"

    greeting = (body.greeting if body and body.greeting else None) or auto_greeting
    instructions = (body.instructions if body and body.instructions else None) or auto_instr
    
    ctx["_override_greeting"] = greeting
    ctx["_override_instructions"] = instructions
    ctx["_campaign_type"] = canon
    
    sc_ins = sb.table("scheduled_calls").insert({
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "phone": lead["phone"],
        "trigger_at": now_utc.isoformat(),
        "kind": "custom",
        "context_json": ctx,
        "status": "pending",
        "created_by": str(user_id),
    }).execute()
    sc_id = (sc_ins.data or [{}])[0].get("id")
    
    sb.table("follow_up_leads").update({
        "status": "scheduled",
        "scheduled_call_id": sc_id,
    }).eq("id", lead_id).execute()
    
    # Trigger worker immediately
    try:
        from routes.scheduled_calls_worker import trigger_worker_now
        trigger_worker_now()
    except Exception as e:
        print(f"[CALL NOW] trigger_worker_now error: {e}")
        
    return {"ok": True, "call_id": sc_id, "patient_name": p_name, "phone": ctx["phone"]}


def _doctor_from_desc(summary: str, desc: str) -> str:
    """Pull the doctor's name out of a calendar event, title-stripped.

    One implementation shared by the two sync loops and the pre-fix backfill below, so they
    cannot drift. Returns "" when the event doesn't name a doctor.
    """
    doc = ""
    m = re.search(r'(?im)^\s*(?:Doctor|Dr\.?|With)\s*:\s*(.+)$', desc or "")
    if m:
        doc = m.group(1).strip()
    elif (summary or "").rstrip().endswith(")") and "(" in (summary or ""):
        doc = summary.rstrip()[:-1].rsplit("(", 1)[1].strip()
    return re.sub(r'^(?:dr\.?|doctor)\s+', '', doc, flags=re.IGNORECASE).strip()


async def _doctor_from_event(user_id: str, event_id: str, preferred_cal: str = "") -> str:
    """Best-effort read of the doctor's name off a live calendar event. Never raises.

    Only used to backfill leads synced before the doctor capture shipped; a failure just
    means the greeting omits the doctor (which _strip_dr_gap keeps grammatical).
    """
    if not event_id:
        return ""
    try:
        from google_calendar_integration import gcal_client
        tok = supabase_adapter.get_google_tokens(user_id) or {}
        if not tok.get("refresh_token"):
            return ""
        creds = Credentials(token=None, refresh_token=tok["refresh_token"],
                            token_uri=TOKEN_URI, client_id=CLIENT_ID,
                            client_secret=CLIENT_SECRET)
        creds.refresh(Request())
        at = creds.token
        cands = [c for c in [preferred_cal, "primary"] if c]
        for cal in (await gcal_client.list_calendars(at)) or []:
            cid = str((cal or {}).get("id") or "").strip()
            if cid and cid not in cands:
                cands.append(cid)
        for cid in cands:
            ev = await gcal_client.get_event(at, event_id, calendar_id=cid)
            if ev:
                return _doctor_from_desc(ev.get("summary") or "", ev.get("description") or "")
    except Exception as e:
        print(f"[RUN] doctor backfill failed for {event_id}: {e}")
    return ""


@router.post("/follow_ups/run")
async def run_follow_ups(body: RunBody, user = Depends(get_current_user)):
    if not body.lead_ids:
        raise HTTPException(400, "lead_ids cannot be empty")
    if not body.greeting.strip():
        raise HTTPException(400, "greeting is required")

    a = sb.table("agents").select("id,user_id,name").eq("id", body.agent_id).single().execute()
    if not a.data or a.data["user_id"] != user.id:
        raise HTTPException(404, "Agent not found")

    # Fetch leads, validate ownership
    r = sb.table("follow_up_leads").select("*").in_("id", body.lead_ids) \
        .eq("user_id", user.id).execute()
    leads = r.data or []
    if not leads:
        raise HTTPException(400, "No matching leads found")

    # Determine start time
    if body.trigger_at:
        try:
            start_dt = dt.datetime.fromisoformat(body.trigger_at.replace("Z", "+00:00"))
        except Exception:
            raise HTTPException(400, "trigger_at must be ISO8601")
    else:
        start_dt = dt.datetime.now(dt.timezone.utc)

    if not body.campaign_name or not body.campaign_name.strip():
        raise HTTPException(400, "campaign_name is required")

    # Create campaign
    name = body.campaign_name.strip()
    camp_ins = sb.table("scheduled_call_campaigns").insert({
        "user_id": user.id,
        "agent_id": body.agent_id,
        "name": name,
        "mode": body.mode,
        "greeting": body.greeting,
        "instructions": body.instructions,
        "start_at": start_dt.isoformat(),
        "status": "pending",
        "total": len(leads),
        "created_by": user.id,
    }).execute()
    campaign_id = (camp_ins.data or [{}])[0].get("id")
    if not campaign_id:
        raise HTTPException(500, "Failed to create campaign")

    # Insert scheduled_calls rows + mark leads as scheduled
    inserted = 0
    user_options = supabase_adapter.get_app_options(user.id) or {}
    doc_label = user_options.get("opd_hours_label")
    if not doc_label:
        from_12h = _format_12h(user_options.get("doctor_available_from") or "10:00")
        to_12h = _format_12h(user_options.get("doctor_available_to") or "18:00")
        doc_label = f"{from_12h} - {to_12h}"

    for pos, lead in enumerate(leads, start=1):
        ctx = dict(lead.get("context_json") or {})
        ctx["doctor_timings"] = doc_label
        ctx["available_timings"] = doc_label
        ctx["opd_hours"] = doc_label
        ctx["doctor_hours"] = doc_label
        ctx["patient_name"] = lead.get("patient_name") or ""
        ctx["phone"] = lead.get("phone") or ""
        ctx["reason"] = lead.get("reason") or ""
        if lead.get("appointment_at"):
            ctx["appointment_at"] = lead["appointment_at"]
            ctx["appointment_time"] = lead["appointment_at"]
        # Leads synced BEFORE the doctor capture shipped have no doctor_name, and the
        # greeting would fall back to "Dr. the doctor". Read it off the live event instead
        # of leaving it blank — the same both-halves rule as _gcal_calendar_id: populate
        # new rows AND tolerate old ones.
        if not (ctx.get("doctor_name") or "").strip():
            _d = await _doctor_from_event(
                user.id,
                ctx.get("_gcal_event_id") or ctx.get("_calcom_uid") or "",
                ctx.get("_gcal_calendar_id") or "",
            )
            if _d:
                ctx["doctor_name"] = _d
        # Carry per-row override so worker renders the prompt with that lead's context
        ctx["_override_greeting"] = body.greeting
        ctx["_override_instructions"] = body.instructions
        # Category drives the worker's per-kind TOOL SCOPE + call-end calendar write-back
        # (the editable greeting/instructions above still supply the spoken prompt).
        if body.campaign_type:
            ctx["_campaign_type"] = body.campaign_type
        # In sequential mode every row has the same trigger_at; the worker enforces order
        try:
            sc_ins = sb.table("scheduled_calls").insert({
                "user_id": user.id,
                "agent_id": body.agent_id,
                "phone": lead["phone"],
                "trigger_at": start_dt.isoformat(),
                "kind": "custom",
                "context_json": ctx,
                "status": "pending",
                "campaign_id": campaign_id,
                "sequence_position": pos,
                "created_by": user.id,
            }).execute()
            sc_id = (sc_ins.data or [{}])[0].get("id")
            sb.table("follow_up_leads").update({
                "status": "scheduled",
                "scheduled_call_id": sc_id,
            }).eq("id", lead["id"]).execute()
            inserted += 1
        except Exception as e:
            print(f"[RUN] insert failed for lead {lead['id']}: {e}")

    if not body.trigger_at and inserted > 0:
        try:
            from routes.scheduled_calls_worker import trigger_worker_now
            trigger_worker_now()
        except Exception as _trig_err:
            print(f"[RUN] Failed to trigger worker immediately: {_trig_err}")

    return {"ok": True, "campaign_id": campaign_id, "scheduled": inserted}


# ─────────────────────────────────────────────────────────────────────
# Campaigns
# ─────────────────────────────────────────────────────────────────────
@router.get("/scheduled_call_campaigns")
async def list_campaigns(
    status: Optional[str] = Query(None),
    limit: int = Query(50, le=200),
    user = Depends(get_current_user),
):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    q = sb.table("scheduled_call_campaigns").select("*").eq("user_id", str(user_id)) \
        .order("start_at", desc=True).limit(limit)
    if status:
        q = q.eq("status", status)
    r = q.execute()
    return {"campaigns": r.data or []}


@router.get("/scheduled_call_campaigns/{camp_id}")
async def get_campaign(camp_id: str, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    c = sb.table("scheduled_call_campaigns").select("*").eq("id", camp_id).single().execute()
    if not c.data or str(c.data["user_id"]) != str(user_id):
        raise HTTPException(404, "Not found")
    calls = sb.table("scheduled_calls").select("*").eq("campaign_id", camp_id) \
        .order("sequence_position").execute()
    return {"campaign": c.data, "calls": calls.data or []}


@router.post("/scheduled_call_campaigns/{camp_id}/cancel")
async def cancel_campaign(camp_id: str, user = Depends(get_current_user)):
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    c = sb.table("scheduled_call_campaigns").select("user_id").eq("id", camp_id).single().execute()
    if not c.data or str(c.data["user_id"]) != str(user_id):
        raise HTTPException(404, "Not found")
    sb.table("scheduled_calls").update({"status": "cancelled"}) \
        .eq("campaign_id", camp_id).eq("status", "pending").execute()
    sb.table("scheduled_call_campaigns").update({"status": "cancelled"}).eq("id", camp_id).execute()
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────
# Human escalations — context captured BEFORE a call is transferred
# ─────────────────────────────────────────────────────────────────────
# The row is written by vobiz_sdk_routes._handle_ws when the agent fires the
# `call_transfer` tool, and it is written BEFORE the transfer number is dialed.
# So by the time a staff member's phone rings, GET below already returns the
# reason + summary + transcript for that call. See migrations/009_human_escalations.sql.

class EscalationResolve(BaseModel):
    notes: Optional[str] = None


@router.get("/human_escalations")
async def list_human_escalations(
    status: Optional[Literal["open", "resolved"]] = None,
    limit: int = Query(100, ge=1, le=500),
    user = Depends(get_current_user),
):
    """A tenant's escalations, newest first — the live one is always on top."""
    rows = supabase_adapter.get_human_escalations(user.id, status=status, limit=limit)
    open_count = sum(1 for r in rows if r.get("status") == "open")
    return {"escalations": rows, "open_count": open_count}


@router.get("/human_escalations/{esc_id}")
async def get_human_escalation_detail(esc_id: str, user = Depends(get_current_user)):
    row = supabase_adapter.get_human_escalation(esc_id)
    if not row or row.get("user_id") != user.id:
        raise HTTPException(404, "Not found")
    return {"escalation": row}


@router.post("/human_escalations/{esc_id}/resolve")
async def resolve_human_escalation(esc_id: str, body: EscalationResolve,
                                   user = Depends(get_current_user)):
    row = supabase_adapter.get_human_escalation(esc_id)
    if not row or row.get("user_id") != user.id:
        raise HTTPException(404, "Not found")
    fields = {"status": "resolved", "resolved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
              "resolved_by": user.id}
    if body.notes is not None:
        fields["notes"] = body.notes
    if not supabase_adapter.update_human_escalation(esc_id, fields):
        raise HTTPException(500, "Failed to resolve")
    return {"ok": True}


# ─────────────────────────────────────────────────────────────────────
# Doctor Timings API (Availability hours from / to)
# ─────────────────────────────────────────────────────────────────────
class DoctorTimingsBody(BaseModel):
    doctor_name: Optional[str] = "Dr. Lakshmi Konduru"
    from_time: str = Field(..., description="From time in HH:MM (24-hour) format, e.g. 10:00")
    to_time: str = Field(..., description="To time in HH:MM (24-hour) format, e.g. 18:00")


from backend.doctor_timings_store import (
    get_doctor_timings as _fetch_doctor_timings,
    save_doctor_timings as _store_doctor_timings,
)


@router.get("/doctor_timings")
async def get_doctor_timings(
    doctor_name: str = Query("Dr. Lakshmi Konduru"),
    user = Depends(get_current_user)
):
    timing = _fetch_doctor_timings(doctor_name)
    return {
        "ok": True,
        **timing
    }


@router.post("/doctor_timings")
async def update_doctor_timings(
    body: DoctorTimingsBody,
    user = Depends(get_current_user)
):
    user_id = str(getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else user))
    from_time = body.from_time.strip()
    to_time = body.to_time.strip()
    doc_name = (body.doctor_name or "Dr. Lakshmi Konduru").strip()

    try:
        timing = _store_doctor_timings(
            from_time=from_time,
            to_time=to_time,
            doctor_name=doc_name,
            user_id=user_id,
            sb_client=sb
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Error saving doctor timings: {e}")

    return {
        "ok": True,
        **timing
    }

