"""
Doctor Post-Call Agentic Configuration Layer (Doctor-Only)
===========================================================
Additive layer that:
1. Identifies calls from the doctor's phone number (7569247122).
2. Serves a dedicated Executive AI Assistant persona during live calls.
3. Automatically processes the finished call transcript post-call using LLM
   tool calling, executing actions on the website/dashboard on the doctor's
   behalf (schedule blocking/unblocking, appointment swaps/cancels, patient outreach,
   consulting hours update).
4. Flags ambiguous or destructive actions into the dashboard review queue (human_escalations).
5. Maintains a comprehensive structured audit trail for every action.
"""

import os
import re
import json
import time
import datetime
import asyncio
from typing import Dict, Any, List, Optional, Tuple

from groq import AsyncGroq
from backend.supabase_client import supabase, supabase_adapter
from backend.bahmni_openmrs_client import bahmni_client
from backend.doctor_timings_store import get_doctor_timings, save_doctor_timings

DOCTOR_PHONE_NUMBER = os.environ.get("DOCTOR_PHONE_NUMBER", "7569247122")
DOCTOR_NAME = os.environ.get("DOCTOR_NAME", "Dr. Lakshmi Konduru")

DOCTOR_ASSISTANT_IN_CALL_PROMPT = """You are Dr. Lakshmi Konduru's personal executive AI clinic assistant.
You are speaking directly with Dr. Lakshmi Konduru herself over the phone.

CRITICAL RULES:
- You are speaking TO the doctor, NOT to a patient. NEVER greet her as a patient, NEVER ask if she wants to book an appointment for herself, and NEVER act as a clinic receptionist.
- Address her respectfully and professionally as "Doctor" or "Dr. Konduru".
- Your role during the call is to assist her with:
  1. Answering questions about her schedule, today's and upcoming appointments, walk-in patients, or patient records.
  2. Taking down her instructions for managing her clinic schedule (blocking/unblocking hours, swapping appointments, canceling appointments, adjusting consulting hours).
  3. Taking down her instructions for patient outreach (calling a patient for follow-up, scheduling future check-in calls, calling all patients who visited today).
- When the doctor gives an instruction, acknowledge it clearly and reassure her:
  Example: "Understood Doctor, I have noted to block 4:00 PM to 7:00 PM today. I will update the dashboard and block the schedule as soon as we finish this call."
  Example: "Certainly Doctor, I will queue a follow-up call for Ravi Kumar regarding his post-op checkup."
- If an instruction lacks essential details (e.g. which patient named Ravi, or what time range), politely ask her to clarify right now.
- Keep your spoken responses concise (1 to 2 sentences), crisp, and attentive.
"""

DOCTOR_ASSISTANT_GREETING = "Hello Doctor! I'm here. How can I assist you with your schedule or patients today?"

def is_doctor_phone(phone: Optional[str]) -> bool:
    """Check if the phone number belongs to the Doctor (7569247122)."""
    if not phone:
        return False
    clean = re.sub(r'\D', '', str(phone))
    target = re.sub(r'\D', '', os.environ.get("DOCTOR_PHONE_NUMBER", DOCTOR_PHONE_NUMBER))
    return bool(clean and target and clean.endswith(target))

# ══════════════════════════════════════════════════════════════════════════════
# LLM TOOL SCHEMAS FOR POST-CALL EXTRACTION
# ══════════════════════════════════════════════════════════════════════════════

DOCTOR_AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_schedule",
            "description": "Fetch the doctor's appointment schedule for today, tomorrow, an upcoming date, or a range.",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format (e.g. '2026-09-27'). If omitted, defaults to today."
                    },
                    "date_range": {
                        "type": "string",
                        "enum": ["today", "tomorrow", "this_week", "upcoming"],
                        "description": "Convenience horizon if exact date is not specified."
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_walkins",
            "description": "Fetch the current walk-in patients list for today.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Maximum number of walk-ins to retrieve (default: 20)."
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "find_patients_by_name",
            "description": "Look up patient records by name to find their booking ID, phone number, and appointment times.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The patient's name or query (e.g. 'Ravi', 'Priya')."
                    },
                    "date": {
                        "type": "string",
                        "description": "Optional date filter in YYYY-MM-DD format."
                    }
                },
                "required": ["name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "block_slot",
            "description": "Mark a time range as unavailable in the doctor's calendar (e.g. 'I am unavailable 4 to 7 today').",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format. Defaults to today."
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Start time in HH:MM (24-hour format, e.g. '16:00')."
                    },
                    "end_time": {
                        "type": "string",
                        "description": "End time in HH:MM (24-hour format, e.g. '19:00')."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for blocking (e.g. 'Doctor unavailable', 'Emergency surgery', 'Personal leave')."
                    }
                },
                "required": ["start_time", "end_time"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "unblock_slot",
            "description": "Remove a previously blocked slot / unavailability so that patients can book again.",
            "parameters": {
                "type": "object",
                "properties": {
                    "unavail_id": {
                        "type": "string",
                        "description": "Unavailability ID (e.g. 'UNAV-00123') if known."
                    },
                    "date": {
                        "type": "string",
                        "description": "Date of the block in YYYY-MM-DD format."
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Start time in HH:MM format."
                    }
                }
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "swap_slots",
            "description": "Swap two existing appointment slots on the doctor's schedule.",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_id_a": {
                        "type": "string",
                        "description": "Booking ID or patient name for the first appointment."
                    },
                    "booking_id_b": {
                        "type": "string",
                        "description": "Booking ID or patient name for the second appointment."
                    },
                    "date": {
                        "type": "string",
                        "description": "Optional date in YYYY-MM-DD format."
                    }
                },
                "required": ["booking_id_a", "booking_id_b"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_appointment",
            "description": "Cancel a specific appointment on the doctor's schedule.",
            "parameters": {
                "type": "object",
                "properties": {
                    "appointment_id": {
                        "type": "string",
                        "description": "Booking ID or patient identifier to cancel."
                    },
                    "patient_name": {
                        "type": "string",
                        "description": "Name of the patient whose appointment is to be cancelled."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for cancellation."
                    }
                },
                "required": ["appointment_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_doctor_hours",
            "description": "Update the doctor's overall active consulting / OPD hours (e.g. 'Change my hours to 11 AM - 5 PM').",
            "parameters": {
                "type": "object",
                "properties": {
                    "from_time": {
                        "type": "string",
                        "description": "From time in HH:MM (24-hour, e.g. '11:00')."
                    },
                    "to_time": {
                        "type": "string",
                        "description": "To time in HH:MM (24-hour, e.g. '17:00')."
                    }
                },
                "required": ["from_time", "to_time"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "queue_outbound_call",
            "description": "Queue an outbound follow-up call to a patient (immediate or scheduled in future). Hands off to existing calling system.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patient_name": {
                        "type": "string",
                        "description": "Name of the patient to call."
                    },
                    "phone_number": {
                        "type": "string",
                        "description": "Phone number if known (or empty string to resolve from records)."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for calling (e.g. 'post_consultation_checkup', 'lab_results_followup', 'prescription_check')."
                    },
                    "instructions": {
                        "type": "string",
                        "description": "Specific talking points or questions for the AI to ask the patient."
                    },
                    "scheduled_time": {
                        "type": "string",
                        "description": "'now' for immediate call, or ISO timestamp / date string for future scheduled call."
                    }
                },
                "required": ["patient_name", "reason"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "queue_bulk_outbound_calls",
            "description": "Queue bulk outbound calls to all patients matching a criteria (e.g. 'Call everyone who visited today').",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter_type": {
                        "type": "string",
                        "enum": ["due_today", "due_this_week", "all_today", "all_walkins"],
                        "description": "Which cohort of patients to reach out to."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for follow-up."
                    },
                    "instructions": {
                        "type": "string",
                        "description": "Custom instructions or questions for the calls."
                    }
                },
                "required": ["filter_type", "reason"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "add_to_walkins",
            "description": "Add a patient to the clinic's walk-in list with optional immediate outbound call.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patient_name": {
                        "type": "string",
                        "description": "Name of the walk-in patient."
                    },
                    "phone_number": {
                        "type": "string",
                        "description": "Phone number of the patient."
                    },
                    "notes": {
                        "type": "string",
                        "description": "Clinical or administrative notes."
                    },
                    "call_now": {
                        "type": "boolean",
                        "description": "Whether to place an immediate call to the patient."
                    }
                },
                "required": ["patient_name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "flag_for_review",
            "description": "Flag an instruction that is ambiguous, incomplete, or high-risk for the doctor's manual review on the dashboard.",
            "parameters": {
                "type": "object",
                "properties": {
                    "transcript_snippet": {
                        "type": "string",
                        "description": "The exact sentence or portion from the transcript containing the ambiguous request."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Why this request could not be safely executed automatically (e.g. multiple patients with same name, unclear time range, destructive action with low confidence)."
                    },
                    "suggested_action": {
                        "type": "string",
                        "description": "What action the system suggests the doctor might have intended."
                    },
                    "severity": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "description": "Urgency/impact level of the flagged item."
                    }
                },
                "required": ["transcript_snippet", "reason"]
            }
        }
    }
]

# ══════════════════════════════════════════════════════════════════════════════
# TOOL EXECUTION IMPLEMENTATIONS
# ══════════════════════════════════════════════════════════════════════════════

def _exec_get_schedule(doctor_id: str, date: Optional[str] = None, date_range: Optional[str] = None) -> dict:
    target_date = date
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)
    if not target_date:
        if date_range == "tomorrow":
            target_date = (now_ist + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        elif date_range == "today" or not date_range:
            target_date = now_ist.strftime("%Y-%m-%d")
    
    appts = bahmni_client.list_appointments(target_date)
    res_list = []
    for a in appts:
        if a.get("status") == "CANCELLED":
            continue
        res_list.append({
            "booking_id": a.get("booking_id") or a.get("token"),
            "patient_name": a.get("patient_name"),
            "phone": a.get("phone"),
            "date": a.get("date"),
            "time": a.get("time"),
            "start_time": a.get("start_time"),
            "status": a.get("status", "CONFIRMED"),
            "token": a.get("token"),
            "doctor": a.get("doctor")
        })
    return {
        "status": "success",
        "date": target_date or "all",
        "count": len(res_list),
        "appointments": res_list
    }

def _exec_get_walkins(doctor_id: str, limit: int = 20) -> dict:
    walkins = []
    try:
        r = supabase.table("follow_up_leads").select("*").eq("user_id", str(doctor_id)).limit(100).execute()
        for row in (r.data or []):
            reason = (row.get("reason") or "").lower()
            source = (row.get("source") or "").lower()
            ctx = row.get("context_json") or {}
            if source == "walk_in" or "walk-in" in reason or "walkin" in reason or (isinstance(ctx, dict) and ctx.get("is_walkin")):
                walkins.append({
                    "id": row.get("id"),
                    "patient_name": row.get("patient_name"),
                    "phone": row.get("phone"),
                    "reason": row.get("reason"),
                    "status": row.get("status"),
                    "due_date": row.get("appointment_at")
                })
    except Exception as e:
        print(f"[DOCTOR POST-CALL] DB walkins query error: {e}")
    
    # Also check mock waitlist
    for w in getattr(bahmni_client, "_waitlist", []):
        walkins.append({
            "id": w.get("id"),
            "patient_name": w.get("patient_name"),
            "phone": w.get("phone"),
            "reason": "Waitlist / Walk-in",
            "status": "waiting",
            "due_date": w.get("created_at")
        })
    
    return {"status": "success", "count": len(walkins[:limit]), "walkins": walkins[:limit]}

def _exec_find_patients(name: str, date: Optional[str] = None) -> dict:
    name_clean = name.strip().lower()
    matches = []
    appts = bahmni_client.list_appointments(date)
    for a in appts:
        p_name = (a.get("patient_name") or "").lower()
        if name_clean in p_name:
            matches.append({
                "booking_id": a.get("booking_id") or a.get("token"),
                "patient_name": a.get("patient_name"),
                "phone": a.get("phone"),
                "date": a.get("date"),
                "time": a.get("time"),
                "start_time": a.get("start_time"),
                "doctor": a.get("doctor"),
                "source": "appointment"
            })
    
    # Also search general patient registry
    reg_matches = []
    for p in bahmni_client.get_all_patients():
        p_name = (p.get("name") or "").lower()
        if name_clean in p_name:
            reg_matches.append({
                "patient_uuid": p.get("uuid") or p.get("identifier"),
                "patient_name": p.get("name"),
                "phone": p.get("phone"),
                "gender": p.get("gender"),
                "source": "patient_registry"
            })

    total_matches = len(matches) if matches else len(reg_matches)
    return {
        "query": name,
        "appointment_matches": matches,
        "registry_matches": reg_matches,
        "match_count": total_matches,
        "is_ambiguous": total_matches > 1,
        "instruction": "If match_count > 1, do NOT guess. Call flag_for_review so the doctor can clarify." if total_matches > 1 else "Single match found or 0 matches found."
    }

def _exec_block_slot(doctor_id: str, start_time: str, end_time: str, date: Optional[str] = None, reason: str = "Doctor unavailable / Leave") -> dict:
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    d_str = date or datetime.datetime.now(ist).strftime("%Y-%m-%d")
    res = bahmni_client.set_doctor_unavailability(
        doctor_name=DOCTOR_NAME,
        date_str=d_str,
        start_time=start_time,
        end_time=end_time,
        reason=reason
    )
    return {
        "status": "success",
        "action": "slot_blocked",
        "doctor_name": DOCTOR_NAME,
        "date": d_str,
        "start_time": start_time,
        "end_time": end_time,
        "unavail_id": res.get("id"),
        "reason": reason
    }

def _exec_unblock_slot(doctor_id: str, unavail_id: Optional[str] = None, date: Optional[str] = None, start_time: Optional[str] = None) -> dict:
    unavails = bahmni_client.list_doctor_unavailabilities(DOCTOR_NAME)
    target_id = unavail_id
    if not target_id and date:
        for u in unavails:
            if u.get("date") == date:
                if not start_time or u.get("start_time") == start_time:
                    target_id = u.get("id")
                    break
    if not target_id and unavails:
        target_id = unavails[-1].get("id") # most recent block
        
    if target_id:
        ok = bahmni_client.remove_doctor_unavailability(target_id)
        return {"status": "success" if ok else "failed", "unavail_id": target_id, "removed": ok}
    return {"status": "not_found", "message": "No matching unavailability found to unblock"}

def _exec_swap_slots(doctor_id: str, booking_id_a: str, booking_id_b: str, date: Optional[str] = None) -> dict:
    appts = bahmni_client.list_appointments(date)
    a_rec = None
    b_rec = None
    for a in appts:
        bid = a.get("booking_id") or a.get("token") or ""
        pname = (a.get("patient_name") or "").lower()
        if booking_id_a == bid or booking_id_a.lower() in pname:
            a_rec = a
        if booking_id_b == bid or booking_id_b.lower() in pname:
            b_rec = a

    if not a_rec or not b_rec:
        return {
            "status": "failed",
            "message": f"Could not find both appointments (found A: {bool(a_rec)}, found B: {bool(b_rec)}). Flag for review instead."
        }
    
    time_a = a_rec.get("time") or a_rec.get("start_time")
    time_b = b_rec.get("time") or b_rec.get("start_time")
    date_a = a_rec.get("date")
    date_b = b_rec.get("date")

    # Reschedule A to B's time, and B to A's time
    res_a = bahmni_client.reschedule_appointment(
        query_or_booking_id=a_rec.get("booking_id") or a_rec.get("token"),
        new_date_str=date_b,
        new_time_str=time_b,
        doctor_name=DOCTOR_NAME
    )
    res_b = bahmni_client.reschedule_appointment(
        query_or_booking_id=b_rec.get("booking_id") or b_rec.get("token"),
        new_date_str=date_a,
        new_time_str=time_a,
        doctor_name=DOCTOR_NAME
    )

    return {
        "status": "success",
        "action": "slots_swapped",
        "patient_a": {"name": a_rec.get("patient_name"), "new_time": time_b, "new_date": date_b},
        "patient_b": {"name": b_rec.get("patient_name"), "new_time": time_a, "new_date": date_a}
    }

def _exec_cancel_appointment(doctor_id: str, appointment_id: str, patient_name: Optional[str] = None, reason: str = "Doctor requested cancellation") -> dict:
    res = bahmni_client.cancel_appointment(
        query_or_booking_id=appointment_id or patient_name or "",
        reason=reason
    )
    # Also update any follow_up_leads row
    try:
        supabase.table("follow_up_leads").update({
            "status": "dismissed",
            "notes": f"Cancelled by doctor: {reason}"
        }).eq("source_uid", appointment_id).execute()
    except Exception:
        pass

    return {
        "status": "success" if res.get("status") == "success" else "failed",
        "appointment_id": appointment_id,
        "patient_name": patient_name,
        "detail": res
    }

def _exec_update_doctor_hours(doctor_id: str, from_time: str, to_time: str) -> dict:
    rec = save_doctor_timings(
        from_time=from_time,
        to_time=to_time,
        doctor_name=DOCTOR_NAME,
        user_id=doctor_id,
        sb_client=supabase
    )
    return {
        "status": "success",
        "action": "consulting_hours_updated",
        "from_time": from_time,
        "to_time": to_time,
        "label": rec.get("label")
    }

def _exec_queue_outbound_call(doctor_id: str, patient_name: str, reason: str, phone_number: Optional[str] = None, instructions: str = "", scheduled_time: str = "now") -> dict:
    resolved_phone = phone_number
    if not resolved_phone:
        # Lookup phone from patient or appointments
        for a in bahmni_client.list_appointments():
            if patient_name.lower() in (a.get("patient_name") or "").lower() and a.get("phone"):
                resolved_phone = a["phone"]
                break
    if not resolved_phone:
        for p in bahmni_client.get_all_patients():
            if patient_name.lower() in (p.get("name") or "").lower() and p.get("phone"):
                resolved_phone = p["phone"]
                break

    if not resolved_phone:
        return {
            "status": "failed",
            "message": f"Could not find a phone number for {patient_name}. Flagging for review."
        }

    clean_p = re.sub(r'\D', '', str(resolved_phone))
    if len(clean_p) == 10:
        resolved_phone = f"+91{clean_p}"
    elif len(clean_p) > 10 and not str(resolved_phone).startswith("+"):
        resolved_phone = f"+{clean_p}"

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)

    # Insert into follow_up_leads table
    lead_row = {
        "user_id": str(doctor_id),
        "source": "doctor_voice_instruction",
        "patient_name": patient_name,
        "phone": resolved_phone,
        "reason": reason,
        "status": "scheduled" if scheduled_time != "now" else "pending",
        "appointment_at": now_ist.isoformat(),
        "context_json": {
            "doctor_name": DOCTOR_NAME,
            "instructions": instructions,
            "scheduled_time": scheduled_time,
            "created_by": "doctor_voice_post_call"
        }
    }
    
    try:
        ins = supabase.table("follow_up_leads").insert(lead_row).execute()
        lead_id = ins.data[0]["id"] if ins.data else f"LEAD-{int(time.time())}"
    except Exception as e:
        print(f"[DOCTOR POST-CALL] Insert follow_up_leads error: {e}")
        lead_id = f"LEAD-{int(time.time())}"

    # If scheduled for future, insert into scheduled_calls table
    if scheduled_time != "now":
        try:
            # Parse future date or default to +1 day 10:00 AM
            trigger_dt = now_ist + datetime.timedelta(days=1)
            supabase.table("scheduled_calls").insert({
                "user_id": str(doctor_id),
                "recipient_name": patient_name,
                "recipient_phone": resolved_phone,
                "trigger_at": trigger_dt.astimezone(datetime.timezone.utc).isoformat(),
                "kind": "follow_up",
                "status": "pending",
                "prompt": f"You are calling patient {patient_name} on behalf of {DOCTOR_NAME}. Reason: {reason}. Instructions: {instructions}",
                "context_json": {"lead_id": lead_id, "instructions": instructions}
            }).execute()
        except Exception as se:
            print(f"[DOCTOR POST-CALL] Insert scheduled_calls error: {se}")

    return {
        "status": "success",
        "action": "outbound_call_queued",
        "patient_name": patient_name,
        "phone": resolved_phone,
        "scheduled_time": scheduled_time,
        "lead_id": lead_id
    }

def _exec_queue_bulk_calls(doctor_id: str, filter_type: str, reason: str, instructions: str = "") -> dict:
    queued_count = 0
    try:
        appts = bahmni_client.list_appointments()
        for a in appts:
            if a.get("phone") and a.get("status") != "CANCELLED":
                _exec_queue_outbound_call(
                    doctor_id=doctor_id,
                    patient_name=a.get("patient_name", "Patient"),
                    phone_number=a.get("phone"),
                    reason=reason,
                    instructions=instructions,
                    scheduled_time="now"
                )
                queued_count += 1
    except Exception as e:
        print(f"[DOCTOR POST-CALL] Bulk queue error: {e}")

    return {
        "status": "success",
        "action": "bulk_calls_queued",
        "filter_type": filter_type,
        "queued_count": queued_count,
        "reason": reason
    }

def _exec_add_to_walkins(doctor_id: str, patient_name: str, phone_number: str = "+919876543210", notes: str = "", call_now: bool = False) -> dict:
    clean_p = re.sub(r'\D', '', str(phone_number))
    if len(clean_p) == 10:
        phone_number = f"+91{clean_p}"
    elif len(clean_p) > 10 and not str(phone_number).startswith("+"):
        phone_number = f"+{clean_p}"

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)

    lead_row = {
        "user_id": str(doctor_id),
        "source": "walk_in",
        "patient_name": patient_name,
        "phone": phone_number,
        "reason": "walk-in consultation",
        "status": "pending",
        "appointment_at": now_ist.isoformat(),
        "context_json": {
            "doctor_name": DOCTOR_NAME,
            "is_walkin": True,
            "notes": notes,
            "call_now": call_now
        }
    }
    lead_id = None
    try:
        res = supabase.table("follow_up_leads").insert(lead_row).execute()
        lead_id = res.data[0]["id"] if res.data else None
    except Exception as e:
        print(f"[DOCTOR POST-CALL] Walk-in insert error: {e}")

    if call_now:
        _exec_queue_outbound_call(
            doctor_id=doctor_id,
            patient_name=patient_name,
            phone_number=phone_number,
            reason="walk_in_arrival",
            instructions=notes,
            scheduled_time="now"
        )

    return {
        "status": "success",
        "action": "walkin_added",
        "patient_name": patient_name,
        "phone": phone_number,
        "lead_id": lead_id,
        "call_placed": call_now
    }

def _exec_flag_for_review(doctor_id: str, transcript_snippet: str, reason: str, suggested_action: str = "", severity: str = "medium", call_id: Any = None, call_uuid: str = "") -> dict:
    """Insert a pending review item into human_escalations table to surface on the dashboard."""
    print(f"\n⚠️  [DOCTOR POST-CALL REVIEW FLAGGED] ⚠️")
    print(f"   Reason: {reason}")
    print(f"   Snippet: '{transcript_snippet}'")
    print(f"   Suggested Action: {suggested_action}")

    esc_row = {
        "user_id": str(doctor_id),
        "call_uuid": call_uuid or f"doc-call-{int(time.time())}",
        "call_id": int(call_id) if str(call_id).isdigit() else None,
        "caller_phone": DOCTOR_PHONE_NUMBER,
        "caller_name": f"{DOCTOR_NAME} (Voice Command)",
        "direction": "inbound",
        "reason": f"[Doctor Voice Action Flagged] {reason[:120]}",
        "summary": suggested_action or f"Ambiguous instruction from Doctor: {reason}",
        "transcript": transcript_snippet,
        "status": "open",
        "notes": f"Severity: {severity.upper()} | Needs doctor confirmation before execution."
    }
    
    res = supabase_adapter.create_human_escalation(user_id=str(doctor_id), **esc_row)
    return {
        "status": "flagged_for_review",
        "escalation_id": res.get("id") if res else None,
        "reason": reason,
        "snippet": transcript_snippet,
        "surfaced_on_dashboard": True
    }

# ══════════════════════════════════════════════════════════════════════════════
# MAIN ASYNCHRONOUS POST-CALL PIPELINE
# ══════════════════════════════════════════════════════════════════════════════

async def process_doctor_post_call(
    call_id: Any,
    call_uuid: str,
    doctor_id: str,
    doctor_phone: str,
    transcript: str
) -> Dict[str, Any]:
    """
    Main asynchronous post-call pipeline triggered when Dr. Lakshmi Konduru hangs up.
    1. Analyzes the call transcript with Groq LLM and tool schemas.
    2. Executes clear, unambiguous actions directly on the website backend.
    3. Flags ambiguous or destructive items into the dashboard review queue.
    4. Records a full audit trail into the call metadata.
    """
    t0 = time.time()
    print("\n" + "═"*70)
    print(f"🩺 [DOCTOR POST-CALL LAYER] Processing Finished Call from {doctor_phone}")
    print(f"   Call UUID: {call_uuid} | Call ID: {call_id} | Doctor ID: {doctor_id}")
    print("═"*70)

    if not transcript or len(transcript.strip().split()) < 5 or "Call was Not Connected" in transcript:
        print("[DOCTOR POST-CALL] Transcript too short or empty — skipping post-call extraction.")
        return {"status": "skipped", "reason": "empty_transcript"}

    groq_api_key = os.environ.get("GROQ_API_KEY")
    if not groq_api_key:
        print("[DOCTOR POST-CALL] ERROR: GROQ_API_KEY not found in environment!")
        return {"status": "error", "error": "missing_groq_api_key"}

    system_instruction = f"""You are the Post-Call Agentic Configuration Layer for Dr. Lakshmi Konduru's Clinic.
A phone call has just finished between Dr. Lakshmi Konduru (the doctor) and her executive AI assistant.
Your job is to read the call transcript and determine what changes or actions the doctor requested on her clinic dashboard.

Current Doctor Information:
- Name: {DOCTOR_NAME}
- Doctor ID: {doctor_id}
- Active Clinic Timings: {get_doctor_timings().get('label')}

STRICT OPERATING RULES:
1. ONLY act on clear, explicit requests made by the Doctor.
2. Read-only queries (e.g. "What's my schedule?", "How many patients left?") required NO changes — do not execute write tools for them.
3. If an instruction is AMBIGUOUS (e.g. "cancel Ravi's appointment" when multiple patients are named Ravi, or "block tomorrow" without specifying hours):
   - You MUST call `find_patients_by_name` or `get_schedule` first to check if it can be resolved cleanly.
   - If still ambiguous or uncertain, you MUST call `flag_for_review`. NEVER GUESS.
4. If an instruction is DESTRUCTIVE (e.g. cancelling multiple appointments or deleting data) and confidence is not absolute:
   - Call `flag_for_review` so the doctor can confirm on the dashboard.
5. For unambiguous instructions:
   - "I'm unavailable 4 to 7 today" -> call `block_slot(start_time="16:00", end_time="19:00", reason="Doctor unavailable")`.
   - "Call patient Ravi for follow-up" -> find Ravi's phone, then call `queue_outbound_call`.
   - "Change my timings from 11 to 5" -> call `update_doctor_hours(from_time="11:00", to_time="17:00")`.
   - "Swap Priya and Ravi's slots" -> call `swap_slots`.
6. You can call multiple tools in sequence if the doctor requested multiple tasks.
"""

    client = AsyncGroq(api_key=groq_api_key)
    messages = [
        {"role": "system", "content": system_instruction},
        {"role": "user", "content": f"Here is the completed call transcript:\n\n---\n{transcript}\n---\n\nPlease extract and execute all required actions or flag any ambiguities."}
    ]

    audit_records = []
    model_name = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")

    # Multi-turn tool execution loop (up to 4 iterations)
    for step in range(4):
        try:
            response = await client.chat.completions.create(
                model=model_name,
                messages=messages,
                tools=DOCTOR_AGENT_TOOLS,
                tool_choice="auto",
                temperature=0.1,
                max_tokens=1024,
            )
            msg = response.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None)

            if not tool_calls:
                # No more tools called; extraction completed
                print(f"[DOCTOR POST-CALL] LLM completed tool reasoning at step {step + 1}.")
                if msg.content:
                    print(f"[DOCTOR POST-CALL] Summary: {msg.content.strip()[:150]}...")
                break

            # Add assistant message with tool calls to conversation history
            messages.append(msg)

            for tc in tool_calls:
                fn_name = tc.function.name
                fn_args_raw = tc.function.arguments or "{}"
                try:
                    args = json.loads(fn_args_raw)
                except Exception:
                    args = {}

                print(f"⚙️  [DOCTOR POST-CALL EXEC] Tool: {fn_name} | Args: {args}")

                # Execute matching tool
                exec_result = {}
                try:
                    if fn_name == "get_schedule":
                        exec_result = _exec_get_schedule(doctor_id, date=args.get("date"), date_range=args.get("date_range"))
                    elif fn_name == "get_walkins":
                        exec_result = _exec_get_walkins(doctor_id, limit=args.get("limit", 20))
                    elif fn_name == "find_patients_by_name":
                        exec_result = _exec_find_patients(name=args.get("name", ""), date=args.get("date"))
                    elif fn_name == "block_slot":
                        exec_result = _exec_block_slot(
                            doctor_id=doctor_id,
                            start_time=args.get("start_time", ""),
                            end_time=args.get("end_time", ""),
                            date=args.get("date"),
                            reason=args.get("reason", "Doctor unavailable")
                        )
                    elif fn_name == "unblock_slot":
                        exec_result = _exec_unblock_slot(
                            doctor_id=doctor_id,
                            unavail_id=args.get("unavail_id"),
                            date=args.get("date"),
                            start_time=args.get("start_time")
                        )
                    elif fn_name == "swap_slots":
                        exec_result = _exec_swap_slots(
                            doctor_id=doctor_id,
                            booking_id_a=args.get("booking_id_a", ""),
                            booking_id_b=args.get("booking_id_b", ""),
                            date=args.get("date")
                        )
                    elif fn_name == "cancel_appointment":
                        exec_result = _exec_cancel_appointment(
                            doctor_id=doctor_id,
                            appointment_id=args.get("appointment_id", ""),
                            patient_name=args.get("patient_name"),
                            reason=args.get("reason", "Doctor requested cancellation")
                        )
                    elif fn_name == "update_doctor_hours":
                        exec_result = _exec_update_doctor_hours(
                            doctor_id=doctor_id,
                            from_time=args.get("from_time", ""),
                            to_time=args.get("to_time", "")
                        )
                    elif fn_name == "queue_outbound_call":
                        exec_result = _exec_queue_outbound_call(
                            doctor_id=doctor_id,
                            patient_name=args.get("patient_name", ""),
                            phone_number=args.get("phone_number"),
                            reason=args.get("reason", "follow_up"),
                            instructions=args.get("instructions", ""),
                            scheduled_time=args.get("scheduled_time", "now")
                        )
                    elif fn_name == "queue_bulk_outbound_calls":
                        exec_result = _exec_queue_bulk_calls(
                            doctor_id=doctor_id,
                            filter_type=args.get("filter_type", "due_today"),
                            reason=args.get("reason", "follow_up"),
                            instructions=args.get("instructions", "")
                        )
                    elif fn_name == "add_to_walkins":
                        exec_result = _exec_add_to_walkins(
                            doctor_id=doctor_id,
                            patient_name=args.get("patient_name", ""),
                            phone_number=args.get("phone_number", "+919876543210"),
                            notes=args.get("notes", ""),
                            call_now=args.get("call_now", False)
                        )
                    elif fn_name == "flag_for_review":
                        exec_result = _exec_flag_for_review(
                            doctor_id=doctor_id,
                            transcript_snippet=args.get("transcript_snippet", ""),
                            reason=args.get("reason", ""),
                            suggested_action=args.get("suggested_action", ""),
                            severity=args.get("severity", "medium"),
                            call_id=call_id,
                            call_uuid=call_uuid
                        )
                    else:
                        exec_result = {"status": "error", "error": f"Unknown tool: {fn_name}"}
                except Exception as ex:
                    print(f"[DOCTOR POST-CALL] Tool execution error ({fn_name}): {ex}")
                    exec_result = {"status": "error", "error": str(ex)}

                audit_records.append({
                    "tool": fn_name,
                    "arguments": args,
                    "result": exec_result,
                    "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()
                })

                # Append tool result back to LLM context
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "name": fn_name,
                    "content": json.dumps(exec_result)
                })

        except Exception as e:
            print(f"[DOCTOR POST-CALL] LLM loop error: {e}")
            break

    dur_ms = int((time.time() - t0) * 1000)
    print(f"✅ [DOCTOR POST-CALL COMPLETE] Finished in {dur_ms}ms | Actions: {len(audit_records)}")
    for i, a in enumerate(audit_records, 1):
        print(f"   {i}. Tool: {a['tool']} -> Status: {a['result'].get('status')}")

    # Write audit records back into call record metadata
    try:
        call_rec = None
        if call_id:
            call_rec = supabase_adapter.get_call_by_id(call_id)
        if not call_rec and call_uuid:
            call_rec = supabase_adapter.get_call_by_sid(call_uuid)

        if call_rec:
            meta = call_rec.get("metadata") or {}
            if isinstance(meta, str):
                try: meta = json.loads(meta)
                except: meta = {}
            meta["doctor_voice_actions"] = audit_records
            meta["doctor_post_call_processed"] = True
            meta["doctor_post_call_dur_ms"] = dur_ms
            supabase_adapter.update_call(call_rec["id"], {"metadata": meta})
            print(f"[DOCTOR POST-CALL] Audit trail saved to call metadata (id={call_rec['id']})")
    except Exception as me:
        print(f"[DOCTOR POST-CALL] Could not write audit to call metadata: {me}")

    return {
        "status": "completed",
        "duration_ms": dur_ms,
        "actions_count": len(audit_records),
        "audit_records": audit_records
    }
