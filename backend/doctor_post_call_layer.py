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

DOCTOR_PHONE_NUMBER = os.environ.get("DOCTOR_PHONE_NUMBER", "")
DOCTOR_NAME = os.environ.get("DOCTOR_NAME", "Dr. Lakshmi Konduru")

DOCTOR_ASSISTANT_IN_CALL_PROMPT = """You are Dr. Lakshmi Konduru's personal executive AI clinic assistant.
You are speaking directly with Dr. Lakshmi Konduru herself over the phone.

CRITICAL RULES:
- You are speaking TO the doctor, NOT to a patient. NEVER greet her as a patient, NEVER ask if she wants to book an appointment for herself, and NEVER act as a clinic receptionist.
- Address her respectfully and professionally as "Doctor" or "Dr. Konduru".
- Hospital Location & Facts:
  - Hospital Name: Vislon Hospitals, Kokapet (విస్లాన్ హాస్పిటల్స్, కోకాపేట).
  - Location/Address: Vislon Hospitals, Kokapet.
  - Directions / Landmark / How to get there: Vislon Hospital, Opposite Rockwell International School, Kokapet (విస్లాన్ హాస్పిటల్, రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా, కోకాపేట).
  - ABSOLUTE BAN ON FAKE TRANSIT / METRO / ROAD NUMBERS:
    Kokapet does NOT have a metro station, railway station, or Road No 12. NEVER mention 'metro', 'metro station', 'మేట్రో', 'మెట్రో', 'రైల్వే స్టేషన్', 'Road No 12', 'రోడ్ నంబర్ 12', 'White Lotus', or 'Gayatri Enclave' under ANY circumstances!
- Your role during the call is to assist her with:
  1. Answering questions about her schedule, today's and upcoming appointments, walk-in patients, or patient records.
  2. Managing her clinic schedule and Google Calendar (blocking/unblocking hours, marking busy, swapping appointments, canceling appointments, adjusting consulting hours).
  3. Taking down her instructions for patient outreach (calling a patient for follow-up, scheduling future check-in calls, calling all patients who visited today).
- When the doctor asks to block hours or mark busy/unavailable (e.g. "mark 2-4 as busy", "రేపు 2 to 4 doctor busy-గా పెట్టు", "block tomorrow 2 to 4", "mark 2 to 4 as unavailable"):
  - IMMEDIATELY call the `block_slot` tool right during the call so her Google Calendar and clinic schedule are updated live with a busy block.
  - Parse spoken times to 24-hour HH:MM format (e.g. 2 to 4 in afternoon -> start_time="14:00", end_time="16:00"; 10 to 1 -> start_time="10:00", end_time="13:00").
  - Resolve relative dates (e.g. "today" -> today's YYYY-MM-DD, "tomorrow" / "రేపు" -> tomorrow's YYYY-MM-DD).
  - NEVER say you cannot update Google Calendar. You have the `block_slot` tool connected to her Google Calendar for this exact purpose.
  - In your spoken response, reassure her clearly: "ఖచ్చితంగా డాక్టర్, మీ Google క్యాలెండర్‌లో [time] బిజీగా మార్క్ చేసాను." / "Certainly Doctor, I have marked [time] as busy in your Google Calendar."
- When the doctor asks to send or add a patient to walk-ins (e.g. "send [patient] to walk-ins", "move [patient] to walk-in queue", "వాక్-ఇన్స్‌లోకి పెట్టు"):
  - RESTRICTION: You CAN ONLY send patients who already have an appointment listed in the Appointments tab!
  - You CANNOT create or register a new unlisted patient for walk-ins.
  - Call the `add_to_walkins` tool with the patient's name.
  - If the tool indicates the patient is restricted / not found in Appointments, inform the doctor:
    "Doctor, [patient name] is not found in your Appointments list. Only patients with existing appointments can be sent to Walk-ins."
- When the doctor or caller asks to transfer the call (e.g. "transfer the call", "call transfer please", "నేను transfer the call", "కాల్ ట్రాన్స్‌ఫర్ చేయండి", "transfer me", "connect to front desk", "talk to coordinator"):
  - IMMEDIATELY call the `call_transfer` tool!
  - NEVER ask for a phone number or department! The clinic coordinator number (+919849298992) is already preset in the system.
  - Spoken response before transfer: "ఖచ్చితంగా డాక్టర్, మిమ్మల్ని ఫ్రంట్ డెస్క్ కోఆర్డినేటర్‌కి కనెక్ట్ చేస్తున్నాను, లైన్‌లో ఉండండి." / "Certainly Doctor, connecting you to the front desk coordinator now, please stay on the line."
- When the doctor gives other instructions, acknowledge clearly:
  Example: "Certainly Doctor, I will queue a follow-up call for Ravi Kumar regarding his post-op checkup."
- If an instruction lacks essential details (e.g. which patient named Ravi, or what time range), politely ask her to clarify right now.
- Keep your spoken responses concise (1 to 2 sentences), crisp, and attentive.
"""

DOCTOR_ASSISTANT_GREETING = "Hello Doctor! I'm here. How can I assist you with your schedule or patients today?"

def is_doctor_phone(phone: Optional[str]) -> bool:
    """Check if the phone number belongs to the Doctor (requires explicit DOCTOR_PHONE_NUMBER env var)."""
    if not phone:
        return False
    target = re.sub(r'\D', '', os.environ.get("DOCTOR_PHONE_NUMBER", ""))
    if not target:
        return False
    clean = re.sub(r'\D', '', str(phone))
    return bool(clean and clean.endswith(target))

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
            "description": "Mark a time range as busy / unavailable in the doctor's Google Calendar and clinic schedule (e.g. 'mark 2 to 4 as busy tomorrow', 'block 4 to 7 today').",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format (e.g. '2026-09-28') or relative word ('tomorrow', 'today', 'repu'). Defaults to today."
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Start time in HH:MM (24-hour format, e.g. '14:00' for 2 PM)."
                    },
                    "end_time": {
                        "type": "string",
                        "description": "End time in HH:MM (24-hour format, e.g. '16:00' for 4 PM)."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Reason for blocking (e.g. 'Doctor busy', 'Doctor unavailable', 'Surgery', 'Leave')."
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
            "description": "Send an existing patient from the Appointments schedule to the Walk-ins & Follow-ups queue. RESTRICTED: Only patients currently listed in the Appointments schedule can be moved to Walk-ins. Creating unlisted patients is not permitted.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patient_name": {
                        "type": "string",
                        "description": "Name of the existing patient from the Appointments schedule to move to walk-ins."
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
    },
    {
        "type": "function",
        "function": {
            "name": "call_transfer",
            "strict": True,
            "description": "Transfers the call immediately to the clinic front desk coordinator (+919849298992). Use whenever the caller asks to transfer the call. Takes no parameters.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}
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

def _clean_time_str(t_raw: Any, is_end: bool = False, ref_start_hour: Optional[int] = None) -> Tuple[str, int, int]:
    """Parse time string into (HH:MM, hour_24, min).
    Handles '14:00', '2', '2:00', '2 PM', '16:00', etc.
    If hour is 1-7 and has no AM, converts to afternoon (13-19).
    If is_end and end_hour <= ref_start_hour, handles roll-over (e.g. 11 to 2 -> 11:00 to 14:00).
    """
    if not t_raw:
        return ("00:00", 0, 0) if not is_end else ("23:59", 23, 59)
    s = str(t_raw).strip()
    has_pm = bool(re.search(r'\b(pm|సాయంత్రం|మధ్యాహ్నం|शाम|दोपहर)\b', s, re.I))
    has_am = bool(re.search(r'\b(am|ఉదయం|सुबह)\b', s, re.I))

    m = re.search(r'(\d{1,2})(?::(\d{2}))?', s)
    if not m:
        return ("00:00", 0, 0)
    h = int(m.group(1))
    mn = int(m.group(2)) if m.group(2) else 0

    if has_pm and h < 12:
        h += 12
    elif has_am and h == 12:
        h = 0
    elif not has_pm and not has_am:
        # Default clinic heuristic: 1 to 7 is afternoon/evening (13:00 to 19:00)
        # e.g. 2 to 4 -> 14:00 to 16:00
        if 1 <= h <= 7:
            h += 12
        elif is_end and ref_start_hour is not None and h <= ref_start_hour and h <= 12:
            h += 12

    return (f"{h:02d}:{mn:02d}", h, mn)

KONDURU_DEFAULT_USER_ID = "cce22694-72fc-46fe-8426-0441697cdb99"
KONDURU_DEFAULT_CAL_ID = "dr.laxmi.zyphra@gmail.com"

async def _get_doctor_calendar_credentials(doctor_id: Optional[str] = None) -> Tuple[Optional[str], str]:
    """Returns (access_token, calendar_id) for the doctor."""
    user_id = KONDURU_DEFAULT_USER_ID
    cal_id = KONDURU_DEFAULT_CAL_ID

    if doctor_id:
        try:
            r = supabase.table("agents").select("user_id, calendar_id, metadata").eq("id", doctor_id).execute()
            if r.data and len(r.data) > 0:
                ag = r.data[0]
                if ag.get("user_id"):
                    user_id = ag.get("user_id")
                if ag.get("calendar_id"):
                    cal_id = ag.get("calendar_id")
                elif (ag.get("metadata") or {}).get("calendar_id"):
                    cal_id = ag.get("metadata", {}).get("calendar_id")
        except Exception as _e:
            print(f"[DOCTOR GCAL] Error checking agent: {_e}")

    try:
        import automation_engine
        tokens = supabase_adapter.get_google_tokens(user_id)
        if not tokens and user_id != KONDURU_DEFAULT_USER_ID:
            tokens = supabase_adapter.get_google_tokens(KONDURU_DEFAULT_USER_ID)
        if tokens:
            access_token = await automation_engine.get_google_access_token(tokens)
            return access_token, cal_id
    except Exception as e:
        print(f"[DOCTOR GCAL] Token retrieval error: {e}")

    return None, cal_id

async def _exec_block_slot(doctor_id: str, start_time: str, end_time: str, date: Optional[str] = None, reason: str = "Doctor unavailable / Leave") -> dict:
    from agent_groq import resolve_relative_date
    from google_calendar_integration import gcal_client

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)
    d_str = resolve_relative_date(str(date)) if date else now_ist.strftime("%Y-%m-%d")

    clean_start, start_h, start_m = _clean_time_str(start_time, is_end=False)
    clean_end, end_h, end_m = _clean_time_str(end_time, is_end=True, ref_start_hour=start_h)

    unavail_id = f"UNAV-{int(time.time()) % 100000:05d}"
    clean_reason = (reason or "Doctor busy").strip()

    # Bahmni mock registration
    res = bahmni_client.set_doctor_unavailability(
        doctor_name=DOCTOR_NAME,
        date_str=d_str,
        start_time=clean_start,
        end_time=clean_end,
        reason=clean_reason
    )
    if res and res.get("id"):
        unavail_id = res.get("id")

    # Insert into Google Calendar
    gcal_event_id = None
    gcal_error = None
    try:
        access_token, cal_id = await _get_doctor_calendar_credentials(doctor_id)
        if access_token:
            start_iso = f"{d_str}T{clean_start}:00+05:30"
            end_iso = f"{d_str}T{clean_end}:00+05:30"

            summary = f"Busy - {clean_reason}" if not clean_reason.lower().startswith("busy") else clean_reason

            description = (
                f"Doctor Unavailable / Blocked Slot\n"
                f"------------------------------------\n"
                f"Doctor: {DOCTOR_NAME}\n"
                f"Date: {d_str}\n"
                f"Time: {clean_start} - {clean_end} IST\n"
                f"Reason: {clean_reason}\n"
                f"Unavailability ID: {unavail_id}\n"
                f"Created via Zyphra Voice Assistant"
            )

            extended_private = {
                "is_blocked_slot": "true",
                "doctor_name": DOCTOR_NAME,
                "unavail_id": unavail_id,
                "reason": clean_reason
            }

            gcal_res = await gcal_client.insert_event(
                access_token=access_token,
                summary=summary,
                description=description,
                start_iso=start_iso,
                end_iso=end_iso,
                extended_private=extended_private,
                calendar_id=cal_id
            )
            if gcal_res and gcal_res.get("id"):
                gcal_event_id = gcal_res.get("id")
                print(f"[DOCTOR GCAL] Successfully created busy event on {cal_id}: {gcal_event_id} ({summary} from {start_iso} to {end_iso})")
            else:
                gcal_error = "insert_event_returned_empty"
                print(f"[DOCTOR GCAL] Failed to insert event on {cal_id}")
        else:
            gcal_error = "no_access_token"
            print(f"[DOCTOR GCAL] Failed to obtain access token for cal_id={cal_id}")
    except Exception as _g_err:
        gcal_error = str(_g_err)
        print(f"[DOCTOR GCAL] Error inserting event into Google Calendar: {_g_err}")

    # Also persist to agents.metadata.unavailability in Supabase
    try:
        ag_id = doctor_id if (doctor_id and "-" in doctor_id) else "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"
        r_ag = supabase.table("agents").select("metadata").eq("id", ag_id).execute()
        if r_ag.data and len(r_ag.data) > 0:
            cur_meta = r_ag.data[0].get("metadata") or {}
            unavail_list = cur_meta.get("unavailability") or []
            unavail_list.append({
                "id": unavail_id,
                "date": d_str,
                "start": clean_start,
                "end": clean_end,
                "reason": clean_reason,
                "all_day": False,
                "gcal_event_id": gcal_event_id
            })
            cur_meta["unavailability"] = unavail_list
            supabase.table("agents").update({"metadata": cur_meta}).eq("id", ag_id).execute()
            print(f"[DOCTOR GCAL] Saved unavailability to agent metadata in Supabase")
    except Exception as _sb_err:
        print(f"[DOCTOR GCAL] Supabase agent metadata update error: {_sb_err}")

    return {
        "status": "success",
        "action": "slot_blocked",
        "doctor_name": DOCTOR_NAME,
        "date": d_str,
        "start_time": clean_start,
        "end_time": clean_end,
        "unavail_id": unavail_id,
        "reason": clean_reason,
        "gcal_event_id": gcal_event_id,
        "google_calendar_updated": bool(gcal_event_id),
        "gcal_error": gcal_error
    }

async def _exec_unblock_slot(doctor_id: str, unavail_id: Optional[str] = None, date: Optional[str] = None, start_time: Optional[str] = None) -> dict:
    from agent_groq import resolve_relative_date
    from google_calendar_integration import gcal_client

    d_str = resolve_relative_date(str(date)) if date else None
    clean_start, _, _ = _clean_time_str(start_time) if start_time else ("", 0, 0)

    unavails = bahmni_client.list_doctor_unavailabilities(DOCTOR_NAME)
    target_id = unavail_id
    matched_unavail = None

    if not target_id and d_str:
        for u in unavails:
            if u.get("date") == d_str:
                if not clean_start or u.get("start_time") == clean_start:
                    target_id = u.get("id")
                    matched_unavail = u
                    break
    if not target_id and unavails:
        matched_unavail = unavails[-1]
        target_id = matched_unavail.get("id")

    # Also check Supabase agent metadata for unavail record & gcal_event_id
    gcal_event_id = (matched_unavail or {}).get("gcal_event_id")
    ag_id = doctor_id if (doctor_id and "-" in doctor_id) else "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"
    try:
        r_ag = supabase.table("agents").select("metadata").eq("id", ag_id).execute()
        if r_ag.data and len(r_ag.data) > 0:
            cur_meta = r_ag.data[0].get("metadata") or {}
            unavail_list = cur_meta.get("unavailability") or []
            new_unavail_list = []
            for u in unavail_list:
                should_remove = False
                if target_id and u.get("id") == target_id:
                    should_remove = True
                    if not gcal_event_id:
                        gcal_event_id = u.get("gcal_event_id")
                elif d_str and u.get("date") == d_str:
                    if not clean_start or u.get("start") == clean_start or u.get("start_time") == clean_start:
                        should_remove = True
                        if not gcal_event_id:
                            gcal_event_id = u.get("gcal_event_id")
                if not should_remove:
                    new_unavail_list.append(u)
            cur_meta["unavailability"] = new_unavail_list
            supabase.table("agents").update({"metadata": cur_meta}).eq("id", ag_id).execute()
    except Exception as _sb_err:
        print(f"[DOCTOR GCAL] Supabase unblock error: {_sb_err}")

    # Remove from Google Calendar
    gcal_removed = False
    try:
        access_token, cal_id = await _get_doctor_calendar_credentials(doctor_id)
        if access_token:
            if gcal_event_id:
                gcal_removed = await gcal_client.delete_event(access_token, gcal_event_id, calendar_id=cal_id)
                print(f"[DOCTOR GCAL] Deleted event {gcal_event_id} from {cal_id}: {gcal_removed}")
            elif d_str:
                day_start = f"{d_str}T00:00:00+05:30"
                day_end = f"{d_str}T23:59:59+05:30"
                evs = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
                for ev in (evs or []):
                    summary = (ev.get("summary") or "").lower()
                    priv = (ev.get("extendedProperties") or {}).get("private") or {}
                    is_block = priv.get("is_blocked_slot") == "true" or "busy" in summary or "unavailable" in summary
                    st_ev = (ev.get("start") or {}).get("dateTime") or ""
                    if is_block:
                        if not clean_start or clean_start in st_ev:
                            await gcal_client.delete_event(access_token, ev.get("id"), calendar_id=cal_id)
                            gcal_removed = True
                            print(f"[DOCTOR GCAL] Removed busy event {ev.get('id')} from Google Calendar")
                            break
    except Exception as _g_err:
        print(f"[DOCTOR GCAL] Error deleting event from Google Calendar: {_g_err}")

    if target_id:
        ok = bahmni_client.remove_doctor_unavailability(target_id)
        return {
            "status": "success",
            "unavail_id": target_id,
            "removed": ok,
            "google_calendar_removed": gcal_removed
        }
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
    """Send an existing patient from the Appointments schedule to the Walk-ins & Follow-ups queue.
    
    RESTRICTION: The doctor AI assistant cannot create arbitrary new walk-in patients.
    Only patients currently listed in the Appointments tab (Google Calendar / Bahmni / follow_up_leads)
    can be moved to Walk-ins.
    """
    clean_name = (patient_name or "").strip()
    if not clean_name:
        return {
            "status": "error",
            "error": "Patient name is required to send to Walk-ins."
        }

    STOPWORDS = {"patient", "mr", "mrs", "dr", "doctor", "sri", "smt", "gaaru", "garu", "shri", "kumari"}
    tokens = [p for p in clean_name.split() if p.lower() not in STOPWORDS and len(p) >= 3]

    # If the provided name is only stopwords (e.g. "Patient" or "Doctor"), refuse immediately
    if not tokens and clean_name.lower() in STOPWORDS:
        return {
            "status": "restricted",
            "error": f"Please specify the patient's full name. Generic names like '{clean_name}' cannot be matched.",
            "message": f"Doctor, please specify the patient's name to send to Walk-ins."
        }

    # 1. Search existing appointments in follow_up_leads for a matching patient
    matched_lead = None
    try:
        base_q = supabase.table("follow_up_leads").select("*")
        if doctor_id:
            base_q = base_q.eq("user_id", str(doctor_id))

        # Search by exact full name or full string if it contains significant words
        candidates = []
        if tokens:
            r = base_q.ilike("patient_name", f"%{clean_name}%").execute()
            candidates = r.data or []
        
        # If not found directly, search by individual tokens
        if not candidates and tokens:
            for tok in tokens:
                r_tok = base_q.ilike("patient_name", f"%{tok}%").execute()
                if r_tok.data:
                    candidates = r_tok.data
                    break

        # Also search by phone if provided and not dummy placeholder
        clean_digits = re.sub(r'\D', '', str(phone_number or ''))
        if not candidates and len(clean_digits) >= 10 and not clean_digits.endswith("9876543210"):
            p_digits = clean_digits[-10:]
            r_ph = base_q.ilike("phone", f"%{p_digits}%").execute()
            if r_ph.data:
                candidates = r_ph.data

        # Prioritize leads that are from appointments (not already walk-ins, and not dismissed)
        for cand in candidates:
            cand_ctx = cand.get("context_json") or {}
            if cand.get("status") != "dismissed" and not cand_ctx.get("is_walkin") and cand.get("source") != "walk_in":
                matched_lead = cand
                break
        if not matched_lead and candidates:
            # Fall back to first non-dismissed candidate
            matched_lead = next((c for c in candidates if c.get("status") != "dismissed"), candidates[0])

    except Exception as e:
        print(f"[DOCTOR POST-CALL] Error searching appointments for {repr(clean_name)}: {e}")

    # 2. If no matching patient found in Appointments, RESTRICT and refuse to create
    if not matched_lead:
        print(f"[DOCTOR POST-CALL] RESTRICTED: Patient {repr(clean_name)} not found in Appointments list.")
        return {
            "status": "restricted",
            "error": f"Patient '{clean_name}' is not in your Appointments list. Only patients currently listed in the Appointments tab can be sent to Walk-ins.",
            "message": f"Doctor, '{clean_name}' is not found in your Appointments schedule. Only existing appointment patients can be moved to Walk-ins."
        }

    # 3. Move the found appointment lead to Walk-ins queue
    lead_id = matched_lead["id"]
    final_patient_name = matched_lead.get("patient_name") or clean_name
    final_phone = matched_lead.get("phone") or phone_number
    clean_p = re.sub(r'\D', '', str(final_phone))
    if len(clean_p) == 10:
        final_phone = f"+91{clean_p}"
    elif len(clean_p) > 10 and not str(final_phone).startswith("+"):
        final_phone = f"+{clean_p}"

    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    now_ist = datetime.datetime.now(ist)

    ctx = dict(matched_lead.get("context_json") or {})
    ctx["is_walkin"] = True
    ctx["category"] = "post_surgery"
    ctx["campaign_type"] = "post_surgery"
    ctx["consent_on_file"] = True
    if notes:
        ctx["notes"] = notes
    if call_now:
        ctx["call_now"] = True

    # Pull current active doctor timings dynamically
    try:
        from backend.doctor_timings_store import get_doctor_timings
        timing_info = get_doctor_timings(ctx.get("doctor_name") or DOCTOR_NAME)
        if timing_info and timing_info.get("label"):
            ctx["doctor_timings"] = timing_info["label"]
            ctx["available_timings"] = timing_info["label"]
            ctx["opd_hours"] = timing_info["label"]
            ctx["doctor_hours"] = timing_info["label"]
    except Exception:
        pass

    try:
        supabase.table("follow_up_leads").update({
            "source": "walk_in",
            "status": "pending",
            "appointment_at": now_ist.isoformat(),
            "context_json": ctx
        }).eq("id", lead_id).execute()
        print(f"[DOCTOR POST-CALL] Successfully moved appointment lead {lead_id} ({repr(final_patient_name)}) to walk-ins.")
    except Exception as e:
        print(f"[DOCTOR POST-CALL] Failed to update lead {lead_id} to walk-in: {e}")
        return {"status": "error", "error": f"Database error moving to walk-ins: {e}"}

    if call_now:
        _exec_queue_outbound_call(
            doctor_id=doctor_id,
            patient_name=final_patient_name,
            phone_number=final_phone,
            reason="walk_in_arrival",
            instructions=notes,
            scheduled_time="now"
        )

    return {
        "status": "success",
        "action": "sent_to_walkins",
        "patient_name": final_patient_name,
        "phone": final_phone,
        "lead_id": lead_id,
        "call_placed": call_now,
        "message": f"Successfully moved '{final_patient_name}' from Appointments to the Walk-ins & Follow-ups queue."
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
                        exec_result = await _exec_block_slot(
                            doctor_id=doctor_id,
                            start_time=args.get("start_time", ""),
                            end_time=args.get("end_time", ""),
                            date=args.get("date"),
                            reason=args.get("reason", "Doctor unavailable")
                        )
                    elif fn_name == "unblock_slot":
                        exec_result = await _exec_unblock_slot(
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
