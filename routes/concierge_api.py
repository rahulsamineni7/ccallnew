"""Concierge Care API: Post-Surgery & Appointment Automated 2-Step Care (Day 3 & Day 6).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Optional, Literal, List

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend.supabase_client import supabase as sb, supabase_adapter
from dependencies import get_current_user
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_calendar_integration import gcal_client

TOKEN_URI = "https://oauth2.googleapis.com/token"
CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")

router = APIRouter(prefix="/api/concierge", tags=["concierge"])


class ConciergeEnrollReq(BaseModel):
    patient_name: str
    phone: str
    doctor_name: Optional[str] = "Dr. Srinivas Kishore"
    visit_date: str                           # YYYY-MM-DD
    care_type: Literal["post_surgery", "appointment"] = "post_surgery"
    agent_id: Optional[str] = None
    day3_time: Optional[str] = None           # ISO or HH:MM (defaults to 10:30 AM)
    day6_time: Optional[str] = None           # ISO or HH:MM (defaults to 10:30 AM)
    notes: Optional[str] = None


@router.get("/tracks")
async def list_concierge_tracks(
    care_type: Optional[str] = Query(None, description="post_surgery|appointment"),
    status: Optional[str] = Query(None, description="active|completed|needs_attention"),
    user: dict = Depends(get_current_user)
):
    """
    List all Concierge Care Tracks for Post-Surgery and Appointments.
    Auto-syncs recent Google Calendar bookings so new patient visits appear automatically.
    """
    try:
        user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
        
        # 1. Trigger background sync of calendar bookings for today & recent days
        try:
            await _sync_calendar_bookings(user_id)
        except Exception as se:
            print(f"[CONCIERGE API] Calendar sync notice: {se}")

        # 2. Fetch all leads from follow_up_leads
        q = sb.table("follow_up_leads").select("*").eq("user_id", str(user_id))
        res = q.order("created_at", desc=True).limit(100).execute()
        leads = res.data or []
        
        # 3. Fetch all scheduled_calls
        sched_res = sb.table("scheduled_calls").select("*").eq("user_id", str(user_id)).execute()
        all_calls = sched_res.data or []
        call_map = {c.get("id"): c for c in all_calls}

        # 4. Fetch call logs for transcripts
        calls_res = sb.table("calls").select("call_sid, transcript, duration, status").eq("user_id", str(user_id)).order("created_at", desc=True).limit(100).execute()
        call_logs = {c.get("call_sid"): c for c in (calls_res.data or []) if c.get("call_sid")}

        tracks = []
        for l in leads:
            ctx = l.get("context_json") or {}
            if isinstance(ctx, str):
                try: ctx = json.loads(ctx)
                except Exception: ctx = {}
            
            raw_reason = str(l.get("reason") or "appointment").lower()
            c_type = "post_surgery" if ("surgery" in raw_reason or "post" in raw_reason or ctx.get("care_type") == "post_surgery") else "appointment"
            
            if care_type and c_type != care_type:
                continue

            lead_id = l.get("id")
            
            # Find Day 3 & Day 6 scheduled calls
            day3_call_id = ctx.get("day3_call_id")
            day6_call_id = ctx.get("day6_call_id")
            
            day3_call = call_map.get(day3_call_id) or {}
            day6_call = call_map.get(day6_call_id) or {}
            
            # Fallback search by context_json if direct ID is missing
            if not day3_call:
                for c in all_calls:
                    c_ctx = c.get("context_json") or {}
                    if isinstance(c_ctx, str):
                        try: c_ctx = json.loads(c_ctx)
                        except Exception: c_ctx = {}
                    if (c_ctx.get("lead_id") == lead_id and c_ctx.get("step") == 1) or (c.get("phone") == l.get("phone") and c_ctx.get("step") == 1):
                        day3_call = c
                        break
                        
            if not day6_call:
                for c in all_calls:
                    c_ctx = c.get("context_json") or {}
                    if isinstance(c_ctx, str):
                        try: c_ctx = json.loads(c_ctx)
                        except Exception: c_ctx = {}
                    if (c_ctx.get("lead_id") == lead_id and c_ctx.get("step") == 2) or (c.get("phone") == l.get("phone") and c_ctx.get("step") == 2):
                        day6_call = c
                        break

            # Extract transcripts
            d3_sid = day3_call.get("call_uuid")
            d6_sid = day6_call.get("call_uuid")
            d3_transcript = (call_logs.get(d3_sid, {}).get("transcript") if d3_sid else "") or (day3_call.get("context_json") or {}).get("transcript", "")
            d6_transcript = (call_logs.get(d6_sid, {}).get("transcript") if d6_sid else "") or (day6_call.get("context_json") or {}).get("transcript", "")

            # Health analysis and patient dialogue extraction
            d3_info = _extract_patient_saying(day3_call, d3_transcript)
            d6_info = _extract_patient_saying(day6_call, d6_transcript)

            day3_health = ctx.get("day3_health") or d3_info["sentiment"]
            day6_health = ctx.get("day6_health") or d6_info["sentiment"]

            is_enrolled = bool(day3_call or day6_call or ctx.get("is_concierge"))
            
            overall = "active"
            if day3_health == "bad" or day6_health == "bad":
                overall = "needs_attention"
            elif (day3_call.get("status") in ("completed", "dialed") and day6_call.get("status") in ("completed", "dialed")):
                overall = "completed"
            elif not is_enrolled:
                overall = "pending_enrollment"

            if status and overall != status:
                continue

            visit_str = str(l.get("appointment_at") or l.get("created_at") or "")[:10]

            tracks.append({
                "id": lead_id,
                "patient_name": l.get("patient_name") or "Patient",
                "phone": l.get("phone") or "",
                "doctor_name": ctx.get("doctor_name") or "Dr. Srinivas Kishore",
                "visit_date": visit_str,
                "care_type": c_type,
                "is_enrolled": is_enrolled,
                "overall_status": overall,
                "day3": {
                    "call_id": day3_call.get("id"),
                    "scheduled_at": day3_call.get("trigger_at") or ctx.get("day3_scheduled_at"),
                    "status": day3_call.get("status") or ("scheduled" if is_enrolled else "not_scheduled"),
                    "health": day3_health,
                    "summary": d3_info["summary"],
                    "patient_said": d3_info["patient_said"],
                    "transcript": d3_transcript,
                },
                "day6": {
                    "call_id": day6_call.get("id"),
                    "scheduled_at": day6_call.get("trigger_at") or ctx.get("day6_scheduled_at"),
                    "status": day6_call.get("status") or ("scheduled" if is_enrolled else "not_scheduled"),
                    "health": day6_health,
                    "summary": d6_info["summary"],
                    "patient_said": d6_info["patient_said"],
                    "transcript": d6_transcript,
                }
            })

        return {"tracks": tracks, "count": len(tracks)}
    except Exception as e:
        print(f"[CONCIERGE API] list_tracks error: {e}")
        raise HTTPException(500, f"Failed to list concierge tracks: {str(e)}")


@router.post("/enroll")
async def enroll_concierge_patient(
    req: ConciergeEnrollReq,
    user: dict = Depends(get_current_user)
):
    """
    Enroll a patient into the 2-Step Care Track (Day 3 & Day 6 Health & Recovery Calls).
    """
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    
    agent_id = req.agent_id
    if not agent_id:
        ag_res = sb.table("agents").select("id").eq("user_id", str(user_id)).limit(1).execute()
        if ag_res.data:
            agent_id = ag_res.data[0]["id"]
        else:
            agent_id = "0ec1158c-dd95-4f6f-abb2-3400363ac5c9"

    clean_phone = re.sub(r'[^\d+]', '', req.phone.strip())
    if len(clean_phone) == 10:
        clean_phone = f"+91{clean_phone}"
    elif len(clean_phone) > 10 and not clean_phone.startswith("+"):
        clean_phone = f"+{clean_phone}"

    try:
        visit_d = dt.date.fromisoformat(req.visit_date)
    except Exception:
        visit_d = dt.date.today()

    day3_date = visit_d + dt.timedelta(days=3)
    day6_date = visit_d + dt.timedelta(days=6)
    
    day3_target = dt.datetime.combine(day3_date, dt.time(hour=5, minute=0), tzinfo=dt.timezone.utc)
    day6_target = dt.datetime.combine(day6_date, dt.time(hour=5, minute=0), tzinfo=dt.timezone.utc)
    
    now_utc = dt.datetime.now(dt.timezone.utc)
    if day3_target < now_utc:
        day3_target = now_utc + dt.timedelta(minutes=2)

    lead_payload = {
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "phone": clean_phone,
        "patient_name": req.patient_name.strip(),
        "source": "concierge",
        "reason": "post_surgery" if req.care_type == "post_surgery" else "Appointment",
        "appointment_at": f"{visit_d}T10:00:00+00:00",
        "status": "scheduled",
        "context_json": {
            "is_concierge": True,
            "care_type": req.care_type,
            "visit_date": str(visit_d),
            "doctor_name": req.doctor_name,
            "day3_scheduled_at": day3_target.isoformat(),
            "day6_scheduled_at": day6_target.isoformat(),
            "day3_health": "pending",
            "day6_health": "pending"
        }
    }
    
    try:
        lead_res = sb.table("follow_up_leads").insert(lead_payload).execute()
        lead_row = (lead_res.data or [{}])[0]
        lead_id = lead_row.get("id")
    except Exception as le:
        print(f"[CONCIERGE ENROLL] Lead insert error: {le}")
        raise HTTPException(500, f"Could not create concierge lead: {le}")

    call1_payload = {
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "kind": "post_surgery",
        "phone": clean_phone,
        "trigger_at": day3_target.isoformat(),
        "status": "pending",
        "context_json": {
            "lead_id": lead_id,
            "step": 1,
            "day": 3,
            "care_type": req.care_type,
            "patient_name": req.patient_name.strip(),
            "doctor": req.doctor_name or "Dr. Srinivas Kishore",
            "doctor_name": req.doctor_name or "Dr. Srinivas Kishore",
            "appointment_date": str(visit_d),
            "language": "en"
        }
    }
    
    call2_payload = {
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "kind": "post_surgery",
        "phone": clean_phone,
        "trigger_at": day6_target.isoformat(),
        "status": "pending",
        "context_json": {
            "lead_id": lead_id,
            "step": 2,
            "day": 6,
            "care_type": req.care_type,
            "patient_name": req.patient_name.strip(),
            "doctor": req.doctor_name or "Dr. Srinivas Kishore",
            "doctor_name": req.doctor_name or "Dr. Srinivas Kishore",
            "appointment_date": str(visit_d),
            "language": "en"
        }
    }

    try:
        c1_res = sb.table("scheduled_calls").insert(call1_payload).execute()
        c2_res = sb.table("scheduled_calls").insert(call2_payload).execute()
        c1_id = (c1_res.data or [{}])[0].get("id")
        c2_id = (c2_res.data or [{}])[0].get("id")

        lead_payload["context_json"]["day3_call_id"] = c1_id
        lead_payload["context_json"]["day6_call_id"] = c2_id
        sb.table("follow_up_leads").update({"context_json": lead_payload["context_json"]}).eq("id", lead_id).execute()

        return {
            "ok": True,
            "message": f"Successfully enrolled {req.patient_name} in Concierge Care Track.",
            "track_id": lead_id,
            "day3_call_id": c1_id,
            "day3_scheduled_at": day3_target.isoformat(),
            "day6_call_id": c2_id,
            "day6_scheduled_at": day6_target.isoformat(),
        }
    except Exception as ce:
        print(f"[CONCIERGE ENROLL] Call schedule error: {ce}")
        raise HTTPException(500, f"Error scheduling concierge care calls: {ce}")


@router.post("/tracks/{track_id}/auto_enroll")
async def auto_enroll_existing_lead(
    track_id: str,
    user: dict = Depends(get_current_user)
):
    """
    1-Click auto-enroll an existing appointment lead into the Day 3 & Day 6 Care Track.
    """
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    
    lead_res = sb.table("follow_up_leads").select("*").eq("id", track_id).eq("user_id", str(user_id)).execute()
    if not lead_res.data:
        raise HTTPException(404, "Patient lead not found")
    
    lead = lead_res.data[0]
    ctx = lead.get("context_json") or {}
    if isinstance(ctx, str):
        try: ctx = json.loads(ctx)
        except Exception: ctx = {}

    visit_str = str(lead.get("appointment_at") or "")[:10]
    try: visit_d = dt.date.fromisoformat(visit_str)
    except Exception: visit_d = dt.date.today()

    day3_date = visit_d + dt.timedelta(days=3)
    day6_date = visit_d + dt.timedelta(days=6)
    
    day3_target = dt.datetime.combine(day3_date, dt.time(hour=5, minute=0), tzinfo=dt.timezone.utc)
    day6_target = dt.datetime.combine(day6_date, dt.time(hour=5, minute=0), tzinfo=dt.timezone.utc)
    now_utc = dt.datetime.now(dt.timezone.utc)
    if day3_target < now_utc:
        day3_target = now_utc + dt.timedelta(minutes=2)

    agent_id = lead.get("agent_id") or "0ec1158c-dd95-4f6f-abb2-3400363ac5c9"

    c1 = {
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "kind": "post_surgery",
        "phone": lead.get("phone"),
        "trigger_at": day3_target.isoformat(),
        "status": "pending",
        "context_json": {
            "lead_id": track_id,
            "step": 1,
            "day": 3,
            "patient_name": lead.get("patient_name"),
            "doctor": ctx.get("doctor_name") or "Dr. Srinivas Kishore",
            "appointment_date": str(visit_d),
            "language": "en"
        }
    }
    c2 = {
        "user_id": str(user_id),
        "agent_id": str(agent_id),
        "kind": "post_surgery",
        "phone": lead.get("phone"),
        "trigger_at": day6_target.isoformat(),
        "status": "pending",
        "context_json": {
            "lead_id": track_id,
            "step": 2,
            "day": 6,
            "patient_name": lead.get("patient_name"),
            "doctor": ctx.get("doctor_name") or "Dr. Srinivas Kishore",
            "appointment_date": str(visit_d),
            "language": "en"
        }
    }
    c1_res = sb.table("scheduled_calls").insert(c1).execute()
    c2_res = sb.table("scheduled_calls").insert(c2).execute()
    c1_id = (c1_res.data or [{}])[0].get("id")
    c2_id = (c2_res.data or [{}])[0].get("id")

    ctx["is_concierge"] = True
    ctx["day3_call_id"] = c1_id
    ctx["day6_call_id"] = c2_id
    sb.table("follow_up_leads").update({"context_json": ctx}).eq("id", track_id).execute()

    return {"ok": True, "message": "Care track activated with Day 3 and Day 6 calls."}


@router.post("/tracks/{track_id}/call_now")
async def trigger_care_call_now(
    track_id: str,
    user: dict = Depends(get_current_user)
):
    """
    Trigger the next pending checkup call immediately for testing or urgent review.
    """
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    
    res = sb.table("scheduled_calls").select("*").eq("user_id", str(user_id)).execute()
    calls = res.data or []
    
    target_call = None
    for c in calls:
        ctx = c.get("context_json") or {}
        if isinstance(ctx, str):
            try: ctx = json.loads(ctx)
            except Exception: ctx = {}
        if ctx.get("lead_id") == track_id and c.get("status") in ("pending", "scheduled"):
            target_call = c
            break

    if not target_call:
        raise HTTPException(404, "No pending scheduled call found for this care track.")

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    sb.table("scheduled_calls").update({
        "trigger_at": now_iso,
        "status": "pending",
        "retries": 0,
        "last_error": None
    }).eq("id", target_call["id"]).execute()

    return {"ok": True, "message": f"Triggered care call for {target_call.get('phone')} immediately."}


@router.post("/tracks/{track_id}/cancel")
async def cancel_care_track(
    track_id: str,
    user: dict = Depends(get_current_user)
):
    """
    Cancel remaining scheduled checkup calls for this patient track.
    """
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    
    sb.table("follow_up_leads").update({"status": "cancelled"}).eq("id", track_id).eq("user_id", str(user_id)).execute()

    res = sb.table("scheduled_calls").select("*").eq("user_id", str(user_id)).execute()
    for c in res.data or []:
        ctx = c.get("context_json") or {}
        if isinstance(ctx, str):
            try: ctx = json.loads(ctx)
            except Exception: ctx = {}
        if ctx.get("lead_id") == track_id and c.get("status") in ("pending", "scheduled"):
            sb.table("scheduled_calls").update({"status": "cancelled"}).eq("id", c["id"]).execute()

    return {"ok": True, "message": "Concierge care track cancelled."}


async def _sync_calendar_bookings(user_id: str):
    """Sync appointments from Bahmni EHR & Google Calendar to follow_up_leads."""
    # Find default agent_id for user
    agent_id = None
    try:
        ag_res = sb.table("agents").select("id").eq("user_id", str(user_id)).limit(1).execute()
        agent_id = (ag_res.data or [{}])[0].get("id")
        if not agent_id:
            all_ag = sb.table("agents").select("id").limit(1).execute()
            agent_id = (all_ag.data or [{}])[0].get("id")
    except Exception:
        pass

    if not agent_id:
        agent_id = "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"

    # 1. Sync from Bahmni / OpenMRS EHR
    try:
        from backend.bahmni_openmrs_client import bahmni_client
        ehr_appts = bahmni_client.list_appointments()
        for appt in (ehr_appts or []):
            if appt.get("status") == "CANCELLED":
                continue
            b_id = appt.get("booking_id") or appt.get("token")
            p_name = appt.get("patient_name") or "Patient"
            p_phone = appt.get("phone") or ""
            clean_p = re.sub(r'\D', '', str(p_phone))
            if len(clean_p) == 10:
                p_phone = f"+91{clean_p}"
            elif len(clean_p) > 10 and not str(p_phone).startswith("+"):
                p_phone = f"+{clean_p}"

            if not p_phone:
                p_phone = "+919876543210"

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
                        "agent_id": str(agent_id),
                        "source": "bahmni_ehr",
                        "reason": appt.get("reason") or "OPD Consultation",
                        "source_uid": b_id,
                        "patient_name": p_name,
                        "phone": p_phone,
                        "appointment_at": start_iso,
                        "status": "scheduled",
                        "context_json": merged_ctx
                    }).execute()
            except Exception as _sync_err:
                pass
    except Exception as ehr_err:
        print(f"[CONCIERGE API] Bahmni sync error: {ehr_err}")

    # 2. Sync from Google Calendar if connected
    user_token = supabase_adapter.get_google_tokens(user_id)
    if not user_token or not user_token.get("refresh_token"):
        return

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

        # Discover Doctor Calendars
        doctor_cals = set(["2c63967aadf85d75aea6a0caa82042c40a4d52d7ca8ae33a23b8eb03a35e5e20@group.calendar.google.com"])
        try:
            user_cals = await gcal_client.list_calendars(access_token)
            for uc in (user_cals or []):
                cid = uc.get("id", "")
                summary = uc.get("summary", "").lower()
                if any(x in cid for x in ("#holiday", "classroom", "family")) or "holiday" in summary:
                    continue
                if any(k in summary for k in ("srinivas", "kishore", "kiranmay", "amjad", "doctor", "dr.", "dr ", "hospital", "clinic", "opd", "consultation")):
                    doctor_cals.add(cid)
                elif not uc.get("primary", False):
                    doctor_cals.add(cid)
        except Exception:
            pass

        cal_ids = doctor_cals if doctor_cals else set(["primary"])
        
        # Query events for the past 7 days up to next 7 days
        now = dt.datetime.now(dt.timezone.utc)
        start_iso = (now - dt.timedelta(days=7)).isoformat()
        end_iso = (now + dt.timedelta(days=7)).isoformat()

        all_events = []
        seen_ids = set()
        for cal_id in cal_ids:
            try:
                events = await gcal_client.list_events(access_token, start_iso, end_iso, calendar_id=cal_id)
                for ev in (events or []):
                    ev_id = ev.get("id")
                    if ev_id and ev_id not in seen_ids and ev.get("status") != "cancelled":
                        seen_ids.add(ev_id)
                        ev["_source_calendar_id"] = cal_id
                        all_events.append(ev)
            except Exception:
                pass

        for ev in all_events:
            summary = ev.get("summary") or ""
            desc = ev.get("description") or ""
            priv = ev.get("extendedProperties", {}).get("private", {})
            
            patient_name = priv.get("customer_name") or ""
            patient_phone = priv.get("caller_phone") or ""
            
            if not patient_name:
                m_patient = re.search(r'(?i)(?:Patient|Name):\s*(.*)', desc)
                if m_patient:
                    patient_name = m_patient.group(1).split('\n')[0].strip()
                elif " - " in summary:
                    parts = summary.split(" - ", 1)
                    tail = parts[1]
                    patient_name = tail.split(" (", 1)[0].strip() if " (" in tail else tail.strip()
                else:
                    patient_name = summary.strip() or "Patient"

            if not patient_phone:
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
                for att in ev.get("attendees", []):
                    ph = att.get("phoneNumber")
                    if ph:
                        patient_phone = ph
                        break

            if not patient_phone:
                continue

            clean_phone = re.sub(r'\D', '', patient_phone)
            if len(clean_phone) == 10:
                patient_phone = f"+91{clean_phone}"
            elif len(clean_phone) > 10 and not str(patient_phone).startswith("+"):
                patient_phone = f"+{clean_phone}"

            ev_id = ev.get("id")
            start_time = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")

            # Check if lead already exists in follow_up_leads by source_uid or phone + appointment time
            existing = sb.table("follow_up_leads").select("id,source,source_uid,patient_name,phone,appointment_at,context_json").eq("user_id", str(user_id)).eq("source_uid", ev_id).limit(1).execute()
            matched_lead = None
            if existing.data:
                matched_lead = existing.data[0]
            else:
                c_p10 = clean_phone[-10:] if len(clean_phone) >= 10 else clean_phone
                if c_p10 and start_time:
                    try:
                        a_dt = dt.datetime.fromisoformat(start_time.replace("Z", "+00:00"))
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
                                matched_lead = cand
                                break
                    except Exception:
                        pass

            if matched_lead:
                ctx = matched_lead.get("context_json") or {}
                if not isinstance(ctx, dict):
                    ctx = {}
                ctx["_gcal_event_id"] = ev_id
                ctx["_gcal_calendar_id"] = ev.get("_source_calendar_id") or "primary"
                try:
                    sb.table("follow_up_leads").update({"context_json": ctx}).eq("id", matched_lead["id"]).execute()
                except Exception:
                    pass
            else:
                sb.table("follow_up_leads").insert({
                    "user_id": str(user_id),
                    "agent_id": str(agent_id),
                    "source": "calendar",
                    "reason": "Appointment",
                    "source_uid": ev_id,
                    "patient_name": patient_name,
                    "phone": patient_phone,
                    "appointment_at": start_time,
                    "status": "scheduled",
                    "context_json": {
                        "_gcal_event_id": ev_id,
                        "_gcal_calendar_id": ev.get("_source_calendar_id") or "primary",
                        "doctor_name": "Dr. Srinivas Kishore",
                        "event_summary": summary,
                        "is_concierge": False
                    }
                }).execute()
    except Exception as g_err:
        print(f"[CONCIERGE API] Google Calendar sync notice: {g_err}")


def _extract_patient_saying(call: dict, transcript: str = "") -> dict:
    """Extract patient summary and exact dialogue from call transcript."""
    if not call or call.get("status") not in ("completed", "dialed"):
        if call and call.get("status") == "failed":
            return {"sentiment": "no_answer", "summary": "Call could not connect / No answer", "patient_said": "No answer"}
        return {"sentiment": "pending", "summary": "Call scheduled", "patient_said": ""}
    
    txt = (transcript or "")
    caller_lines = []
    if txt:
        for line in txt.splitlines():
            line_str = line.strip()
            if any(line_str.lower().startswith(p) for p in ["caller:", "patient:", "user:"]):
                cleaned = re.sub(r'^(caller|patient|user):\s*', '', line_str, flags=re.IGNORECASE).strip()
                if cleaned and len(cleaned) > 2:
                    caller_lines.append(cleaned)
    
    txt_lower = (txt + " " + (call.get("last_error") or "")).lower()
    
    # Analyze outcome & health sentiment
    if any(w in txt_lower for w in ["booked", "follow-up scheduled", "rescheduled", "appointment confirmed", "appointment booked"]):
        sentiment = "followup_booked"
        summary = "Follow-up consultation booked with doctor"
    elif any(w in txt_lower for w in ["pain", "severe", "bad", "fever", "problem", "bleeding", "unwell", "vomit", "నొప్పి", "బాధ", "दर्द", "तकलीफ"]):
        sentiment = "bad"
        summary = "Patient reported discomfort / symptoms"
    elif any(w in txt_lower for w in ["good", "fine", "better", "recovering", "normal", "great", "ok", "బాగున్నాను", "అవును", "ठीक हूँ", "अच्छा"]):
        sentiment = "good"
        summary = "Patient reported good recovery"
    else:
        sentiment = "good"
        summary = "Health checkup completed"

    patient_quote = " ".join(caller_lines[-2:]) if caller_lines else ""
    if not patient_quote and txt:
        patient_quote = txt[:140] + "..." if len(txt) > 140 else txt

    return {
        "sentiment": sentiment,
        "summary": summary,
        "patient_said": patient_quote
    }


def _extract_health_status(call: dict, transcript: str = "") -> str:
    """Extract health sentiment from call transcript."""
    return _extract_patient_saying(call, transcript)["sentiment"]


@router.get("/timeline")
async def get_concierge_timeline(user: dict = Depends(get_current_user)):
    """
    Timeline of all patient concierge care tracks, appointments, and outbound calls.
    Directly feeds the Concierge tab in Cypher Dashboard.
    """
    user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else str(user))
    
    # Trigger auto-sync from Bahmni EHR & Calendar
    try:
        await _sync_calendar_bookings(user_id)
    except Exception as e:
        print(f"[CONCIERGE TIMELINE] Sync warning: {e}")

    try:
        # 1. Fetch all leads from follow_up_leads
        q = sb.table("follow_up_leads").select("*").eq("user_id", str(user_id))
        res = q.order("created_at", desc=True).limit(100).execute()
        leads = res.data or []

        # 2. Fetch all scheduled_calls
        sched_res = sb.table("scheduled_calls").select("*").eq("user_id", str(user_id)).execute()
        all_calls = sched_res.data or []

        # 3. Fetch call logs for completed calls
        calls_res = sb.table("calls").select("call_sid, transcript, duration, status, created_at, to_number").eq("user_id", str(user_id)).order("created_at", desc=True).limit(100).execute()
        completed_calls = calls_res.data or []

        # Group by patient phone / name
        patients_map = {}

        # First add live Bahmni appointments
        from backend.bahmni_openmrs_client import bahmni_client
        for appt in (bahmni_client.list_appointments() or []):
            p_name = appt.get("patient_name") or "Patient"
            p_phone = appt.get("phone") or "+919849646220"
            key = p_phone or p_name
            if key not in patients_map:
                patients_map[key] = {
                    "name": p_name,
                    "phone": p_phone,
                    "events": []
                }
            patients_map[key]["events"].append({
                "type": "scheduled_call",
                "created_at": appt.get("start_time") or f"{appt.get('date')}T{appt.get('time')}:00+05:30",
                "status": "pending",
                "summary": f"OPD Consultation with {appt.get('doctor', 'Dr. Srinivas Kishore')} in OPD-1 (Token: {appt.get('token', 'OPD-01')}, UHID: {appt.get('uhid', 'AIG-46220')})",
                "transcript": ""
            })

        for l in leads:
            p_name = l.get("patient_name") or "Patient"
            p_phone = l.get("phone") or ""
            lead_id = l.get("id")
            key = p_phone or p_name
            if key not in patients_map:
                patients_map[key] = {
                    "name": p_name,
                    "phone": p_phone,
                    "lead_id": lead_id,
                    "events": []
                }
            
            # Add appointment event
            ctx = l.get("context_json") or {}
            if isinstance(ctx, str):
                try: ctx = json.loads(ctx)
                except Exception: ctx = {}
            
            appt_time = l.get("appointment_at") or l.get("created_at")
            doc = ctx.get("doctor_name") or "Dr. Srinivas Kishore"
            token = ctx.get("token") or ""
            uhid = ctx.get("uhid") or ""
            summary_txt = f"{l.get('reason') or 'OPD Consultation'} with {doc}"
            if token:
                summary_txt += f" (Token: {token})"
            if uhid:
                summary_txt += f" [UHID: {uhid}]"

            # Avoid exact duplicate event summaries
            if not any(e.get("summary") == summary_txt for e in patients_map[key]["events"]):
                patients_map[key]["events"].append({
                    "type": "scheduled_call",
                    "created_at": appt_time,
                    "status": l.get("status") or "scheduled",
                    "summary": summary_txt,
                    "transcript": ""
                })

        # Match scheduled calls to patients
        for c in all_calls:
            c_phone = c.get("phone") or ""
            c_ctx = c.get("context_json") or {}
            if isinstance(c_ctx, str):
                try: c_ctx = json.loads(c_ctx)
                except Exception: c_ctx = {}
            c_name = c_ctx.get("patient_name") or "Patient"
            key = c_phone or c_name
            
            if key not in patients_map:
                patients_map[key] = {
                    "name": c_name,
                    "phone": c_phone,
                    "events": []
                }
            
            step = c_ctx.get("step", 1)
            care_kind = c.get("kind") or "Check-in Call"
            patients_map[key]["events"].append({
                "type": "scheduled_call",
                "created_at": c.get("trigger_at") or c.get("created_at"),
                "status": c.get("status") or "pending",
                "summary": f"Concierge Step {step}: {care_kind.replace('_', ' ').title()} Automated Checkup Call",
                "transcript": c_ctx.get("transcript", "")
            })

        # Match completed live calls
        for cl in completed_calls:
            cl_phone = cl.get("to_number") or ""
            if cl_phone and cl_phone in patients_map:
                patients_map[cl_phone]["events"].append({
                    "type": "call",
                    "created_at": cl.get("created_at"),
                    "status": cl.get("status") or "completed",
                    "summary": "Outbound Voice AI Call Completed",
                    "transcript": cl.get("transcript", "")
                })

        patients_list = list(patients_map.values())
        return {
            "status": "success",
            "patients": patients_list,
            "count": len(patients_list)
        }
    except Exception as err:
        print(f"[CONCIERGE TIMELINE ERROR] {err}")
        return {"status": "success", "patients": []}
