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
    greeting: Optional[str] = None          # if provided, overrides template greeting
    instructions: Optional[str] = None      # appended to system prompt for this call


class FetchCalcomBookings(BaseModel):
    agent_id: str
    date: str                               # YYYY-MM-DD
    offset_minutes: Optional[int] = 60      # minutes before appointment to call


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
            "reason": "Appointment Reminder",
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
    context: Optional[dict] = None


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
    ctx = {"language": lang}
    greeting = _kind_greeting(canon, ctx, clinic or "the clinic")
    instructions = _kind_prompt_block(canon, ctx, clinic or "the clinic")
    return {
        "kind": canon,
        "known": canon in _KIND_PROMPTS,
        "greeting": greeting or "",
        "instructions": instructions or "",
        "categories": sorted(_KIND_PROMPTS.keys()),
    }


@router.get("/follow_ups")
async def list_follow_ups(
    date: Optional[str] = Query(None, description="YYYY-MM-DD; filter leads whose appointment_at falls on this date"),
    status: Optional[str] = Query(None, description="Filter by lead status; omit or 'all' to return every lead regardless of status"),
    reason: Optional[str] = Query(None),
    agent_id: Optional[str] = Query(None),
    limit: int = Query(200, le=1000),
    user = Depends(get_current_user),
):
    print(f"[FOLLOW-UPS GET] date={date!r}, status={status!r}")
    q = sb.table("follow_up_leads").select("*").eq("user_id", user.id)
    # Only narrow by status when a specific one is requested. Omitting status (or "all")
    # returns leads of EVERY status so dialed/scheduled/completed appointments stay visible
    # instead of silently disappearing from the inbox after a call is placed.
    if status and status.lower() != "all":
        q = q.eq("status", status)
    if reason:
        q = q.eq("reason", reason)
    if agent_id:
        q = q.eq("agent_id", agent_id)
    if date:
        try:
            d = dt.date.fromisoformat(date)
        except Exception as e:
            print(f"[FOLLOW-UPS GET] Invalid date format: {date!r}")
            raise HTTPException(400, "date must be YYYY-MM-DD")
            
        # --- AUTO-SYNC GOOGLE CALENDAR EVENTS ---
        try:
            print(f"[AUTO-SYNC] Starting sync for date {date}")
            user_agent_id = agent_id
            if not user_agent_id:
                agent_res = sb.table("agents").select("id").eq("user_id", user.id).limit(1).execute()
                if agent_res.data:
                    user_agent_id = agent_res.data[0]["id"]
            
            if user_agent_id:
                user_token = supabase_adapter.get_google_tokens(user.id)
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
                                    # Keep the source calendar — an event id is not addressable
                                    # without it (see the same note in the recall sync above).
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
                        })

                    print(f"[AUTO-SYNC] Fetched {len(bookings)} bookings from Google Calendar")
                    if bookings:
                        existing = sb.table("follow_up_leads").select("source_uid,context_json").eq("user_id", user.id).execute()
                        existing_uids = set()
                        for row in (existing.data or []):
                            if row.get("source_uid"):
                                existing_uids.add(row["source_uid"])
                            elif row.get("context_json") and isinstance(row["context_json"], dict):
                                uid = row["context_json"].get("_calcom_uid") or row["context_json"].get("_gcal_event_id")
                                if uid:
                                    existing_uids.add(uid)
                                    
                        inserts = []
                        for b in bookings:
                            uid = b["uid"]
                            if uid in existing_uids:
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
                                # _gcal_calendar_id: the calendar the event lives on. Needed to
                                # read/patch it after the call — an id alone 404s on "primary".
                                "context_json": {"_gcal_event_id": uid, "_calcom_uid": uid,
                                                 "_gcal_calendar_id": b.get("calendar_id") or "primary"},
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
    q = q.order("appointment_at").limit(limit)
    r = q.execute()
    print(f"[FOLLOW-UPS GET] Returning {len(r.data or [])} leads")
    return {"leads": r.data or []}


@router.post("/follow_ups/{lead_id}/dismiss")
async def dismiss_lead(lead_id: str, user = Depends(get_current_user)):
    r = sb.table("follow_up_leads").select("user_id,status").eq("id", lead_id).single().execute()
    if not r.data or r.data["user_id"] != user.id:
        raise HTTPException(404, "Not found")
    sb.table("follow_up_leads").update({"status": "dismissed"}).eq("id", lead_id).execute()
    return {"ok": True}


@router.post("/follow_ups/manual")
async def create_manual_lead(body: ManualLead, user = Depends(get_current_user)):
    a = sb.table("agents").select("id,user_id,name").eq("id", body.agent_id).single().execute()
    if not a.data or a.data["user_id"] != user.id:
        raise HTTPException(404, "Agent not found")
    ctx = body.context or {}
    ctx.setdefault("patient_name", body.patient_name)
    ins = sb.table("follow_up_leads").insert({
        "user_id": user.id,
        "agent_id": body.agent_id,
        "source": "manual",
        "reason": body.reason or "manual",
        "patient_name": body.patient_name,
        "phone": body.phone,
        "context_json": ctx,
        "appointment_at": body.appointment_at,
        "status": "pending",
    }).execute()
    return {"ok": True, "id": (ins.data or [{}])[0].get("id")}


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
    for pos, lead in enumerate(leads, start=1):
        ctx = dict(lead.get("context_json") or {})
        ctx["patient_name"] = lead.get("patient_name") or ""
        ctx["phone"] = lead.get("phone") or ""
        ctx["reason"] = lead.get("reason") or ""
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
            # Continue on per-row errors; record them on the campaign later
            print(f"[RUN] insert failed for lead {lead['id']}: {e}")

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
    q = sb.table("scheduled_call_campaigns").select("*").eq("user_id", user.id) \
        .order("start_at", desc=True).limit(limit)
    if status:
        q = q.eq("status", status)
    r = q.execute()
    return {"campaigns": r.data or []}


@router.get("/scheduled_call_campaigns/{camp_id}")
async def get_campaign(camp_id: str, user = Depends(get_current_user)):
    c = sb.table("scheduled_call_campaigns").select("*").eq("id", camp_id).single().execute()
    if not c.data or c.data["user_id"] != user.id:
        raise HTTPException(404, "Not found")
    calls = sb.table("scheduled_calls").select("*").eq("campaign_id", camp_id) \
        .order("sequence_position").execute()
    return {"campaign": c.data, "calls": calls.data or []}


@router.post("/scheduled_call_campaigns/{camp_id}/cancel")
async def cancel_campaign(camp_id: str, user = Depends(get_current_user)):
    c = sb.table("scheduled_call_campaigns").select("user_id").eq("id", camp_id).single().execute()
    if not c.data or c.data["user_id"] != user.id:
        raise HTTPException(404, "Not found")
    sb.table("scheduled_calls").update({"status": "cancelled"}) \
        .eq("campaign_id", camp_id).eq("status", "pending").execute()
    sb.table("scheduled_call_campaigns").update({"status": "cancelled"}).eq("id", camp_id).execute()
    return {"ok": True}
