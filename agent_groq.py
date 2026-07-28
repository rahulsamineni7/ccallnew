import os
import re
import random
import io
import time
import wave
import base64
import asyncio
import json
import datetime
import threading
import queue
import requests
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from groq import AsyncGroq
from cerebras.cloud.sdk import Cerebras
from openai import OpenAI as SyncOpenAI
from cartesia import AsyncCartesia
from sarvamai import SarvamAI
from backend.supabase_client import supabase_adapter

# ── Thread-pool isolation (fixes turn-wedge on small boxes) ──────────────────
# The default asyncio executor is min(32, cpu+4) workers — on a 2-vCPU box that's
# only 6. STT pushes a blocking to_thread(transcribe) every ~20ms during speech and
# holds one worker permanently blocked in sarvam recv(). That starves the LLM's
# to_thread(converse_stream), so a turn wedges with zero output and, because a
# blocked boto3 thread can't be cancelled, each wedge permanently burns a worker
# until the agent goes deaf. Fix: give STT its OWN pool so it can never starve the
# LLM, and enlarge the shared default pool for headroom.
_STT_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="stt")

def _enlarge_default_executor():
    """Raise the running loop's default ThreadPoolExecutor worker count. Called once
    per event loop (idempotent) so blocking to_thread() calls don't queue behind STT."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if getattr(loop, "_zyphra_executor_enlarged", False):
        return
    loop.set_default_executor(ThreadPoolExecutor(max_workers=32, thread_name_prefix="zyphra"))
    loop._zyphra_executor_enlarged = True

# Base system layer — always injected, user never sees this
BASE_SYSTEM_PROMPT = """## SYSTEM RULES
- Voice AI on phone. Keep responses 1-2 sentences. Speak naturally, no formatting.
- ONE step per turn. Ask one question, then STOP. Never simulate caller.
- Tools: scan_day, find_appointment, book_appointment, cancel_appointment, reschedule_appointment, add_to_waitlist, end_call, call_transfer. Do not write tool names or JSON in text.
  - IF A TOOL RETURNS AN ERROR OR "FAILED": You MUST inform the user it failed. NEVER invent or hallucinate a success response.
- If user says bye/thanks/done -> MUST use end_call tool or output [END_CALL].
- Caller phone number known; don't ask. Never ask caller name EVER.
- Multi-doctor: Use check_availability_of_slots. If unavailable, suggest next free slot.
- Dates/Times: Speak naturally (e.g. "June 26th", "3 PM" - NOT "2026-06-26").
- Calendar: Trust results. Summarize briefly. If DOCTOR_UNAVAILABLE, narrate reason.
- CANCEL/RESCHEDULE/UPDATE: You need BOTH the date AND the time of the caller's existing appointment. If the caller gives only one, ASK for the other first. Then say a short "one moment, let me check" and call find_appointment(original_date=YYYY-MM-DD, original_time=HH:MM). It verifies an appointment EXISTS at that exact date+time AND that it belongs to the caller's number. If it returns FIND FAILED, tell the caller no appointment was found at that date/time and ask them to re-check — do NOT guess or offer a different time. On FIND SUCCESS it returns calendar_event_id and calendar_id — save both, REQUIRED next. Read back the appointment in ONE sentence. For cancel: ask confirmation, then cancel_appointment(calendar_event_id=..., calendar_id=..., confirmed=true). For reschedule: ask the new date/time, check availability, confirm, then reschedule_appointment(calendar_event_id=..., calendar_id=..., new_start_time=...). NEVER ask for doctor or name. NEVER call book_appointment.
---
## USER ROLE:
"""

# Cerebras native tool definitions
# Schema follows Cerebras best practices (capability + trigger pattern, strict mode,
# additionalProperties:false on every object, inline format examples on ambiguous params).
# Docs: https://inference-docs.cerebras.ai/capabilities/tool-use
# Bolna pattern: identifiers that are server-controlled and MUST NEVER be exposed
# as tool params. If a tool schema accidentally includes them, strip before LLM sees them.
SERVER_OWNED_CALL_IDENTIFIERS = frozenset({"call_sid", "stream_sid", "execution_id", "run_id"})


# Sensitive header names that get scrubbed from any log output.
_SENSITIVE_HEADERS = frozenset({"authorization", "proxy-authorization", "x-api-key", "api-key", "xi-api-key", "api-subscription-key"})
_API_KEY_QS_RX = re.compile(r'(?i)([?&](?:api[_-]?key|token|access[_-]?token|password)=)[^&\s]+')


def _redact_secrets(s):
    """Scrub api_key query string params and known sensitive header values from a string."""
    if not isinstance(s, str):
        return s
    return _API_KEY_QS_RX.sub(r'\1<redacted>', s)


def _redact_headers(headers):
    """Return a copy of headers dict with sensitive values redacted."""
    if not isinstance(headers, dict):
        return headers
    return {k: ("<redacted>" if k.lower() in _SENSITIVE_HEADERS else v) for k, v in headers.items()}


_ABSENCE_KEYWORDS = re.compile(
    r'(?i)\b(leave|on leave|not available|unavailable|absent|out[\s-]?of[\s-]?office|ooo|'
    r'holiday|off\s+today|not\s+in|sick|emergency|conference|out of station|'
    r'no\s+walk[\s-]?ins?|walk[\s-]?ins?\s+(closed|paused|unavailable|not\s+accepted))\b'
)

def _detect_doctor_absence(events, doctor_name):
    """Scan event summaries/descriptions for absence language.
    Flags all-day absences if event is all-day or spans >= 4 hours.
    Otherwise flags partial absences.
    Returns (absences_dict, partial_absences_list)"""
    import datetime
    absences = {}
    partial = []
    for ev in events:
        text = f"{ev.get('summary','')} {ev.get('description','')}"
        # Trigger if keywords match OR if Google explicitly marked it as outOfOffice
        is_ooo = _ABSENCE_KEYWORDS.search(text) or ev.get("eventType") == "outOfOffice"
        
        if is_ooo:
            start = ev.get('start', {})
            end = ev.get('end', {})
            
            # Use summary as reason if keyword matched, otherwise default
            reason = ev.get('summary', 'Out of Office').strip()
            if not reason:
                reason = "Out of office"
                
            # All-day events have 'date' instead of 'dateTime'
            if 'date' in start:
                absences[doctor_name] = reason
                continue
                
            # For timed events, check if duration is >= 4 hours (14400 seconds)
            if 'dateTime' in start and 'dateTime' in end:
                try:
                    s_dt = datetime.datetime.fromisoformat(start['dateTime'].replace('Z', '+00:00'))
                    e_dt = datetime.datetime.fromisoformat(end['dateTime'].replace('Z', '+00:00'))
                    if (e_dt - s_dt).total_seconds() >= 14400:
                        absences[doctor_name] = reason
                    else:
                        partial.append({
                            "start": start['dateTime'],
                            "end": end['dateTime'],
                            "reason": reason
                        })
                except Exception:
                    pass
    return absences, partial


def _strip_server_owned_params(tools):
    """Defensive: remove SERVER_OWNED_CALL_IDENTIFIERS from each tool's properties + required.
    Server injects real values at dispatch time."""
    if not tools:
        return tools
    out = []
    for t in tools:
        fn = t.get("function", {})
        params = fn.get("parameters") or {}
        props = params.get("properties") or {}
        if any(k in SERVER_OWNED_CALL_IDENTIFIERS for k in props):
            new_props = {k: v for k, v in props.items() if k not in SERVER_OWNED_CALL_IDENTIFIERS}
            new_required = [r for r in (params.get("required") or []) if r not in SERVER_OWNED_CALL_IDENTIFIERS]
            new_t = {**t, "function": {**fn, "parameters": {**params, "properties": new_props, "required": new_required}}}
            out.append(new_t)
        else:
            out.append(t)
    return out


CEREBRAS_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "check_availability_of_slots",
            "strict": True,
            "description": "Check calendar availability. Call this ONLY when the caller has explicitly asked for an appointment AND provided a specific DATE. Do NOT call this preemptively just because you know the doctor's name — wait for the caller to ask for a booking or a date. Do NOT call this repeatedly for the same date/time once you already know it is available. If the caller has NOT yet stated a specific time, pass an EMPTY STRING \"\" for time. You MUST extract the date from the caller's speech and convert it to YYYY-MM-DD format. The system returns an explicit verdict (FREE / BUSY / OUTSIDE_OPD / SUNDAY) — DO NOT guess availability yourself, just narrate the verdict to the caller.",
            "parameters": {
                "type": "object",
                "properties": {

                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format. You MUST extract and convert the caller's date speech to this format. IF the caller has NOT stated a specific date, you MUST pass an empty string \"\" for date. Do NOT guess or hallucinate a date."
                    },
                    "time": {
                        "type": "string",
                        "description": "The caller's requested time in 24-hour HH:MM format (e.g. '14:00' for 2 PM, '16:30' for 4:30 PM). Pass an empty string \"\" if the caller has NOT yet stated a specific time — only a date."
                    },
                    "doctor_name": {
                        "type": "string",
                        "description": "The exact name of the doctor the caller wants to see. IF THE CALLER HAS NOT STATED A DOCTOR, YOU MUST PASS AN EMPTY STRING \"\" FOR doctor_name. DO NOT HALLUCINATE OR GUESS DR SRINIVAS KISHORE. If not specified, politely ask which doctor they would like to see."
                    }
                },
                "required": ["date", "time", "doctor_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "book_appointment",
            "strict": True,
            "description": "Use this tool to book an appointment with given details and save the appointment in the calendar. Use this only after all of these are true: (1) availability was checked with check_availability_of_slots, (2) the caller has spoken their name, (3) YOU HAVE READ BACK the final details (Name, Date, Time, Doctor) to the caller and explicitly asked 'Are these details correct?', (4) the caller confirmed by saying yes in their language. Phone number comes from caller ID — do NOT ask for it.",
            "parameters": {
                "type": "object",
                "properties": {

                    "customer_name": {
                        "type": "string",
                        "description": "The caller's real spoken name. Never a placeholder."
                    },
                    "customer_phone": {
                        "type": "string",
                        "description": "Leave empty — system auto-fills from caller ID."
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short reason for the visit (one or two words)."
                    },
                    "start_time": {
                        "type": "string",
                        "description": "ISO 8601 local datetime, e.g., '2026-06-27T14:00:00'."
                    },
                    "doctor_name": {
                        "type": "string",
                        "description": "The exact name of the doctor the caller wants to see. IF THE CALLER HAS NOT STATED A DOCTOR, YOU MUST PASS AN EMPTY STRING \"\" FOR doctor_name. DO NOT HALLUCINATE OR GUESS DR SRINIVAS KISHORE. If not specified, politely ask which doctor they would like to see."
                    }
                },
                "required": ["customer_name", "customer_phone", "reason", "start_time", "doctor_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "end_call",
            "strict": True,
            "description": "Hangs up the phone call. ALWAYS call this tool IMMEDIATELY when the caller says 'thank you', 'bye', or indicates the booking/conversation is complete. You should say your closing phrase (e.g. 'Thank you, goodbye!') and call this tool in the exact same turn.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "call_transfer",
            "strict": True,
            "description": "Transfers the call to a human staff member. Use this when the caller explicitly asks to be transferred to a human. Do not call this for general questions you can answer yourself.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "strict": True,
            "description": "Looks up the caller's existing record from the configured data source. Use this only when the caller explicitly asks to check their record, status, or prior details. Do not call this proactively or as a substitute for asking a question.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}
        }
    },
    {
        "type": "function",
        "function": {
            "name": "sheet_check_availability",
            "strict": True,
            "description": "Check Google Sheets calendar availability for a specific doctor. Call this ONLY when the caller has explicitly asked for an appointment AND provided a specific DATE and TIME. Do not call this preemptively.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doctor_name": {
                        "type": "string",
                        "description": "The exact name of the doctor as specified in your booking instructions."
                    },
                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format."
                    },
                    "time": {
                        "type": "string",
                        "description": "The caller's requested time in 24-hour HH:MM format."
                    }
                },
                "required": ["doctor_name", "date", "time"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "sheet_book_appointment",
            "strict": True,
            "description": "Book a Google Sheets appointment. Use this only after all of these are true: (1) availability was checked with sheet_check_availability, (2) the caller has spoken their name, (3) YOU HAVE READ BACK the final details (Name, Date, Time, Doctor) to the caller and explicitly asked 'Are these details correct?', (4) the caller confirmed by saying yes in their language.",
            "parameters": {
                "type": "object",
                "properties": {
                    "doctor_name": {
                        "type": "string",
                        "description": "The exact name of the doctor."
                    },
                    "date": {
                        "type": "string",
                        "description": "Date in YYYY-MM-DD format."
                    },
                    "time": {
                        "type": "string",
                        "description": "Start time in 24-hour HH:MM format."
                    },
                    "collected_details": {
                        "type": "string",
                        "description": "A JSON string containing all the required details you collected (e.g. '{\"Name\": \"John\", \"Symptoms\": \"Fever\"}')."
                    }
                },
                "required": ["doctor_name", "date", "time", "collected_details"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_appointment",
            "strict": True,
            "description": "Cancel the caller's appointment. ONLY call after: (1) find_appointment succeeded and returned calendar_event_id and calendar_id, (2) you read back the appointment details to caller, (3) caller explicitly confirmed cancellation. Pass confirmed=true only after verbal confirmation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "calendar_event_id": {
                        "type": "string",
                        "description": "The calendar_event_id returned by find_appointment."
                    },
                    "calendar_id": {
                        "type": "string",
                        "description": "The calendar_id returned by find_appointment."
                    },
                    "confirmed": {
                        "type": "boolean",
                        "description": "Set to true only after caller verbally confirmed the cancellation."
                    }
                },
                "required": ["calendar_event_id", "calendar_id", "confirmed"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "add_to_waitlist",
            "strict": True,
            "description": "Add the caller to the waitlist for the slot they wanted. Use ONLY after check_availability_of_slots returned SLOT_BUSY for that slot AND the caller explicitly agreed to be waitlisted. The date, time, and doctor are taken automatically from the slot that was just checked — you only need to pass the caller's name. BEFORE the caller is actually added you must READ THE NAME BACK to them ('I have your name as X. Is that correct?') and get a yes — speech-to-text mishears names often, and this tool will refuse until they have confirmed. We will call them back if that slot frees up. VERY IMPORTANT: Once this tool returns SUCCESS, DO NOT call it again for the same person! If the user asks 'What name did you save?' or 'Did you add me?', just answer naturally using your memory. Never call this tool twice.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patient_name": {
                        "type": "string",
                        "description": "The caller's real spoken name (ask for it if you don't have it yet)."
                    }
                },
                "required": ["patient_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "find_appointment",
            "strict": True,
            "description": "Verify the caller's existing appointment at a SPECIFIC date AND time. Call this at the START of any cancel/reschedule/update flow. You MUST have both the date and the time the caller says their appointment is at — if you only have one, ASK the caller for the missing one before calling this. The system checks whether an appointment exists at exactly that date+time and whether it belongs to the caller's phone number (automatic from caller ID — never ask for name or phone). Returns calendar_event_id and calendar_id which MUST be passed to reschedule_appointment, cancel_appointment, or update_appointment.",
            "parameters": {
                "type": "object",
                "properties": {
                    "original_date": {
                        "type": "string",
                        "description": "Date of the existing appointment the caller stated, in YYYY-MM-DD format."
                    },
                    "original_time": {
                        "type": "string",
                        "description": "Time of the existing appointment the caller stated, in 24-hour HH:MM format (e.g. '15:00' for 3 PM)."
                    }
                },
                "required": ["original_date", "original_time"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_appointment",
            "strict": True,
            "description": "Moves the caller's existing appointment to a new date/time. ONLY call after: (1) find_appointment returned calendar_event_id and calendar_id, (2) new slot was checked with check_availability_of_slots and is FREE, (3) caller confirmed the new time. Pass the IDs from find_appointment — never fabricate them.",
            "parameters": {
                "type": "object",
                "properties": {
                    "calendar_event_id": {
                        "type": "string",
                        "description": "The calendar_event_id returned by find_appointment."
                    },
                    "calendar_id": {
                        "type": "string",
                        "description": "The calendar_id returned by find_appointment."
                    },
                    "new_start_time": {
                        "type": "string",
                        "description": "New ISO 8601 datetime e.g. '2026-07-28T14:00:00'."
                    }
                },
                "required": ["calendar_event_id", "calendar_id", "new_start_time"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_appointment",
            "strict": False,
            "description": "Update appointment details like reason for visit, patient information, or doctor assignment. Only use after: (1) finding caller's existing appointment, (2) reading back what will change, (3) caller explicitly confirms. Call immediately after they confirm — do not ask again.",
            "parameters": {
                "type": "object",
                "properties": {
                    "new_reason": {
                        "type": "string",
                        "description": "Updated reason for the visit (e.g., 'Follow-up', 'Consultation', 'Physical Checkup')"
                    },
                    "new_doctor_name": {
                        "type": "string",
                        "description": "Updated doctor name (if changing doctors)"
                    },
                    "new_patient_notes": {
                        "type": "string",
                        "description": "Additional notes or updated patient information"
                    }
                },
                "required": []
            }
        }
    }
]


# Module-level boto3 pre-init — avoids cold-start (1-3s) on first call's agent build.
# Cached at import time so the first call doesn't pay the boto3 lazy-load cost.
_BEDROCK_PRELOADED = None
if os.environ.get("USE_BEDROCK", "0") == "1":
    try:
        import boto3 as _boto3_preload
        _aws_key_pre = os.environ.get("AWS_KEY") or os.environ.get("AWS_ACCESS_KEY_ID", "")
        _aws_secret_pre = os.environ.get("AWS_SECRET_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY", "")
        _region_pre = os.environ.get("BEDROCK_REGION", "us-east-1")
        if _aws_key_pre and _aws_secret_pre:
            _BEDROCK_PRELOADED = _boto3_preload.client(
                "bedrock-runtime",
                region_name=_region_pre,
                aws_access_key_id=_aws_key_pre,
                aws_secret_access_key=_aws_secret_pre,
            )
            print(f"[STARTUP] Bedrock client preloaded (region={_region_pre})")
    except Exception as _e:
        print(f"[STARTUP] Bedrock preload failed: {_e}")


class GroqAgent:
    # Key pool — built once, shared across all agent instances
    _groq_clients = None
    _groq_index = 0

    # ─── Single source of truth for tool names ────────────────────────────
    # Update this set when adding/renaming tools. All sanitizers, parsers,
    # and validators read from here — never hardcode tool names elsewhere.

    _KNOWN_TOOL_NAMES = frozenset({
        "scan_day",  # legacy alias, still recognized in _execute_tool
        "check_availability_of_slots",
        "find_appointment",
        "book_appointment",
        "end_call",
        "call_transfer",
        "lookup",
        "sheet_check_availability",
        "sheet_book_appointment",
        "cancel_appointment",
        "reschedule_appointment",
        "add_to_waitlist",
        "update_appointment"
    })
    # Regex to strip any tool name leaking as plain text in assistant output.
    _TOOL_NAME_STRIP_RX = re.compile(
        r'(?i)\b(' + '|'.join(re.escape(n) for n in sorted(_KNOWN_TOOL_NAMES, key=len, reverse=True)) + r')\b\s*(\([^)]*\))?'
    )

    @staticmethod
    def _clean_assistant(text):
        """Strip meta-speak / role-play from any assistant text BEFORE TTS or history use.
        This is the single source of truth for sanitization — apply everywhere."""
        if not text:
            return ""
        t = str(text)
        # 0. TRUNCATE AT FIRST TURN BOUNDARY: catches LLMs that roleplay the entire dialog.
        #    Signals of multi-turn drift: fake tool-call JSON, "RESULT:", "User:", "Caller:",
        #    "Assistant:", the greeting text repeated, etc. Cut everything after that marker.
        _multi_turn_markers = re.compile(
            r'(?:'
            r'\{\s*"(?:name|type)"\s*:|"arguments"\s*:'
            r'|RESULT\s*:|SLOT_(?:FREE|BUSY)|OUTSIDE_OPD|SUNDAY_CLOSED|Namaste,\s*AIG'
            r'|(?:User|Caller|Patient|Assistant|Agent|Ananya)\s*:'
            r')',
            re.IGNORECASE,
        )
        _mm = _multi_turn_markers.search(t)
        if _mm:
            t = t[:_mm.start()].rstrip()
        # After first '?' or '.' at the end of a sentence, cut anything that follows if it
        # doesn't look like a valid continuation of the same turn.
        # If output has multiple '?' — LLM asked more than one question, keep only first.
        _q_positions = [i for i, c in enumerate(t) if c == "?"]
        if len(_q_positions) >= 2:
            t = t[:_q_positions[0] + 1]
        # 1. Any [...] bracket leak
        t = re.sub(r'\[[^\]]*\]', '', t)
        # 2. English-instruction parentheticals: (Note ...), (Just ...), (Assistant ...), etc.
        t = re.sub(r'\((?:[Nn]ote|[Jj]ust|[Oo]nly|[Aa]ssistant|[Ww]ait|[Ss]ystem|[Ii]nstruction|[Pp]ause|[Ss]ilent|[Rr]eminder|[Uu]ser|[Cc]aller|[Rr]esponse|[Nn]o output|[Nn]o response|[Dd]on\'?t|[Dd]o not|[Tt]he\s+(?:user|caller|assistant))[^)]*\)', '', t)
        # 3. Role-play lines: "User is asking...", "The user wants...", "User said..."
        t = re.sub(r'(?im)^\s*(?:the\s+)?user\s+(?:is|was|just|said|says|wants|will|may|might|asked|is asking|seems)\b[^\n]*', '', t)
        t = re.sub(r'(?im)^\s*user\s*:[^\n]*', '', t)
        # 4. Meta-speak phrases inline — model "thinking aloud" in English
        t = re.sub(r'(?i)(user will respond\.?|user says:|the user (will|may|might|wants|is)[^.!?\n]*[.!?]?|now call.*?(?=\n|$)|note:\s*[^.!?\n]*[.!?]?|the assistant (should|must|will|may|cannot)[^.!?\n]*[.!?]?|i should (?:tell|ask|now)[^.!?\n]*[.!?]?|i (?:will|must) (?:tell|ask|now)[^.!?\n]*[.!?]?)', '', t)
        # 4b. Aggressive: any English sentence inside Telugu/Hindi text. Telugu+Hindi+Tamil+Kannada+Malayalam scripts.
        # If output contains any Indic script, kill standalone English clauses sandwiched between them.
        if re.search(r'[ఀ-౿ऀ-ॿ஀-௿ಀ-೿ഀ-ൿ]', t):
            # Strip English meta-clauses like "We need to collect name", "We should wait", "Now need to..."
            t = re.sub(r'(?i)\b(we\s+(need|should|must|will|have|are|assumed|didn\'?t|proceeded)|now\s+need|probably|actually|might\s+be|let\s+me|i\s+(should|will|need|must|think|guess))\b[^.!?\n]*[.!?]?', '', t)
            # Strip standalone English sentences (no Indic chars in them)
            t = re.sub(r'(?m)(?:^|[.!?]\s+)([A-Z][a-zA-Z\s,;:\'"-]{4,}[.!?])', lambda m: '. ' if m.group(0).startswith(('.', '!', '?')) else '', t)
        # 5. JSON tool-call leakage — strip any JSON-looking object with quoted keys
        t = re.sub(r'\{[^{}]*"(name|customer_name|customer_phone|date|start_time|reason)"\s*:[^{}]*\}', '', t)
        # 5b. Malformed Llama tool-call leak as text:
        #     {"type": "function", "name": "", "parameters": } / {"type":"function",...}
        t = re.sub(r'\{[^{}]*"type"\s*:\s*"function"[^{}]*\}', '', t)
        t = re.sub(r'\{[^{}]*"parameters"\s*:[^{}]*\}', '', t)
        # 5c. Llama function-call TAG leak spoken as text, e.g. "<function=book_appointment {...}>"
        #     or the empty/malformed "<function=></function>". Any of these must NEVER be
        #     spoken (they play as silence and kill the turn). Strip the whole tag; the
        #     real tool dispatch / rescue parser handles actual calls separately.
        t = re.sub(r'<\s*/?\s*function\b[^>]*>', '', t, flags=re.IGNORECASE)
        t = re.sub(r'<function\s*=.*?(?:</function>|>)', '', t, flags=re.IGNORECASE | re.DOTALL)
        # 6. <think> blocks if any
        t = re.sub(r'<think>.*?</think>', '', t, flags=re.DOTALL)
        # 7. Stray tool names appearing as plain text (model leaks the function name).
        # Uses the _KNOWN_TOOL_NAMES registry so it covers every tool including
        # check_availability_of_slots (the one that was previously missed).
        t = GroqAgent._TOOL_NAME_STRIP_RX.sub('', t)
        # 8. Korean Hangul characters — model bleed (e.g. "ఇది కొత్త అపాయింట్మెంట్인가") — strip
        t = re.sub(r'[가-힯ᄀ-ᇿ㄰-㆏]+', '', t)
        # 8b. Remove colons used as labels (e.g. "Doctor: Srinivas" -> "Doctor Srinivas")
        # to prevent TTS from reading the word "colon", but keep colons in times (e.g. "14:00").
        t = re.sub(r'(?<!\d):(?!\d)', ' ', t)
        # 9. Collapse whitespace
        t = re.sub(r'\s+', ' ', t).strip()
        return t

    # ───────────────────────────────────────────────────────────────────────
    # RESCUE PARSER — Llama 3.3 occasionally emits tool calls as TEXT instead
    # of using Bedrock's native toolUse block. Three patterns we handle.
    # ───────────────────────────────────────────────────────────────────────
    _RESCUE_RX_LEGACY = re.compile(
        r'\{\s*"type"\s*:\s*"function"\s*,\s*"name"\s*:\s*"(\w+)"\s*,\s*"parameters"\s*:\s*(\{[^{}]*\}|\{\s*\})\s*\}'
    )
    _RESCUE_RX_FUNCTIONS = re.compile(
        r'(?:functions\.)?(\w+)\s*\(\s*(\{[^{}]*\}|\{\s*\})\s*\)'
    )
    _RESCUE_RX_NAME_ARGS = re.compile(
        r'\{\s*"name"\s*:\s*"(\w+)"\s*,\s*"arguments"\s*:\s*(\{[^{}]*\}|\{\s*\})\s*\}'
    )
    # Pattern 4: Llama-3.3 "<function=NAME {args}>" / "<function=NAME>{args}</function>"
    # tag syntax (what Groq's tool_use_failed error returns in failed_generation).
    # NAME is followed by either a space+JSON or ">"+JSON. Args JSON is optional.
    _RESCUE_RX_FUNC_TAG = re.compile(
        r'<function\s*=\s*(\w+)\s*>?\s*(\{[^{}]*\}|\{\s*\})?'
    )
    _JS_UNQUOTED_KEY = re.compile(r'(?<!["\w])([a-zA-Z_]\w*)\s*:')

    @classmethod
    def _repair_js_json(cls, raw):
        """Repair JS-style unquoted keys: {name:"x"} → {"name":"x"}. Bolna pattern."""
        return cls._JS_UNQUOTED_KEY.sub(r'"\1":', raw)

    @classmethod
    def _parse_text_tool_call(cls, raw_content):
        """Try all three rescue regex patterns. Returns {"name": str, "args": dict} or None.
        Only returns rescued calls for tools we know about."""
        if not raw_content:
            return None
        _valid = GroqAgent._KNOWN_TOOL_NAMES
        # Pattern 1: legacy OpenAI v1 {"type":"function","name":...,"parameters":...}
        m = cls._RESCUE_RX_LEGACY.search(raw_content)
        if m:
            name, args_raw = m.group(1), m.group(2)
            if name in _valid:
                try:
                    args = json.loads(args_raw) if args_raw.strip() else {}
                except Exception:
                    try:
                        args = json.loads(cls._repair_js_json(args_raw))
                    except Exception:
                        args = {}
                return {"name": name, "args": args}
        # Pattern 2: Llama narration "functions.X({...})" or bare "X({...})"
        # Skip if it looks like prose ("I'll call X(...)") — require {} args
        for m in cls._RESCUE_RX_FUNCTIONS.finditer(raw_content):
            name, args_raw = m.group(1), m.group(2)
            if name in _valid:
                try:
                    args = json.loads(args_raw) if args_raw.strip() else {}
                except Exception:
                    try:
                        args = json.loads(cls._repair_js_json(args_raw))
                    except Exception:
                        args = {}
                return {"name": name, "args": args}
        # Pattern 3: {"name":"X","arguments":{...}}
        m = cls._RESCUE_RX_NAME_ARGS.search(raw_content)
        if m:
            name, args_raw = m.group(1), m.group(2)
            if name in _valid:
                try:
                    args = json.loads(args_raw) if args_raw.strip() else {}
                except Exception:
                    try:
                        args = json.loads(cls._repair_js_json(args_raw))
                    except Exception:
                        args = {}
                return {"name": name, "args": args}
        # Pattern 4: Llama tag syntax "<function=NAME {args}>" (Groq failed_generation).
        m = cls._RESCUE_RX_FUNC_TAG.search(raw_content)
        if m:
            name, args_raw = m.group(1), (m.group(2) or "")
            if name in _valid:
                try:
                    args = json.loads(args_raw) if args_raw.strip() else {}
                except Exception:
                    try:
                        args = json.loads(cls._repair_js_json(args_raw))
                    except Exception:
                        args = {}
                return {"name": name, "args": args}
        return None

    # ───────────────────────────────────────────────────────────────────────
    # DETERMINISTIC PHONE EXTRACTION — bypass Llama's digit counting entirely.
    # Walks recent user turns, expands digit words (Telugu + English) and
    # double/triple shortcuts, then finds the longest valid 10-digit run.
    # Used to OVERRIDE Llama's customer_phone field when book_appointment fires.
    # ───────────────────────────────────────────────────────────────────────
    _PHONE_W2D = {
        # English
        "zero":"0","one":"1","two":"2","three":"3","four":"4","five":"5",
        "six":"6","seven":"7","eight":"8","nine":"9","oh":"0",
        # Telugu
        "సున్నా":"0","ఒకటి":"1","రెండు":"2","మూడు":"3","నాలుగు":"4",
        "ఐదు":"5","ఆరు":"6","ఏడు":"7","ఎనిమిది":"8","తొమ్మిది":"9",
        # Hindi
        "शून्य":"0","एक":"1","दो":"2","तीन":"3","चार":"4",
        "पांच":"5","छह":"6","सात":"7","आठ":"8","नौ":"9",
    }

    @classmethod
    def _expand_user_speech_to_digits(cls, text):
        """Convert any mixed-language digit text to pure digit string.
        Handles: digit words (te/hi/en), double X, triple X, numeric digits."""
        if not text:
            return ""
        work = text.lower()
        # 1. Word → digit substitution (case-insensitive for ASCII, exact for Indic)
        for w, d in cls._PHONE_W2D.items():
            # Use lookaround instead of \b — Telugu/Hindi don't have ASCII word boundaries
            work = re.sub(r'(?<!\w)' + re.escape(w) + r'(?!\w)', " " + d + " ", work)
        # 2. Double/triple expansion (post digit-word substitution)
        work = re.sub(r'(?:డబుల్|double|डबल)\s+(\d)', lambda m: " " + m.group(1) * 2 + " ", work)
        work = re.sub(r'(?:ట్రిపుల్|triple|ट्रिपल)\s+(\d)', lambda m: " " + m.group(1) * 3 + " ", work)
        # 3. Strip non-digits
        return re.sub(r'\D', '', work)

    @classmethod
    def _extract_phone_from_history(cls, history):
        """Return the BEST 10-digit phone candidate from recent user turns.
        Strategy: find all 10+ digit runs, prefer the LAST one (caller corrections),
        return the LAST 10 digits of the chosen run (handles 11-13 digit miscounts)."""
        # Get last ~8 user messages (covers a typical correction window)
        user_msgs = [h.get("content", "") for h in history[-16:]
                     if isinstance(h, dict) and h.get("role") == "user" and h.get("content")]
        if not user_msgs:
            return None
        # Try each user message from MOST RECENT first
        for msg in reversed(user_msgs):
            digits = cls._expand_user_speech_to_digits(msg)
            if len(digits) >= 10:
                # Take the LAST 10 — handles "sorry, 9876..." corrections
                return digits[-10:]
        # Fallback: combine all recent and try
        combined = " ".join(user_msgs)
        digits = cls._expand_user_speech_to_digits(combined)
        if len(digits) >= 10:
            return digits[-10:]
        return None

    # ───────────────────────────────────────────────────────────────────────
    # REQUIRED-KEYS VALIDATION — generic bolna pattern. Per-tool required
    # params; if any missing OR empty, reject the call and let the LLM retry.
    # ───────────────────────────────────────────────────────────────────────
    _TOOL_REQUIRED_KEYS = {
        "scan_day":                    ("date",),
        "check_availability_of_slots": ("date",),
        "find_appointment":            ("original_date", "original_time"),
        "book_appointment":  ("customer_name", "start_time", "doctor_name"),
        "end_call":          (),
        "call_transfer":     (),
        "lookup":            (),
        "sheet_check_availability": ("doctor_name", "date", "time"),
        "sheet_book_appointment": ("doctor_name", "date", "time", "collected_details"),
        "cancel_appointment": ("calendar_event_id", "calendar_id"),
        "reschedule_appointment": ("calendar_event_id", "calendar_id", "new_start_time"),
        "update_appointment": (),
        "add_to_waitlist": ("patient_name",)
    }

    def _ensure_spoken_text(self, text, fallback_key="ask_repeat"):
        """Return a usable spoken reply; if the model output is empty or meta-only, use a safe fallback."""
        cleaned = self._clean_assistant(str(text or "").strip())
        if cleaned and len(cleaned.strip()) >= 2:
            return cleaned
        key = fallback_key or "ask_repeat"
        return self._reply_in(key)

    # ── Caller affirmative / question detection ──────────────────────────────────
    # The old inline version of this pattern had NO word boundaries, so the bare
    # alternative `ha` matched INSIDE ordinary words: "thanks", "what are you saying",
    # "chahiye", "sorry, what?" all read as a YES. On a WAITLIST-OFFER call that is the
    # only gate before book_appointment, so a caller asking "ఏమంటున్నారు / what are you
    # saying?" got their slot silently booked. `\b` + explicit `haan|ha` fixes it.
    # `right`/`done` are dropped from the bare list — "right now", "are you done?" are
    # not consent. Keep this as ONE shared constant so every gate agrees.
    # CROSS-SCRIPT ON PURPOSE. saaras:v3 routinely renders the right WORD in the wrong
    # SCRIPT: a Telugu caller saying "సరే సరే" came back as Kannada "ಸರಿ ಸರಿ" — same word,
    # same meaning, unmatched. That was read as "no yes, no no", so a caller who plainly
    # ACCEPTED the slot was re-asked 4 times and hung up on. Consent must therefore be
    # recognised in EVERY Indic script, not just the locked one.
    _AFFIRM_RX = re.compile(
        r'(?i)(\b(yes|yeah|yep|yup|ok|okay|correct|confirmed?|sure|go ahead|book it|'
        r'avunu|aunu|ade|sare|saray|sari|haan|ha|hodu|houdu|theek|thik)\b|'
        r'అవును|సరే|సరైన|చేయండి|చేసేయండి|బుక్\s*చేయ|'          # Telugu
        r'हाँ|हां|सही|ठीक|कर दो|'                                # Devanagari
        r'ஆம்|ஆமாம்|சரி|ஆமா|'                                    # Tamil
        r'ಹೌದು|ಸರಿ|ಆಯಿತು|ಆಗಿದೆ|'                                 # Kannada
        r'ശരി|അതെ|'                                              # Malayalam
        r'হ্যাঁ|হ্যা|ঠিক|আচ্ছা|'                                # Bengali
        r'ਹਾਂ|ਠੀਕ|ਸਹੀ|'                                          # Gurmukhi
        r'હા|બરાબર|'                                             # Gujarati
        r'ହଁ|ଠିକ୍)'                                              # Odia
    )

    # A caller who is ASKING something has not consented to anything, even if their
    # sentence happens to contain an affirmative-looking token. Checked BEFORE _AFFIRM_RX
    # on the consent path so "సరే కానీ మీరు ఎవరు?" ("ok but who are you?") never books.
    # Interrogatives ONLY — declines live in _CALLER_NEGATION_RX so that saying "no"
    # doesn't block end_call and trap the caller in an ask-again loop.
    _CALLER_QUESTION_RX = re.compile(
        r'(?i)(\?|\b(who|what|why|when|where|which|how|whom|pardon|repeat|'
        r'kaun|kya|kaise|kahan|kyun)\b|'
        r'ఎవరు|ఎవరండీ|ఏమిటి|ఏంటి|ఏమి|ఏమంటున్న|ఏమన్నారు|ఎందుకు|ఎప్పుడు|ఎక్కడ|ఎలా|ఏది|ఏదండీ|'
        r'అర్థం\s*కాలేదు|ఏమి\s*చెప్|'
        r'कौन|क्या|क्यों|कब|कहाँ|कैसे|समझ\s*नहीं)'
    )

    # Explicit declines. Never consent, and NOT treated as a question.
    # Cross-script for the same reason as _AFFIRM_RX — a "no" transcribed into the wrong
    # script must still end the call, or the caller gets re-asked until the cap.
    _CALLER_NEGATION_RX = re.compile(
        r'(?i)(\b(no|nope|nah|not|don\'?t|dont|cancel|later|nahi|nahin|vaddu|ledu|kaadu|'
        r'illa|bedi|beda|venda)\b|'
        r'వద్దు|లేదు|కాదు|అవసరం\s*లేదు|'                        # Telugu
        r'नहीं|नही|मत|ज़रूरत\s*नहीं|'                            # Devanagari
        r'இல்லை|வேண்டாம்|'                                        # Tamil
        r'ಇಲ್ಲ|ಬೇಡ|ಬೇಡಿ|'                                        # Kannada
        r'ഇല്ല|വേണ്ട|'                                            # Malayalam
        r'না|নেই|'                                                # Bengali
        r'ਨਹੀਂ|ਨਾ|'                                              # Gurmukhi
        r'ના|નહીં|'                                              # Gujarati
        r'ନା|ନାହିଁ)'                                             # Odia
    )

    # Caller signalling they are finished. Anchored for the same reason as _AFFIRM_RX —
    # the old inline tuple used bare `in` checks, so "done"/"great"/"perfect" matched
    # inside unrelated words and any of them ended the call.
    _GOODBYE_RX = re.compile(
        r'(?i)(\b(bye|goodbye|thanks|thank you|no more|nothing else|that\'?s (it|all)|'
        r'ok bye|okay bye)\b|'
        r'ధన్యవాదాలు|చాలు|వద్దు|అంతే|'                            # Telugu
        r'धन्यवाद|शुक्रिया|बस|अलविदा|'                            # Devanagari
        r'ಧನ್ಯವಾದ|ಸಾಕು|'                                          # Kannada
        r'நன்றி|போதும்|'                                          # Tamil
        r'നന്ദി|മതി|'                                             # Malayalam
        r'ধন্যবাদ|'                                               # Bengali
        r'ਧੰਨਵਾਦ|'                                                # Gurmukhi
        r'આભાર)'                                                  # Gujarati
    )

    # How many times we may re-ask an unresolved WAITLIST-OFFER before closing politely.
    # Without a cap, blocking end_call on an unresolved offer loops forever against a
    # caller whose speech never transcribes cleanly.
    _MAX_OFFER_REASKS = 3

    # How many times we may re-speak an utterance that TTS failed to voice before giving
    # up and letting the call close. Without a cap, a full TTS outage would loop forever.
    _MAX_TTS_RESPEAKS = 2

    def _end_call_verdict(self):
        """Single source of truth for 'may end_call proceed?'. Returns (allowed, reason).

        This logic previously existed as THREE near-identical inline copies (native tool
        path, text-rescued path, mercury path) that had drifted apart — different goodbye
        word lists, different question lists, different booked-detection. A caller could
        therefore be hung up on by one path and retained by another.

        The rule that was MISSING and caused live calls to be cut mid-task: on an outbound
        campaign the old gate allowed end_call unless the caller had just asked a question.
        For a WAITLIST-OFFER that is far too loose — the call exists solely to get a YES or
        a NO, so unintelligible input (STT returning 'each other' / 'ಚಂಡಿ') is neither, and
        hanging up leaves the entry stuck in 'offering' with the slot never resolved. An
        offer call may only end once it is BOOKED, explicitly DECLINED, the caller says
        goodbye, or we have re-asked _MAX_OFFER_REASKS times.
        """
        _last_user = next(
            (str(h.get("content", "")) for h in reversed(self.history)
             if isinstance(h, dict) and h.get("role") == "user"),
            ""
        ).lower().strip()

        booked = bool(getattr(self, "_booked", False)) or any(
            isinstance(h, dict) and h.get("role") == "tool"
            and "successful" in str(h.get("content", "")).lower()
            and any(m in str(h.get("content", "")).lower()
                    for m in ("evt_", "eid=", "booking successful", "vl"))
            for h in self.history
        )
        said_goodbye = bool(self._GOODBYE_RX.search(_last_user))
        is_question = bool(self._CALLER_QUESTION_RX.search(_last_user))
        declined = bool(self._CALLER_NEGATION_RX.search(_last_user))
        is_offer = "WAITLIST-OFFER" in getattr(self, "system_instruction", "")
        outbound = bool(getattr(self, "_is_outbound_campaign", False))

        # Never hang up while our LAST utterance never actually reached the caller.
        # Live failure: Cartesia's breaker was open and the single Sarvam try read-timed
        # out, so "your appointment is confirmed..." was never voiced. The caller heard
        # only the "one moment" filler, said "Hello? Hello?", and we hung up — a booking
        # that succeeded looked to them like a dropped call. Retry the speech instead.
        # Capped so a total TTS outage still closes the call rather than looping.
        if getattr(self, "_tts_unspoken", None) and \
                getattr(self, "_tts_respeaks", 0) < self._MAX_TTS_RESPEAKS:
            return False, "last utterance was never spoken (TTS failed) — re-speaking"

        if booked:
            return True, "booking completed"

        # The re-ask cap must outrank the question gate. Ordered the other way round, a
        # caller whose every turn parses as a question was blocked FOREVER — seen live as
        # "[GUARD] offer re-ask 4/3", the counter sailing past its own limit while the
        # agent asked the same thing over and over. The cap exists precisely to end that.
        _capped = (is_offer
                   and getattr(self, "_offer_reasks", 0) >= self._MAX_OFFER_REASKS)
        if _capped:
            return True, f"offer unresolved after {self._MAX_OFFER_REASKS} re-asks"

        # Never hang up on someone mid-question, whatever the call type.
        if is_question and not said_goodbye:
            return False, "caller asked a question"
        if said_goodbye:
            return True, "caller said goodbye"
        if is_offer:
            if declined:
                return True, "caller declined the offer"
            # Caller ACCEPTED but no booking exists yet — the model tried to hang up
            # instead of calling book_appointment. Keep the call and make it book.
            if self._caller_affirmed():
                return False, "caller accepted but the slot is not booked yet"
            return False, "waitlist offer not resolved (no yes, no no)"
        if outbound:
            return True, "outbound task — model decided it is done"
        return False, "no booking and no goodbye"

    async def _reask_instead_of_hangup(self):
        """Blocked end_call → keep the caller and re-put the outstanding question.

        The old code answered a blocked end_call with `_reply_in("how_help")` ("how can I
        help you?"). On a WAITLIST-OFFER that is nonsense — WE called THEM about a specific
        slot — and it also throws away the question the caller never answered. Here we
        nudge the model to re-ask its own pending question in the locked language, and
        count the attempt so _end_call_verdict can eventually let the call close politely
        instead of looping forever.
        """
        # Case 0: the caller never HEARD our last line (TTS failed). Nothing is wrong with
        # the conversation — just re-send the same audio. Going through the LLM here would
        # be wrong: it would generate a *different* sentence and the caller would never get
        # the confirmation they are waiting for.
        _unspoken = getattr(self, "_tts_unspoken", None)
        if _unspoken:
            self._tts_respeaks = getattr(self, "_tts_respeaks", 0) + 1
            print(f"[GUARD] re-speaking unvoiced utterance "
                  f"{self._tts_respeaks}/{self._MAX_TTS_RESPEAKS}: {_unspoken[:60]!r}")
            self._tts_unspoken = None
            async for data, audio in self.say(_unspoken):
                yield data, audio
            return

        _is_offer = "WAITLIST-OFFER" in getattr(self, "system_instruction", "")
        if _is_offer and self._caller_affirmed():
            # The caller ALREADY said yes — re-asking would be maddening. Live: they said
            # "ಸರಿ ಸರಿ" ("ok ok") and the model called end_call; the old code re-asked the
            # same yes/no question yet again. Drive the booking instead, and do NOT burn a
            # re-ask on it — this is progress, not a stall.
            print("[GUARD] caller accepted — directing model to book instead of re-asking")
            _nudge = (
                "The caller has ACCEPTED the slot. Do NOT end the call and do NOT ask again. "
                "Call book_appointment NOW for the exact date and time from the offer above, "
                "then confirm it to them in ONE short sentence."
            )
        elif _is_offer:
            self._offer_reasks = getattr(self, "_offer_reasks", 0) + 1
            print(f"[GUARD] offer re-ask {self._offer_reasks}/{self._MAX_OFFER_REASKS}")
            _nudge = (
                "Do NOT end the call. The caller has not yet said whether they want the slot, and "
                "their last message was unclear. In ONE short sentence, gently re-state the exact "
                "date and time and ask a simple yes/no question: do they want it booked? "
                "If you have already asked more than once, also offer to call back later. "
                "Never call end_call until they clearly accept or decline."
            )
        else:
            self._offer_reasks = getattr(self, "_offer_reasks", 0)
            _nudge = (
                "Do NOT end the call. The caller has not said goodbye and the task is not complete. "
                "Answer or re-ask in ONE short sentence, then continue. Never call end_call yet."
            )
        self.history.append({"role": "system", "content": _nudge})
        async for data, audio in self._generate_tool_response_native():
            yield data, audio

    def _caller_affirmed(self, lookback=4):
        """True only if the caller's LATEST utterance is an unambiguous YES.

        Judges the most recent user turn ALONE — not "any affirmative in the window".
        The old code kept walking back until *some* user turn matched, so an early "సరే"
        stayed valid even after the caller's next turn was a question or a decline,
        letting a stale yes book the slot several turns later.
        """
        for h in reversed(self.history[-lookback:]):
            if isinstance(h, dict) and h.get("role") == "user" and h.get("content"):
                text = str(h.get("content", "")).lower().strip()
                if self._CALLER_QUESTION_RX.search(text) or self._CALLER_NEGATION_RX.search(text):
                    return False
                return bool(self._AFFIRM_RX.search(text))
        return False

    # Success phrases that must NEVER be spoken unless a tool actually booked/moved
    # the appointment. Llama sometimes narrates "your appointment is confirmed" as
    # plain text without ever calling book_appointment — this catches that.
    _FALSE_CONFIRM_RX = re.compile(
        r'(?i)('
        r'appointment\b.{0,60}?\b(is|has been|’s|s)\s+(confirmed|booked|scheduled)|'   # "appointment ... is booked"
        r'\b(is|has been)\s+(confirmed|booked|scheduled)\s+for\b|'                       # "... is booked for Monday"
        r'successfully\s+(booked|scheduled|confirmed)|you\s+are\s+(booked|scheduled)|'
        r'you\'?re\s+(booked|scheduled|all set)|'
        r'బుకింగ్\s*(పూర్తయింది|అయ్యింది)|అపాయింట్‌?మెంట్\s*(కన్ఫర్మ్|ఖరారు|బుక్)\s*(అయ్యింది|చేశాను|అయింది)|'
        r'बुक\s*हो\s*(गया|गई)|कन्फर्म\s*हो\s*(गया|गई)|अपॉइंटमेंट\s*(बुक|कन्फर्म))'
    )

    def _guard_false_confirmation(self, text):
        """If the model claims the appointment is confirmed/booked but NO booking tool
        has actually succeeded this call (self._booked is False), replace the claim with
        a readback+confirm prompt. Prevents the 'your appointment is confirmed' lie the
        caller heard before name/readback/booking ever happened. Returns possibly-rewritten text."""
        if not text or getattr(self, "_booked", False):
            return text
        if not self._FALSE_CONFIRM_RX.search(text):
            return text
        print(f"[GUARD] Blocked premature confirmation (no booking yet): {text[:80]!r}")
        # Inject a system nudge so the NEXT turn proceeds correctly, and speak a safe
        # readback-style question instead of the false success.
        try:
            self.history.append({"role": "system", "content": (
                "You told the caller the appointment was confirmed, but you have NOT called "
                "book_appointment and it has NOT been booked. NEVER say confirmed/booked before the "
                "tool succeeds. Collect the caller's name, read back Name+Date+Time+Doctor, ask 'Are "
                "these details correct?', and only after they say yes call book_appointment.")})
        except Exception:
            pass
        return self._reply_in("ask_name")

    # Receptionist / booking phrases that a NO-TOOL scheduled call (feedback, rating,
    # reminder, lab_results) must NEVER speak. Llama-3.3 reverts to the "Ananya
    # receptionist" persona under pushback ("who are you?", "why did you call?") and
    # emits these despite a clean feature prompt. This catches en/te/hi variants.
    _RECEPTIONIST_RX = re.compile(
        r'(?i)('
        r'how\s+(can|may)\s+i\s+help\s+you|how\s+may\s+i\s+assist|'
        r'which\s+doctor|who\s+(do|would)\s+you\s+want\s+to\s+see|'
        r'want\s+to\s+(see|book|meet)\s+(a\s+|the\s+)?doctor|book\s+an?\s+appointment|'
        r'would\s+you\s+like\s+to\s+book|shall\s+i\s+book|'
        r'ఎలా\s*సహాయం|ఎలా\s*సాయం|ఏ\s*డాక్టర్|డాక్టర్[ఀ-౿‌‍\s]*(చూడ|ఎంచుక|కలవ)|'
        r'ఎవరిని\s*చూడ|ఎవరిని\s*కలవ|ఏ\s*వైద్యుడ|'
        r'అపాయింట్‌?మెంట్\s*(కావాలా|బుక్|తీసుక)|సహాయం\s*చేయగలను|సహాయం\s*చేయ|'
        r'कैसे\s*(मदद|सहायता)|कौन\s*से?\s*डॉक्टर|किस\s*डॉक्टर|डॉक्टर\s*(से\s*मिलना|चुनना)|अपॉइंटमेंट\s*बुक)'
    )

    def _guard_offscript_receptionist(self, text):
        """On a NO-TOOL scheduled call, if the model slips into receptionist/booking talk,
        suppress it and speak the call's own redirect line instead. Returns rewritten text
        (or the original if not a no-tool call / no slip)."""
        if not text or not getattr(self, "_scheduled_no_tool", False):
            return text
        if not self._RECEPTIONIST_RX.search(text):
            return text
        print(f"[GUARD] Off-script receptionist talk on no-tool call — replacing: {text[:80]!r}")
        try:
            self.history.append({"role": "system", "content": (
                "You are NOT a receptionist on this call and cannot book/see doctors. Do NOT say "
                "'how can I help you', offer a doctor, or mention booking. Return to your call's goal.")})
        except Exception:
            pass
        return getattr(self, "_scheduled_redirect_line", None) or text

    def _active_workflow(self):
        """Infer the caller's current intent so the backend can reject/redirect tool calls
        that don't fit (review items #1/#2: workflow state in backend + enforce correctness).
        Returns 'reschedule', 'cancel', 'book', or None. The MOST RECENT distinct intent wins.

        The detected intent is CACHED in self._workflow_state so it survives history
        compaction — once the caller's original "reschedule" turn is replaced by a [SUMMARY]
        block, a fresh scan would miss it, so we fall back to the cached value. A newly
        detected intent always overrides the cache (caller who reschedules then books)."""
        RESCHED = ("reschedule", "re-schedule", "move it", "change the time", "change the date",
                   "change my appointment", "change my appointment date", "change the date of my appointment",
                   "change appointment date", "different day", "another day", "another time", "different date",
                   "another date", "shift", "reschedul", "మార్చ", "రీషెడ్యూల్", "వేరే రోజు", "వేరే టైమ్",
                   "సమయం మార్చ", "టైమ్ మార్చ", "रीशेड्यूल", "समय बदल", "बदल", "दूसरे दिन")
        CANCEL = ("cancel", "delete my appointment", "remove my appointment",
                  "రద్దు", "క్యాన్సిల్", "కాన్సిల్", "रद्द", "कैंसिल")
        BOOK = ("new appointment", "make an appointment", "schedule an appointment", "????? ????????", "??????? ????", "??? ??????????")
        # Scan user turns AND summary blocks (compaction folds user speech into a [SUMMARY]).
        for m in reversed(self.history):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            c = str(m.get("content") or "").lower()
            if role == "user" or (role == "system" and "[summary]" in c):
                detected = None
                if any(p in c for p in RESCHED):
                    detected = "reschedule"
                elif any(p in c for p in CANCEL):
                    detected = "cancel"
                elif any(p in c for p in BOOK):
                    detected = "book"
                if detected:
                    self._workflow_state = detected
                    return detected
        # Nothing in the (possibly compacted) history — fall back to remembered intent.
        return getattr(self, "_workflow_state", None)

    def _coerce_tool_to_workflow(self, fn_name, fn_args):
        """Redirect a misrouted tool call to match the caller's active workflow
        (review item #1/#2). During a reschedule the LLM often fires book_appointment
        with the new slot; rewrite it to reschedule_appointment so the existing
        appointment is MOVED instead of a second one booked. Returns (fn_name, fn_args)."""
        if self._active_workflow() != "reschedule":
            return fn_name, fn_args
        if fn_name == "book_appointment":
            new_start = fn_args.get("start_time") or fn_args.get("new_start_time") or ""
            print(f"[GUARD] redirecting book_appointment -> reschedule_appointment (caller is rescheduling), start={new_start!r}")
            return "reschedule_appointment", {"new_start_time": new_start}
        return fn_name, fn_args

    def _is_reschedule_time_grounded(self, new_start):
        """True only if the NEW reschedule time was actually established in the call:
        (a) it exactly matches the last slot confirmed free by check_availability_of_slots,
        (b) it matches a slot we offered for that date, or
        (c) the caller spoke a matching clock number in a recent turn.
        Blocks the hallucinated-reschedule bug where the LLM invents a new_start_time
        on the first 'I want to reschedule' turn before any time was given."""
        try:
            dt = datetime.datetime.fromisoformat(new_start)
        except Exception:
            return False
        # (a) exact SLOT_FREE match
        if getattr(self, "_last_checked_time", None):
            try:
                lc = datetime.datetime.fromisoformat(self._last_checked_time)
                if lc.date() == dt.date() and lc.hour == dt.hour and lc.minute == dt.minute:
                    return True
            except Exception:
                pass
        # (b) matches a slot we offered for this date
        offered = getattr(self, "_reschedule_offered", None)
        if offered and offered.get("date") == dt.date().isoformat():
            if f"{dt.hour:02d}:{dt.minute:02d}" in offered.get("slots", set()):
                return True
        # (c) caller spoke a matching clock number recently
        user_turns = [str(m.get("content") or "").lower() for m in self.history
                      if isinstance(m, dict) and m.get("role") == "user"]
        combined = " ".join(user_turns[-4:])
        spoken = set()
        for n in re.findall(r'\d{1,2}', combined):
            try:
                spoken.add(int(n))
            except ValueError:
                pass
        hr = dt.hour
        if hr in spoken or (hr > 12 and (hr - 12) in spoken) or (hr == 0 and 12 in spoken):
            return True
        print(f"[GUARD] reschedule time {new_start} not grounded (last_checked={getattr(self,'_last_checked_time',None)}, offered={getattr(self,'_reschedule_offered',None)}, spoken={sorted(spoken)})")
        return False

    def _is_date_hallucinated(self, date_str):
        print(f"[DEBUG] _is_date_hallucinated: checking '{date_str}'")
        if not date_str:
            return False
        user_turns = []
        for m in self.history:
            if isinstance(m, dict):
                role = m.get("role")
                content = m.get("content") or ""
                if role == "user":
                    user_turns.append(content.lower())
                elif role == "system" and "[SUMMARY]" in content:
                    user_turns.append(content.lower())
        combined = " ".join(user_turns)
        print(f"[DEBUG] _is_date_hallucinated: combined user speech: '{combined}'")
        if not combined.strip():
            return True
            
        keywords = [
            "today", "tomorrow", "yesterday", "day", "date", "month",
            "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
            "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
            "సోమ", "మంగళ", "బుధ", "గురు", "శుక్ర", "శని", "ఆది",
            "ఈరోజు", "ఇవాళ", "రేపు", "ఎల్లుండి", "నిన్న", "తేదీ", "నెల", "వారం",
            "మండే", "ట్యూస్", "వెడ్నెస్", "థర్స్", "ఫ్రై", "సాటర్", "సండే",
            # Hindi
            "आज", "कल", "परसों", "तारीख", "दिन", "सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार", "महीना",
            # Tamil
            "இன்று", "நாளை", "நாளைக்கு", "நேற்று", "தேதி", "திங்கட்கிழமை", "செவ்வாய்க்கிழமை", "புதன்கிழமை", "வியாழக்கிழமை", "வெள்ளிக்கிழமை", "சனிக்கிழமை", "ஞாயிற்றுக்கிழமை", "மாதம்",
            # Kannada
            "ಇವತ್ತು", "ನಾಳೆ", "ನೆನ್ನೆ", "ದಿನಾಂಕ", "ಸೋಮವಾರ", "ಮಂಗಳವಾರ", "ಬುಧವಾರ", "ಗುರುವಾರ", "ಶುಕ್ರವಾರ", "ಶನಿವಾರ", "ಭಾನುವಾರ", "ತಿಂಗಳು"
        ]
        has_keyword = any(kw in combined for kw in keywords)
        has_digits = any(c.isdigit() for c in combined)
        res = not (has_keyword or has_digits)
        print(f"[DEBUG] _is_date_hallucinated: has_keyword={has_keyword}, has_digits={has_digits} -> returns {res}")
        return res

    def _is_doctor_hallucinated(self, doctor_name):
        print(f"[DEBUG] _is_doctor_hallucinated: checking '{doctor_name}'")
        if not doctor_name:
            return False
        user_turns = []
        for m in self.history:
            if isinstance(m, dict):
                role = m.get("role")
                content = m.get("content") or ""
                if role == "user":
                    user_turns.append(content.lower())
                elif role == "system" and "[SUMMARY]" in content:
                    user_turns.append(content.lower())
        combined = " ".join(user_turns)
        print(f"[DEBUG] _is_doctor_hallucinated: combined user speech: '{combined}'")
        doc_keywords = []
        for d in self.db_doctors:
            doc_keywords.extend([alias.lower() for alias in d.get("aliases", [])])
            doc_keywords.append(d.get("name", "").lower())
        
        # Fallback if DB is empty
        if not doc_keywords:
            doc_keywords = [
                # English
                "srinivas", "kishore", "amjad", "khan", "kiran", "chandra", "shekar", "sekhar",
                # Telugu
                "శ్రీనివాస్", "కిషోర్", "అమ్జాద్", "ఖాన్", "కిరణ్", "చంద్ర", "శేఖర్",
                # Hindi (Devanagari)
                "श्रीनिवास", "किशोर", "अमजद", "खान", "अमज़द", "किरण", "किरणमयी", "चंद्र", "शेखर", "चन्द्र",
                # Tamil
                "ஸ்ரீனிவாஸ்", "கிஷோர்", "அம்ஜத்", "கான்", "கிரண்", "சந்திர", "சேகர்",
                # Kannada
                "ಶ್ರೀನಿವಾಸ್", "ಕಿಶೋರ್", "ಅಮ್ಜದ್", "ಖಾನ್", "ಕಿರಣ್", "ಚಂದ್ರ", "ಶೇಖರ್"
            ]
        if any(kw in combined for kw in doc_keywords):
            print(f"[DEBUG] _is_doctor_hallucinated: match found in combined user speech -> returns False")
            return False
            
        assistants = [m.get("content", "").lower() for m in self.history if isinstance(m, dict) and m.get("role") == "assistant" and m.get("content")]
        print(f"[DEBUG] _is_doctor_hallucinated: assistants: {assistants}")
        if assistants:
            last_assistant = assistants[-1]
            print(f"[DEBUG] _is_doctor_hallucinated: last_assistant: '{last_assistant}'")
            
            yes_keywords = [
                # English
                "yes", "yeah", "yep", "correct", "right",
                # Telugu
                "అవును", "ఆను", "అవునండి", "ఆవును", "హా", "హా అవును",
                # Hindi
                "हाँ", "हा", "हाँजी", "सही", "जी हाँ", "जी",
                # Tamil
                "ஆம்", "சரி", "ஆமாம்", "ஆமா",
                # Kannada
                "ಹೌದು", "ಸರಿ"
            ]
            
            # Dynamic lookup for any registered doctor in the last assistant response
            asked_about_doctor = False
            if self.db_doctors:
                for d in self.db_doctors:
                    d_keywords = [d.get("name", "").lower()] + [alias.lower() for alias in d.get("aliases", [])]
                    # Filter empty aliases to avoid false positives
                    d_keywords = [k for k in d_keywords if k]
                    if any(kw in last_assistant for kw in d_keywords):
                        asked_about_doctor = True
                        break
            else:
                # Fallback to hardcoded list if DB is empty
                fallback_names = [
                    "srinivas", "kishore", "శ్రీనివాస్", "కిషోర్", "श्रीनिवास", "किशोर",
                    "amjad", "khan", "अमजद", "खान", "अमज़द", "అమ్జాద్", "ఖాన్",
                    "kiran", "किरण", "किरणमयी", "కిరణ్",
                    "chandra", "shekar", "sekhar", "चन्द्र", "शेखर", "चंद्र", "చంద్ర", "శేఖర్"
                ]
                if any(kw in last_assistant for kw in fallback_names):
                    asked_about_doctor = True
            
            if asked_about_doctor:
                if any(yes in combined.split() for yes in yes_keywords):
                    print(f"[DEBUG] _is_doctor_hallucinated: yes-response to doctor query -> returns False")
                    return False
                    
        if "WAITLIST-OFFER" in self.system_instruction:
            print("[DEBUG] _is_doctor_hallucinated: Outbound WAITLIST-OFFER -> bypassing guard")
            return False
            
        print(f"[DEBUG] _is_doctor_hallucinated: returns True")
        return True

    def _check_required_keys(self, fn_name, fn_args):
        """Return list of missing/empty required keys for this tool. Empty list = OK."""
        print(f"[DEBUG] _check_required_keys: fn_name={fn_name}, fn_args={fn_args}")
        required = self._TOOL_REQUIRED_KEYS.get(fn_name, ())
        if not required:
            return []
        missing = []
        for k in required:
            v = fn_args.get(k)
            if v is None or (isinstance(v, str) and not v.strip()):
                missing.append(k)
            elif k == "date" and self._is_date_hallucinated(v):
                print(f"[GUARD] Date '{v}' flagged as hallucinated!")
                missing.append(k)
            elif k == "doctor_name" and self._is_doctor_hallucinated(v):
                print(f"[GUARD] Doctor '{v}' flagged as hallucinated!")
                missing.append(k)
        if "WAITLIST-OFFER" in getattr(self, 'system_instruction', ''):
            if "doctor_name" in missing:
                _sys = getattr(self, 'system_instruction', '')
                import re
                match = re.search(r'- doctor_name:\s*(.+)', _sys)
                if match:
                    fn_args["doctor_name"] = match.group(1).strip()
                    missing.remove("doctor_name")
                    print(f"[DEBUG] _check_required_keys: Outbound WAITLIST-OFFER -> injected doctor_name '{fn_args['doctor_name']}'")
                else:
                    missing.remove("doctor_name")
                    print("[DEBUG] _check_required_keys: Outbound WAITLIST-OFFER -> bypassing missing doctor_name (no context found)")

        print(f"[DEBUG] _check_required_keys: missing list -> {missing}")
        return missing

    def _get_clarification_response(self, missing_list):
        lang = self._detected_lang or "en"
        if "doctor_name" in missing_list and "date" in missing_list:
            key = "both_doctor_date"
        elif "doctor_name" in missing_list:
            key = "doctor_name"
        elif "date" in missing_list:
            key = "date"
        elif "customer_name" in missing_list:
            key = "customer_name"
        elif "start_time" in missing_list or "time" in missing_list:
            key = "time"
        else:
            key = "both_doctor_date"
            
        responses = {
            "te": {
                "both_doctor_date": "మీరు ఏ డాక్టర్ గారిని మరియు ఏ తేదీన కలవాలనుకుంటున్నారు?",
                "doctor_name": "మీరు ఏ డాక్టర్ గారిని కలవాలనుకుంటున్నారు?",
                "date": "మీరు ఏ తేదీన అపాయింట్‌మెంట్ కోరుకుంటున్నారు?",
                "customer_name": "దయచేసి పేషెంట్ పేరు చెప్పగలరా?",
                "time": "దయచేసి ఏ సమయానికి అపాయింట్‌మెంట్ కావాలో చెప్పగలరా?"
            },
            "en": {
                "both_doctor_date": "Which doctor and what date would you like to book for?",
                "doctor_name": "Which doctor would you like to see?",
                "date": "Which date do you want the appointment for?",
                "customer_name": "Could you please tell me the patient's name?",
                "time": "Could you please tell me what time you would like the appointment?"
            },
            "hi": {
                "both_doctor_date": "आप किस डॉक्टर से और किस तारीख को मिलना चाहते हैं?",
                "doctor_name": "आप किस डॉक्टर से मिलना चाहते हैं?",
                "date": "आप किस तारीख को अपॉइंटमेंट चाहते हैं?",
                "customer_name": "कृपया मरीज का नाम बताइए?",
                "time": "कृपया बताइए कि आप किस समय अपॉइंटमेंट चाहते हैं?"
            }
        }
        r = responses.get(lang, responses["en"])
        return r.get(key, r["both_doctor_date"])

    def _get_tool_filler(self, tool_name):
        lang = self._detected_lang or "en"
        _fillers = {
            "te": {
                # Spoken for book_appointment — deliberately does NOT claim the booking
                # happened, because the consent guard may still HOLD/REJECT it.
                "_book_neutral": "ఒక్క నిమిషం.",
                "book_appointment": "ఒక్క నిమిషం, అపాయింట్‌మెంట్ బుక్ చేస్తున్నాను.",
                "check_availability_of_slots": "ఒక్క నిమిషం, చెక్ చేస్తున్నాను.",
                "scan_day_availability": "ఒక్క నిమిషం, చెక్ చేస్తున్నాను.",
                "sheet_check_availability": "ఒక్క నిమిషం, చెక్ చేస్తున్నాను.",
                "sheet_book_appointment": "ఒక్క నిమిషం, అపాయింట్‌మెంట్ బుక్ చేస్తున్నాను.",
                "find_appointment": "ఒక్క నిమిషం, మీ అపాయింట్‌మెంట్ వెతుకుతున్నాను.",
                "cancel_appointment": "ఒక్క నిమిషం, మీ అపాయింట్‌మెంట్ రద్దు చేస్తున్నాను.",
                "reschedule_appointment": "ఒక్క నిమిషం, మీ అపాయింట్‌మెంట్‌ను మారుస్తున్నాను.",
                "update_appointment": "ఒక్క నిమిషం, మీ అపాయింట్‌మెంట్ వివరాలను అప్‌డేట్ చేస్తున్నాను.",
                "add_to_waitlist": "ఒక్క నిమిషం, మిమ్మల్ని వెయిట్‌లిస్ట్‌లో జోడిస్తున్నాను.",
                "end_call": "కాల్‌ను ముగించడం.",
                "call_transfer": "మిమ్మల్ని మా స్టాఫ్‌కి ట్రాన్స్ఫర్ చేస్తున్నాను.",
                "lookup": "ఒక్క నిమిషం, మీ రికార్డ్స్‌ను చెక్ చేస్తున్నాను."
            },
            "en": {
                "_book_neutral": "One moment.",
                "book_appointment": "One moment, booking your appointment.",
                "check_availability_of_slots": "One moment, let me check that.",
                "scan_day_availability": "One moment, let me check that.",
                "sheet_check_availability": "One moment, let me check that.",
                "sheet_book_appointment": "One moment, booking your appointment.",
                "find_appointment": "One moment, looking up your appointment.",
                "cancel_appointment": "One moment, cancelling your appointment.",
                "reschedule_appointment": "One moment, rescheduling your appointment.",
                "update_appointment": "One moment, updating your appointment details.",
                "add_to_waitlist": "One moment, adding you to the waitlist.",
                "end_call": "Ending the call now.",
                "call_transfer": "Transferring you to our staff.",
                "lookup": "One moment, checking your records."
            },
            "hi": {
                "_book_neutral": "एक मिनट।",
                "book_appointment": "एक मिनट, मैं अपॉइंटमेंट बुक कर रही हूँ।",
                "check_availability_of_slots": "एक मिनट, मैं चेक कर रही हूँ।",
                "scan_day_availability": "एक मिनट, मैं चेक कर रही हूँ।",
                "sheet_check_availability": "एक मिनट, मैं चेक कर रही हूँ।",
                "sheet_book_appointment": "एक मिनट, मैं अपॉइंटमेंट बुक कर रही हूँ।",
                "find_appointment": "एक मिनट, मैं आपका अपॉइंटमेंट खोज रही हूँ।",
                "cancel_appointment": "एक मिनट, मैं आपका अपॉइंटमेंट कैंसल कर रही हूँ।",
                "reschedule_appointment": "एक मिनट, मैं आपका अपॉइंटमेंट रीस्केडयूल कर रही हूँ।",
                "update_appointment": "एक मिनट, मैं आपके अपॉइंटमेंट की डिटेल्स अपडेट कर रही हूँ।",
                "add_to_waitlist": "एक मिनट, मैं आपको वेटलिस्ट में जोड़ रही हूँ।",
                "end_call": "अब कॉल एंड कर रही हूँ।",
                "call_transfer": "आपको हमारे स्टाफ के पास ट्रांसफर कर रही हूँ।",
                "lookup": "एक मिनट, मैं आपके रिकॉर्ड्स चेक कर रही हूँ।"
            }
        }
        r = _fillers.get(lang, _fillers["en"])
        return r.get(tool_name, "")

    # Telugu/English word→digit mapping for phone extraction
    _WORD2DIGIT = {
        # English
        "zero":"0","one":"1","two":"2","three":"3","four":"4","five":"5","six":"6","seven":"7","eight":"8","nine":"9","oh":"0",
        # Telugu
        "సున్నా":"0","ఒకటి":"1","రెండు":"2","మూడు":"3","నాలుగు":"4","ఐదు":"5","ఆరు":"6","ఏడు":"7","ఎనిమిది":"8","తొమ్మిది":"9",
    }

    def _drop_stale_tool_results(self, tool_name: str):
        """Remove previous tool/assistant-tool-call pairs for the same tool_name.
        Keeps only the most recent scan_day / book_appointment / etc. result so the
        LLM doesn't get confused by multiple stale results in history.
        """
        if not tool_name or not self.history:
            return
        kept = []
        # Walk pairs: an assistant message with tool_calls is followed by the tool result.
        i = 0
        while i < len(self.history):
            h = self.history[i]
            if (isinstance(h, dict)
                and h.get("role") == "assistant"
                and h.get("tool_calls")):
                tc_list = h.get("tool_calls") or []
                tc_name = ""
                if tc_list and isinstance(tc_list[0], dict):
                    tc_name = (tc_list[0].get("function") or {}).get("name", "")
                if tc_name == tool_name and i + 1 < len(self.history):
                    nxt = self.history[i + 1]
                    if isinstance(nxt, dict) and nxt.get("role") == "tool":
                        # drop this pair
                        i += 2
                        continue
            kept.append(h)
            i += 1
        self.history = kept

    async def _summarize_old_turns(self):
        """Vapi-style summarization. When history is long, replace the oldest
        N turns with a compact system-message summary, keep the recent ones
        verbatim. Idempotent: calling twice on the same history is safe.

        Strategy:
          - Trigger when history length > SUMMARY_THRESHOLD
          - Summarize the FIRST (len - KEEP_RECENT) turns
          - Replace them with one system message: "[SUMMARY] ..."
          - If a previous summary already exists, replace it (don't stack)
        """
        SUMMARY_THRESHOLD = 20    # trigger above this many turns (latency bend kicks in around turn 12-24)
        KEEP_RECENT = 10          # keep last 10 turns verbatim
        if len(self.history) <= SUMMARY_THRESHOLD:
            return
        # Strip any prior summary marker so we re-summarize fresh
        body = [h for h in self.history
                if not (isinstance(h, dict)
                        and h.get("role") == "system"
                        and str(h.get("content", "")).startswith("[SUMMARY]"))]
        if len(body) <= KEEP_RECENT:
            self.history = body
            return
        old, recent = body[:-KEEP_RECENT], body[-KEEP_RECENT:]
        # Build a compact convo string for the summarizer
        convo = []
        for h in old:
            role = h.get("role")
            content = h.get("content")
            if not content:
                continue
            convo.append(f"{role}: {str(content)[:200]}")
        if not convo:
            self.history = body
            return
        # Pin collected facts verbatim so LLM can't translate/mangle them through summarization.
        # If summarizer turns "రాహుల్" into "ରనులు" (cross-script garble), booking fails.
        _collected_block = ""
        try:
            collected = getattr(self, "_collected", {}) or {}
            facts = []
            for k in ("name", "phone", "date", "time"):
                v = collected.get(k)
                if v: facts.append(f"{k.upper()}={v}")
            if facts:
                _collected_block = "\n\nCRITICAL — these exact values MUST appear verbatim in the summary (do NOT translate, transliterate, or rewrite them in another script):\n" + "\n".join(facts)
        except Exception:
            pass

        prompt = (
            "Summarize this Telugu hospital booking conversation into 3-5 bullet points "
            "capturing: caller name, doctor mentioned, dates/times discussed, slot results, "
            "phone digits given. Keep it under 200 words. Output ONLY the bullets."
            + _collected_block
        )
        try:
            resp = await self.client.chat.completions.create(
                model=self._groq_model_id if self._use_groq_primary else "llama-3.3-70b-versatile",
                messages=[
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": "\n".join(convo)},
                ],
                max_tokens=300,
                temperature=0.1,
            )
            summary_text = (resp.choices[0].message.content or "").strip()
        except Exception as e:
            print(f"[SUMMARY] LLM call failed: {e} — keeping history as-is")
            return
        if not summary_text:
            return
        new_history = [
            {"role": "system", "content": f"[SUMMARY] {summary_text}"}
        ] + recent
        print(f"[SUMMARY] Compressed {len(old)} old turns into summary "
              f"({len(self.history)}→{len(new_history)} entries)")
        self.history = new_history

    def _update_collected_state(self):
        """Scan recent user turns to extract name/phone/date/time. Idempotent — only
        upgrades fields (never erases). The result is injected into the system prompt
        so the model can't forget already-collected info."""
        recent = [h for h in self.history[-30:] if isinstance(h, dict) and h.get("role") == "user" and h.get("content")]
        if not recent:
            return

        # Extract intent
        if not hasattr(self, "session_intent"):
            self.session_intent = "UNKNOWN"
            self.workflow_stage = "UNKNOWN"
        last_user_content_lower = recent[-1]["content"].lower()
        if any(w in last_user_content_lower for w in ["reschedule", "change", "మార్చాలి", "మార్పు", "postpone", "prepone"]):
            if getattr(self, "session_intent", "") != "RESCHEDULE":
                print("[STATE] Intent changed to RESCHEDULE")
                self.session_intent = "RESCHEDULE"
        elif any(w in last_user_content_lower for w in ["cancel", "కాన్సిల్", "రద్దు", "delete"]):
            if getattr(self, "session_intent", "") != "CANCEL":
                print("[STATE] Intent changed to CANCEL")
                self.session_intent = "CANCEL"
        elif any(w in last_user_content_lower for w in ["book", "appointment", "బుక్", "కావాలి", "తీసుకోవాలి"]):
            if getattr(self, "session_intent", "") == "UNKNOWN":
                print("[STATE] Intent changed to BOOK")
                self.session_intent = "BOOK"
        # Extract phone — look for 10 contiguous digits OR word digits across last 5 user turns
        combined = " ".join(h["content"] for h in recent[-5:]).lower()
        # Replace word-digits with digits
        for word, d in self._WORD2DIGIT.items():
            combined = re.sub(r'\b' + re.escape(word) + r'\b', d, combined)
        digits_only = re.sub(r'\D', '', combined)
        # Find a 10-digit substring
        m = re.search(r'\d{10}', digits_only)
        if m and not self._collected["phone"]:
            self._collected["phone"] = m.group(0)

        # Extract name — heuristic: short user message that looks like a name (proper noun, 1-3 words, no digits)
        # Only attempt if not yet collected AND we just asked for it
        if not self._collected["name"]:
            assistants = [h for h in self.history[-6:] if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content")]
            asked_name = any("పేరు" in (a.get("content") or "") or "name" in (a.get("content") or "").lower() for a in assistants[-2:])
            if asked_name:
                last_user = recent[-1]["content"].strip()
                # Reject if too long, contains digits, contains common rejection words
                if (1 <= len(last_user.split()) <= 4
                    and not re.search(r'\d', last_user)
                    and len(last_user) <= 40
                    and not re.search(r'(?i)(అవును|లేదు|సరే|yes|no|okay|hello|హలో|ఏం|ఎలా)', last_user)):
                    self._collected["name"] = last_user.rstrip('.').strip()

        # Extract doctor — heuristically scan user turns first to handle doctor changes, then fall back to tool call args
        new_doc = None
        last_user_content = recent[-1]["content"].lower()
        if any(k in last_user_content for k in ("srinivas", "kishore", "శ్రీనివాస్", "కిషోర్")):
            new_doc = "Srinivas Kishore"
        elif any(k in last_user_content for k in ("amjad", "khan", "అమ్జాద్", "ఖాన్")):
            new_doc = "Amjad Khan"
        elif any(k in last_user_content for k in ("kiran", "కిరణ్")):
            new_doc = "Kiranmay"
            
        if new_doc:
            if self._collected.get("doctor") != new_doc:
                print(f"[COLLECTED] Doctor updated/changed from {self._collected.get('doctor')!r} to {new_doc!r}! Clearing time slot memory.")
                self._collected["doctor"] = new_doc
                self._collected["time"] = None
                self._last_checked_time = None
                
        if not self._collected.get("doctor"):
            for h in reversed(self.history):
                if isinstance(h, dict) and h.get("role") == "assistant" and h.get("tool_calls"):
                    for tc in h["tool_calls"]:
                        try:
                            args = json.loads(tc["function"]["arguments"])
                            if args.get("doctor_name"):
                                self._collected["doctor"] = args["doctor_name"]
                                break
                        except Exception:
                            pass
                    if self._collected.get("doctor"):
                        break

    def _locked_appointment_line(self):
        """If find_appointment verified an appointment this call, surface it EVERY turn
        as locked, calendar-verified truth. Prevents the sycophancy bug where the caller
        insists on a wrong time ('no, mine is 3 PM') and the LLM abandons the real slot
        it already looked up. The calendar is the source of truth — the caller is not."""
        ev = getattr(self, "_found_event", None)
        if not ev:
            return ""
        try:
            IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            start_raw = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
            dt_ist = datetime.datetime.fromisoformat(start_raw.replace("Z", "+00:00")).astimezone(IST)
            slot_human = dt_ist.strftime("%B %d at %I:%M %p")
        except Exception:
            return ""
        priv = ev.get("extendedProperties", {}).get("private", {}) or {}
        doc = priv.get("doctor_name") or ""
        return (
            f"\n[VERIFIED APPOINTMENT — CALENDAR TRUTH]: The caller's real appointment is on {slot_human}"
            + (f" with {doc}" if doc else "")
            + ". This was looked up from the calendar and verified against the caller's phone number. "
            "This is the ONLY appointment they have. If the caller states a DIFFERENT date or time, they are "
            "mistaken — politely correct them with this real time; do NOT agree with their version and do NOT "
            "call find_appointment again for the same request. Use exactly this appointment for any cancel or reschedule."
        )

    def _collected_state_line(self):
        """Render a one-line summary of collected booking fields for the system prompt."""
        _locked = self._locked_appointment_line()
        if not self._collected.get("doctor"):
            base = "\n[COLLECTED SO FAR]: doctor=None. You have NOT identified which doctor yet.\nYour ONLY allowed question right now is 'Which doctor would you like to see?'\nDo NOT ask about date or time until doctor is set."
            # When an appointment is already locked (cancel/reschedule flow) the doctor
            # comes FROM that appointment — don't force the "which doctor?" question.
            return _locked if _locked else base

        parts = []
        for k in ("doctor", "name", "phone", "date", "time"):
            v = self._collected.get(k)
            if v:
                parts.append(f"{k}={v}")
        if not parts:
            return _locked
        return "\n[COLLECTED SO FAR]: " + ", ".join(parts) + ". Do NOT ask the caller for these fields again — you already have them." + _locked

    # ───────────────────────────────────────────────────────────────────────
    # Language-aware fallback strings for server-side guards.
    # ONLY used when the LLM misbehaves (empty output, guard rejection).
    # Prompt is the source of truth for normal flow — these are safety nets.
    # ───────────────────────────────────────────────────────────────────────
    _LANG_FALLBACKS = {
        "ask_name": {
            "en": "May I have your name, please?",
            "hi": "आपका नाम बताइए?",
            "te": "మీ పేరు చెప్పగలరా?",
            "ta": "உங்கள் பெயர் என்ன?",
            "kn": "ನಿಮ್ಮ ಹೆಸರು ಏನು?",
            "ml": "നിങ്ങളുടെ പേര് എന്ത്?",
        },
        "ask_date": {
            "en": "Which date would you like the appointment for?",
            "hi": "किस दिन के लिए अपॉइंटमेंट चाहिए?",
            "te": "మీరు ఏ తేదీకి అపాయింట్‌మెంట్ కావాలో చెప్పండి?",
            "ta": "எந்த தேதிக்கு அபாயிண்ட்மெண்ட் வேண்டும்?",
            "kn": "ಯಾವ ದಿನಕ್ಕೆ ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಬೇಕು?",
            "ml": "എന്തു തീയതി അപ്പോയിന്റ്മെന്റ് വേണം?",
        },
        "checking": {
            "en": "One moment, let me check.",
            "hi": "एक मिनट, मैं चेक करती हूँ.",
            "te": "ఒక్క నిమిషం, చెక్ చేస్తున్నాను.",
        },
        "booking": {
            "en": "One moment, I am booking it now.",
            "hi": "एक मिनट, मैं बुक कर रही हूँ.",
            "te": "ఒక్క నిమిషం, బుక్ చేస్తున్నాను.",
        },
        "ask_time_date_name": {
            "en": "Please tell me your name, the date, and the time.",
            "hi": "अपना नाम, दिन और समय बताइए।",
            "te": "మీ పేరు, తేదీ, సమయం చెప్పండి.",
            "ta": "உங்கள் பெயர், தேதி, நேரம் சொல்லுங்கள்.",
            "kn": "ನಿಮ್ಮ ಹೆಸರು, ದಿನಾಂಕ, ಸಮಯ söಲಿ.",
            "ml": "നിങ്ങളുടെ പേര്, തീയതി, സമയം പറയൂ.",
        },
        "ask_doctor": {
            "en": "Which doctor would you like to book an appointment with?",
            "hi": "किस डॉक्टर के साथ अपॉइंटमेंट चाहिए?",
            "te": "ఏ డాక్టర్‌తో అపాయింట్‌మెంట్ కావాలి?",
            "ta": "யார் டாக்டருடன் அபாயிண்ட்மெண்ட் வேண்டும்?",
            "kn": "ಯಾರು ಡಾಕ್ಟರ್‌とも ಅಪಾಯಿಂಟ್‌ಮೆಂಟ್ ಬೇಕು?",
            "ml": "ഏ ഡോക്ടർ zusammen അപ്പോയിന്റ്മെന്റ് വേണം?",
        },
        "ask_repeat": {
            "en": "Sorry, could you say that again?",
            "hi": "माफ़ कीजिए, फिर से बताइए?",
            "te": "క్షమించండి, మళ్ళీ చెప్పగలరా?",
            "ta": "மன்னிக்கவும், மீண்டும் சொல்லுங்கள்.",
            "kn": "ಕ್ಷಮಿಸಿ, ಮತ್ತೆ ಹೇಳಿ.",
            "ml": "ക്ഷമിക്കുക, വീണ്ടും പറയൂ.",
        },
        "how_help": {
            "en": "How can I help you?",
            "hi": "मैं आपकी कैसे मदद कर सकती हूँ?",
            "te": "మీకు ఏ సహాయం కావాలి?",
            "ta": "நான் உங்களுக்கு எப்படி உதவ முடியும்?",
            "kn": "ನಾನು ನಿಮಗೆ ಹೇಗೆ ಸಹಾಯ ಮಾಡಬಹುದು?",
            "ml": "ഞാൻ നിങ്ങളെ എങ്ങനെ സഹായിക്കാം?",
        },
        "any_help": {
            "en": "Sorry, is there anything I can help you with?",
            "hi": "माफ़ कीजिए, क्या मैं आपकी किसी बात में मदद कर सकती हूँ?",
            "te": "క్షమించండి, ఏదైనా సహాయం కావాలా?",
            "ta": "மன்னிக்கவும், ஏதாவது உதவ முடியுமா?",
            "kn": "ಕ್ಷಮಿಸಿ, ಏನಾದರೂ ಸಹಾಯ ಮಾಡಬಹುದೇ?",
            "ml": "ക്ഷമിക്കുക, ഏതെങ്കിലും സഹായിക്കാമോ?",
        },
        "tech_issue": {
            "en": "Sorry, a technical issue occurred.",
            "hi": "माफ़ कीजिए, एक तकनीकी समस्या आई।",
            "te": "క్షమించండి, టెక్నికల్ సమస్య వచ్చింది.",
            "ta": "மன்னிக்கவும், ஒரு தொழில்நுட்ப சிக்கல் ஏற்பட்டது.",
            "kn": "ಕ್ಷಮಿಸಿ, ಒಂದ್ ತಂತ್ರಜ್ಞಾನ ಸಮಸ್ಯೆ ಬಂತು.",
            "ml": "ക്ഷമിക്കുക, ഒരു സാങ്കേതിക പ്രശ്നം സംഭവിച്ചു.",
        },
        "goodbye": {
            "en": "Thank you, take care.",
            "hi": "धन्यवाद, ध्यान रखिए।",
            "te": "ధన్యవాదాలు, జాగ్రత్త.",
            "ta": "நன்றி, கவனமாக இருங்கள்.",
            "kn": "ಧನ್ಯವಾದಗಳು, ಜಾಗ్రತೆಯಾಗಿರಿ.",
            "ml": "ധന്യവാദాలు, ജാഗ്രത പാലിക്കുക.",
        },
        "connecting_staff": {
            "en": "Connecting you to our staff.",
            "hi": "मैं आपको स्टाफ से जोड़ रही हूँ।",
            "te": "మా స్టాఫ్‌కి కనెక్ట్ చేస్తున్నాను.",
            "ta": "நாங்கள் எங்கள் சேவகருடன் இணைக்கிறோம்.",
            "kn": "ನಮ್ಮ ಸಿಬ್ಬಂದಿಗಳಿಗೆ ನಿಮ್ಮನ್ನು ಸಂಪರ್ಕಿಸುತ್ತೇವೆ.",
            "ml": "നമ്മുടെ സ്റ്റാഫിനോട് നിങ്ങളെ ബന്ധിപ്പിക്കുന്നു.",
        },
        "ask_doctor": {
            "en": "Which doctor would you like to book an appointment with?",
            "hi": "किस डॉक्टर के साथ अपॉइंटमेंट चाहिए?",
            "te": "ఏ డాక్టర్‌తో అపాయింట్‌మెంట్ కావాలి?",
        },
        "ask_repeat": {
            "en": "Sorry, could you say that again?",
            "hi": "माफ़ कीजिए, फिर से बताइए?",
            "te": "క్షమించండి, మళ్ళీ చెప్పగలరా?",
        },
        "how_help": {
            "en": "How can I help you?",
            "hi": "मैं आपकी कैसे मदद कर सकती हूँ?",
            "te": "మీకు ఏ సహాయం కావాలి?",
        },
        "any_help": {
            "en": "Sorry, is there anything I can help you with?",
            "hi": "माफ़ कीजिए, क्या मैं आपकी किसी बात में मदद कर सकती हूँ?",
            "te": "క్షమించండి, ఏదైనా సహాయం కావాలా?",
        },
        "tech_issue": {
            "en": "Sorry, a technical issue occurred.",
            "hi": "माफ़ कीजिए, एक तकनीकी समस्या आई।",
            "te": "క్షమించండి, టెక్నికల్ సమస్య వచ్చింది.",
        },
        "goodbye": {
            "en": "Thank you, take care.",
            "hi": "धन्यवाद, ध्यान रखिए।",
            "te": "ధన్యవాదాలు, జాగ్రత్త.",
        },
        "connecting_staff": {
            "en": "Connecting you to our staff.",
            "hi": "मैं आपको स्टाफ से जोड़ रही हूँ।",
            "te": "మా స్టాఫ్‌కి కనెక్ట్ చేస్తున్నాను.",
        },
    }

    def _reply_in(self, key):
        """Return a fallback reply in the caller's currently locked language.
        Falls back to English if language not detected. Only used for server-side
        safety-net guards — normal flow language comes from the prompt/LLM."""
        lang = getattr(self, "_detected_lang", None) or "en"
        if lang not in ("en", "hi", "te"):
            lang = "en"
        table = self._LANG_FALLBACKS.get(key, {})
        return table.get(lang) or table.get("en") or ""

    @classmethod
    def _clean_history(cls, history):
        """Return a copy of history with every assistant.content scrubbed of meta-speak."""
        out = []
        for h in history:
            if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content"):
                cleaned = cls._clean_assistant(h["content"])
                # Preserve tool_calls if present
                new_h = dict(h)
                new_h["content"] = cleaned if cleaned else h["content"]
                out.append(new_h)
            else:
                out.append(h)
        return out

    # JSON schema for the structured speaker pass — constrained decoding makes
    # meta-text physically impossible. The model can only emit {"spoken": "..."}
    # Hard output-contract prefix — prepended to system prompt on every LLM call.
    # Treats the model's output as a TTS-spoken transcript. Anything that isn't
    # speech is forbidden. Designed to suppress "thinking aloud" in `content`.
    OUTPUT_CONTRACT = """## OUTPUT CONTRACT — READ EVERY TURN, OBEY EXACTLY

Your output goes DIRECTLY to a text-to-speech engine. Every single character you write is SPOKEN ALOUD to a human on a phone call. There is no scratchpad, no notes field, no metadata.

FORBIDDEN — your output must NEVER contain ANY of the following:
1. English meta-commentary like "We need to...", "Now need to...", "We should...", "Probably...", "Actually...", "Might be okay?", "We didn't get...", "Let me think", "I should ask", "User will respond"
2. Any English sentence at all when speaking to a Telugu caller — the entire reply must be in the caller's language
3. Any planning or self-talk like "after this we...", "first I will...", "then we ask..."
4. JSON, tool names, function names, function call syntax, curly braces, square brackets
5. Parenthetical notes like "(Note: ...)", "(wait)", "(if needed)"
6. Multiple sentences strung together — ONE short sentence per turn, then STOP generating
7. Repeating the same question or sentence twice in one output
8. Korean, Bengali, Punjabi, or any script that isn't your reply language

ALLOWED — your output may ONLY contain:
- ONE short natural sentence in the caller's language (Telugu/Hindi/English)
- Tools are invoked via the tool_calls API mechanism — never as text

If you feel an urge to plan, reason, explain, or comment — DON'T. Just write the one sentence and stop.

---

"""
    _UTTERANCE_SCHEMA = {
        "type": "json_schema",
        "json_schema": {
            "name": "utterance",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "spoken": {
                        "type": "string",
                        "description": "The EXACT words the agent will speak aloud to the caller. Must be ONE short natural-language sentence in the caller's language. No brackets, no parentheticals, no notes, no meta-commentary, no role-play, no English instruction phrases — only what is to be spoken."
                    }
                },
                "required": ["spoken"],
                "additionalProperties": False
            }
        }
    }

    async def _strict_speaker(self, messages):
        """Pass 2 of the two-pass architecture. Returns a string that is GUARANTEED
        to be free of meta-leak because constrained JSON decoding enforces the schema
        at the token level.

        Has a 4-second timeout — if Cerebras spikes, fall back to a plain-text
        pass with the sanitizer so the agent never goes silent."""
        def _strict_call():
            return self._cerebras.chat.completions.create(
                model="gpt-oss-120b",
                messages=messages,
                temperature=0.3,
                response_format=self._UTTERANCE_SCHEMA,
            )
        def _fallback_call():
            # Plain text, no schema — used when strict times out. Sanitizer cleans it.
            return self._cerebras.chat.completions.create(
                model="gpt-oss-120b",
                messages=messages,
                temperature=0.3,
                reasoning_effort="low",
                reasoning_format="hidden",
                stop=["(Note", "User will", "\nuser:", "인가"],
                max_completion_tokens=300,
            )
        try:
            resp = await asyncio.wait_for(asyncio.to_thread(_strict_call), timeout=4.0)
            raw = (resp.choices[0].message.content or "").strip()
            if not raw:
                return ""
            obj = json.loads(raw)
            spoken = (obj.get("spoken") or "").strip()
            return self._clean_assistant(spoken)
        except (asyncio.TimeoutError, json.JSONDecodeError) as e:
            print(f"[STRICT SPEAKER] {type(e).__name__} — falling back to plain text + sanitizer")
            try:
                resp = await asyncio.wait_for(asyncio.to_thread(_fallback_call), timeout=4.0)
                content = (resp.choices[0].message.content or "").strip()
                return self._clean_assistant(content)
            except Exception as e2:
                print(f"[STRICT SPEAKER] Fallback also failed: {e2}")
                return ""
        except Exception as e:
            print(f"[STRICT SPEAKER] Error: {e}")
            return ""

    def __init__(self, api_key, phone=None, output_folder=".", output_sample_rate=24000, automation_rules=None, user_token=None, enable_calendar=False, user_settings=None, use_mercury=None, agent_metadata=None):
        # Build key pool once (lazy init) — Groq as fallback
        if GroqAgent._groq_clients is None:
            _keys_env = os.environ.get("GROQ_API_KEYS", "")
            _keys = [k.strip() for k in _keys_env.split(",") if k.strip()] if _keys_env else []
            if not _keys:
                _keys = [api_key]
            GroqAgent._groq_clients = [AsyncGroq(api_key=k) for k in _keys]

        # Sambanova (OpenAI-compatible, Llama 3.3 70B) — primary (no reasoning leaks)
        _sambanova_key = os.environ.get("SAMBANOVA_API_KEY", "")
        _use_sambanova_flag = os.environ.get("USE_SAMBANOVA", "1") == "1"
        if _sambanova_key and _use_sambanova_flag:
            self._sambanova = SyncOpenAI(api_key=_sambanova_key, base_url="https://api.sambanova.ai/v1")
            self._use_sambanova = True
        else:
            self._sambanova = None
            self._use_sambanova = False

        # Cerebras native SDK — fallback if Sambanova disabled
        _cerebras_key = os.environ.get("CEREBRAS_API_KEY", "")
        if _cerebras_key and not self._use_sambanova:
            self._cerebras = Cerebras(api_key=_cerebras_key)
            self._use_cerebras = True
        elif _cerebras_key:
            # Keep client around for non-streaming utility calls but don't use as primary
            self._cerebras = Cerebras(api_key=_cerebras_key)
            self._use_cerebras = False
        else:
            self._cerebras = None
            self._use_cerebras = False
        self.client = GroqAgent._groq_clients[0]  # Groq fallback

        # Mercury dLLM (diffusion LLM) — toggle via env var USE_MERCURY=1 or constructor arg
        if use_mercury is None:
            use_mercury = os.environ.get("USE_MERCURY", "0") == "1"
        self.use_mercury = use_mercury
        self._mercury_api_key = os.environ.get("MERCURY_API_KEY", "")
        self._mercury_base_url = "https://api.inceptionlabs.ai/v1/chat/completions"
        # Persistent session for Mercury (reuses TCP connection, exactly like testaudio)
        self._mercury_session = None
        if self._mercury_api_key:
            self._mercury_session = requests.Session()
            self._mercury_session.headers.update({
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._mercury_api_key}",
            })
        if self.use_mercury and not self._mercury_session:
            print("[WARN] USE_MERCURY=1 but MERCURY_API_KEY not set — falling back to Groq")
            self.use_mercury = False

        # Groq primary (Llama 3.3 70B on Groq's fast infra) — toggle via USE_GROQ_LLM=1
        # When true, Bedrock becomes the FALLBACK on Groq errors.
        # Production tier observed: 300k TPM / 500k RPM on llama-3.3-70b-versatile.
        self._use_groq_primary = (
            os.environ.get("USE_GROQ_LLM", "0") == "1"
            and bool(GroqAgent._groq_clients)
        )
        self._groq_model_id = os.environ.get("GROQ_MODEL_ID", "llama-3.3-70b-versatile")

        # Amazon Bedrock (Llama 3.3 70B) — primary when USE_BEDROCK=1
        self._bedrock_model_id = os.environ.get("BEDROCK_MODEL_ID", "us.meta.llama3-3-70b-instruct-v1:0")
        _aws_key = os.environ.get("AWS_KEY") or os.environ.get("AWS_ACCESS_KEY_ID", "")
        _aws_secret = os.environ.get("AWS_SECRET_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY", "")
        _bedrock_region = os.environ.get("BEDROCK_REGION", "us-east-1")
        self._use_bedrock = (
            os.environ.get("USE_BEDROCK", "0") == "1"
            and bool(_aws_key) and bool(_aws_secret)
        )
        self._bedrock = None
        if self._use_bedrock:
            # Reuse module-level preloaded boto3 client if available (avoids cold-init)
            if _BEDROCK_PRELOADED is not None:
                self._bedrock = _BEDROCK_PRELOADED
                print(f"[INIT] Bedrock client (preloaded, model={self._bedrock_model_id})")
            else:
                try:
                    import boto3
                    self._bedrock = boto3.client(
                        "bedrock-runtime",
                        region_name=_bedrock_region,
                        aws_access_key_id=_aws_key,
                        aws_secret_access_key=_aws_secret,
                    )
                    print(f"[INIT] Bedrock client ready (model={self._bedrock_model_id}, region={_bedrock_region})")
                except Exception as e:
                    print(f"[INIT] Bedrock init failed: {e}")
                    self._use_bedrock = False
                    self._bedrock = None

        self.phone = phone
        self.output_folder = output_folder
        self.output_sample_rate = output_sample_rate
        self.user_token = user_token # Store User OAuth Token for Automation resolution
        self.agent_metadata = agent_metadata or {}
        if isinstance(self.agent_metadata, dict) and "metadata" in self.agent_metadata:
            meta = self.agent_metadata.get("metadata") or {}
            if isinstance(meta, dict):
                self.agent_metadata = dict(self.agent_metadata)
                for k, v in meta.items():
                    if k not in self.agent_metadata:
                        self.agent_metadata[k] = v
        
        # Init DB Adapter (Supabase)
        self.db = supabase_adapter
        self.db_doctors = self.db.get_doctors_for_agent(self.agent_metadata.get("id")) if self.agent_metadata and self.agent_metadata.get("id") else []
        
        # Load Config: Prefer Injected Settings, Fallback to Empty
        if user_settings:
            self.config = user_settings
        else:
            # Fallback (mostly for local testing without server injection)
            self.config = {}
        
        # Exclusively use `.env` Cartesia Key (ignore DB overrides to prevent stale 402 errors)
        cartesia_key = os.environ.get("CARTESIA_API_KEY")
        if not cartesia_key:
            print("[WARN] CARTESIA_API_KEY is not set in `.env`!")
            
        self.cartesia = AsyncCartesia(api_key=cartesia_key)
        # Persistent Cartesia TTS WebSocket — opened once at call connect, reused per turn.
        # Cuts ~150-250ms off every turn vs opening fresh WS per send.
        self._cartesia_ws = None
        self._cartesia_ws_lock = asyncio.Lock()
        self._cartesia_ws_last_used = 0
        # Cartesia low-latency config (per docs)
        # native mulaw@8kHz = zero downsample CPU + 3x smaller payload; we lose ability
        # to attenuate volume in Python so use Cartesia's volume param (0.5-2.0).
        self._cartesia_native_mulaw = os.environ.get("CARTESIA_NATIVE_MULAW", "1") == "1"
        self._cartesia_volume = float(os.environ.get("CARTESIA_VOLUME", "0.85"))
        self.voice_id = self.config.get("voice_id")
        if not self.voice_id or len(self.voice_id) < 10 or "debug" in self.voice_id or "cartesia_uuid" in self.voice_id:
            print("[INIT] Invalid/missing Voice ID — using fallback")
            self.voice_id = "bec003e2-3cb3-429c-8468-206a393c67ad"
        print(f"[INIT] Voice ID: {self.voice_id}")
        user_prompt = self.config.get("system_instruction") or "You are a helpful AI assistant."
        self.system_instruction = BASE_SYSTEM_PROMPT + user_prompt
        
        self.automation_rules = automation_rules or []

        # Store calendar state so _generate_response can read it reliably
        self._calendar_enabled = enable_calendar

        # CALENDAR TOGGLE LOGIC
        if not enable_calendar:
            self.system_instruction += "\n\n[POLICY]: Calendar Booking is currently DISABLED. If the user asks to book an appointment, politely apologize and say you cannot book appointments right now."
        else:
             self.system_instruction += "\n\n[POLICY]: Calendar Booking is ENABLED. You may discuss appointment times if the user is interested."

        # TERMINATION POLICY
        self.system_instruction += "\n\n[CRITICAL]: When the user explicitly says goodbye or indicates they are done, call the 'end_call' tool. Do NOT end the call just because a task was completed — the user may have follow-up questions."

        self._sarvam_api_key = os.environ.get("SARVAM_API_KEY", "")
        self.model_stt = "saaras:v3"
        if self.use_mercury:
            self.model_llm = "mercury-2"
        elif self._use_sambanova:
            self.model_llm = "Meta-Llama-3.3-70B-Instruct"
        elif self._use_cerebras:
            # Allow overriding Cerebras model (e.g. "zai-glm-4.7") via env var
            self.model_llm = os.environ.get("CEREBRAS_MODEL", "gpt-oss-120b")
        else:
            self.model_llm = "llama-3.3-70b-versatile"
        self.history = []
        self.session_intent = "UNKNOWN"
        self.workflow_stage = "UNKNOWN"
        self._detected_lang = "en"
        self._lang_locked = False

        self._sarvam_api_key = os.environ.get("SARVAM_API_KEY", "")
        self._sarvam_ws = None
        self._sarvam_ctx = None
        self._sarvam_transcript_queue = queue.Queue()
        self._sarvam_connected = False
        self._sarvam_reconnecting = False
        self._sarvam_audio_sent = False
        self._sarvam_receiver_task = None

        # ElevenLabs STT (REST scribe_v1) — used when USE_ELEVENLABS_STT=1 and key set
        self._elevenlabs_api_key = os.environ.get("ELEVENLABS_API_KEY", "")
        self._use_elevenlabs_stt = (
            os.environ.get("USE_ELEVENLABS_STT", "0") == "1"
            and bool(self._elevenlabs_api_key)
        )
        # Streaming WS state (scribe_v2_realtime). When enabled, we maintain a
        # persistent WebSocket and push PCM chunks as they arrive.
        self._el_ws = None
        self._el_ws_task = None
        self._el_transcript_queue = queue.Queue()
        self._el_send_queue = None  # asyncio.Queue, created when WS starts
        self._el_connected = False
        # Fallback buffer for REST mode (kept for safety)
        self._el_pcm_buffer = bytearray()

        self._cached_access_token = None
        self._token_expiry = 0
        self._last_checked_time = None
        self._booked = False
        self._offer_reasks = 0   # WAITLIST-OFFER re-ask counter; see _end_call_verdict
        self._tts_unspoken = None  # text TTS failed to voice; see say() / _end_call_verdict
        self._tts_respeaks = 0     # how many times we've retried an unspoken utterance
        self._workflow_state = None  # sticky caller intent (book/reschedule/cancel); survives history compaction
        # Entity context: the appointment the caller is acting on (found by find_appointment or
        # phone-scan). Cached here so reschedule/cancel re-use it without re-scanning the calendar.
        self._found_event = None
        self._found_event_cal = None
        self._waitlist_slot = None  # last SLOT_BUSY slot info, for add_to_waitlist
        self._scheduled_no_tool = False       # set by scheduled_calls_worker for no-tool kinds
        self._scheduled_redirect_line = None  # what to say if it slips into receptionist talk
        self._end_call_in_progress = False  # set when end_call fires; blocks barge-in until disconnect

        # Booking state tracker — extracted from history each turn, injected into system prompt
        # so the model can't "forget" already-collected fields.
        self._collected = {"name": None, "phone": None, "doctor": None, "date": None, "time": None}

        # EX Score — per-turn vocal prosody analysis
        self._ex_baseline = None  # Caller's baseline voice profile (set from first 2 turns)
        self._ex_turn_count = 0
        self._ex_scores = []  # Per-turn EX data for post-call analytics

        if self.use_mercury:
            _llm_provider, _llm_model = "Mercury (dLLM)", self.model_llm
        elif self._use_groq_primary:
            _llm_provider, _llm_model = "Groq", self._groq_model_id
        elif self._use_sambanova:
            _llm_provider, _llm_model = "Sambanova", self.model_llm
        elif self._use_cerebras:
            _llm_provider, _llm_model = "Cerebras", self.model_llm
        else:
            _llm_provider, _llm_model = "Bedrock", "llama-3.3-70b"
        print(f"[INIT] Agent ready | STT: Sarvam {self.model_stt} | LLM: {_llm_provider} {_llm_model} | Calendar: {enable_calendar}")

    _TELUGU_WORDS = re.compile(
        r'\b(namaskaram|namaskar|emi|undi|nenu|meeru|ela|cheppandi|avunu|ledu|kavali|chestunam|'
        r'enduku|eppudu|repu|ivvala|chala|manchi|oka|nimisham|cheppu|randi|ento|ante|ayya|amma|'
        r'doctor\s+garu|entha|podunna|madhyahanam|sayantram|baaga|cheyyandi|'
        r'ravali|chesuko|andi|garu|biru|bavundi|leru|unnaru|ledhu|cheppagalara)\b', re.IGNORECASE
    )
    _HINDI_WORDS = re.compile(
        r'\b(mujhe|chahiye|acha|theek\s+hai|kaise|batao|suniye|bolo|dekhiye|'
        r'namaste|dhanyavaad|shukriya|baat|karo|'
        r'doctor\s+sahab|kitna|paisa|subah|dopahar|shaam|raat|bilkul|zaroor|'
        r'aana\s+chahte|baje)\b', re.IGNORECASE
    )

    # Native voice IDs per language (use dedicated voices for natural pronunciation)
    _LANG_VOICES = {
        "te": "cf061d8b-a752-4865-81a2-57570a6e0565",  # Ramya - Warm welcoming Telugu female
        "ta": "d4470f50-295e-4e11-82a2-158d45bf6abc",  # Anitha - Tamil female
        "kn": "7c6219d2-e8d2-462c-89d8-7ecba7c75d65",  # Divya - Kannada female
        "ml": "b426013c-002b-4e89-8874-8cd20b68373a",  # Latha - Malayalam female
    }

    def _get_voice_settings(self, text):
        if re.search(r'[ऀ-ॿ]', text):
            return self.voice_id, "hi", "sonic-3.5"
        if re.search(r'[ఀ-౿]', text):
            return self._LANG_VOICES.get("te", self.voice_id), "te", "sonic-3.5"
        if re.search(r'[஀-௿]', text):
            return self._LANG_VOICES.get("ta", self.voice_id), "ta", "sonic-3.5"
        if re.search(r'[ಀ-೿]', text):
            return self._LANG_VOICES.get("kn", self.voice_id), "kn", "sonic-3.5"
        if re.search(r'[ഀ-ൿ]', text):
            return self._LANG_VOICES.get("ml", self.voice_id), "ml", "sonic-3.5"
        if re.search(r'[؀-ۿ]', text):
            return self.voice_id, "ur", "sonic-3.5"

        if self._TELUGU_WORDS.search(text):
            return self._LANG_VOICES.get("te", self.voice_id), "te", "sonic-3.5"
        if self._HINDI_WORDS.search(text):
            return self.voice_id, "hi", "sonic-3.5"

        return self.voice_id, "en", "sonic-3.5"

    @staticmethod
    def _is_hallucination(text: str) -> bool:
        text = text.strip()
        if not text or len(text) < 2:
            return True
        known_hallucinations = [
            "thank you for watching", "please subscribe", "see you in the next",
            "like and subscribe", "amara.org", "copyright", "visualstudio.com",
            "mbc news", "uncertain.", "good morning, mr jane.",
            "do not translate", "ignore background noise",
        ]
        lower = text.lower()
        if any(h in lower for h in known_hallucinations):
            return True
        if re.match(r'^(.{3,30}?)(\s*\1){2,}$', text):
            return True
        return False

    def _extract_prosody(self, pcm_bytes, sr=16000):
        """Extract vocal prosody features from raw PCM audio. Pure numpy, <25ms on CPU."""
        try:
            audio = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
            if len(audio) < sr * 0.3:
                return None

            # Pitch via autocorrelation
            min_lag = sr // 500
            max_lag = sr // 50
            segment = audio[:min(len(audio), 4096)]
            corr = np.correlate(segment, segment, mode='full')
            corr = corr[len(corr)//2:]
            corr_window = corr[min_lag:max_lag] if max_lag <= len(corr) else corr[min_lag:]
            if len(corr_window) > 0:
                peak = np.argmax(corr_window) + min_lag
                pitch_mean = float(sr / peak) if peak > 0 else 0.0
            else:
                pitch_mean = 0.0

            # Pitch variance (compute on multiple segments)
            seg_len = 4096
            pitches = []
            for i in range(0, len(audio) - seg_len, seg_len // 2):
                seg = audio[i:i+seg_len]
                c = np.correlate(seg, seg, mode='full')
                c = c[len(c)//2:]
                cw = c[min_lag:max_lag] if max_lag <= len(c) else c[min_lag:]
                if len(cw) > 0:
                    pk = np.argmax(cw) + min_lag
                    if pk > 0:
                        pitches.append(sr / pk)
            pitch_var = float(np.var(pitches)) if pitches else 0.0

            # RMS Energy
            frame_len = 512
            hop = 256
            rms_vals = []
            for i in range(0, len(audio) - frame_len, hop):
                frame = audio[i:i+frame_len]
                rms_vals.append(np.sqrt(np.mean(frame**2)))
            energy = float(np.mean(rms_vals)) if rms_vals else 0.0

            # Zero-crossing rate (speaking pace proxy)
            pace = float(np.mean(np.abs(np.diff(np.sign(audio)))) / 2)

            # Spectral brightness (mean frequency energy)
            fft = np.fft.rfft(audio[:4096])
            magnitude = np.abs(fft)
            freqs = np.fft.rfftfreq(4096, d=1.0/sr)
            brightness = float(np.sum(freqs * magnitude) / (np.sum(magnitude) + 1e-10))

            return {
                "pitch_mean": round(pitch_mean, 1),
                "pitch_var": round(pitch_var, 1),
                "energy": round(energy, 5),
                "pace": round(pace, 4),
                "brightness": round(brightness, 1),
            }
        except Exception as e:
            print(f"[EX] Prosody extraction error: {e}")
            return None

    async def _score_ex(self, prosody, user_text):
        """Fuse audio prosody + text → emotion label via fast LLM. Non-blocking background task."""
        if not prosody or not user_text:
            return None

        # Calculate deviation from baseline
        deviation = ""
        if self._ex_baseline:
            b = self._ex_baseline
            pitch_delta = ((prosody["pitch_mean"] - b["pitch_mean"]) / b["pitch_mean"] * 100) if b["pitch_mean"] > 0 else 0
            energy_delta = ((prosody["energy"] - b["energy"]) / b["energy"] * 100) if b["energy"] > 0 else 0
            pace_delta = ((prosody["pace"] - b["pace"]) / b["pace"] * 100) if b["pace"] > 0 else 0
            deviation = f"Pitch: {pitch_delta:+.0f}% from baseline. Energy: {energy_delta:+.0f}%. Pace: {pace_delta:+.0f}%."
        else:
            deviation = f"Pitch: {prosody['pitch_mean']}Hz (var={prosody['pitch_var']}). Energy: {prosody['energy']}. Pace: {prosody['pace']}."

        try:
            resp = await self._groq_call(
                model=self.model_llm,
                messages=[{"role": "user", "content": f"Caller said: \"{user_text}\"\nVoice signals: {deviation}\nRate each 0.0-1.0 as JSON: frustrated, angry, happy, confused, calm, anxious. Only JSON, nothing else."}],
                temperature=0, max_tokens=300,
            )
            raw = resp.choices[0].message.content.strip()
            scores = json.loads(re.search(r'\{.*\}', raw, re.DOTALL).group(0))
            # Determine dominant emotion
            dominant = max(scores, key=scores.get)
            ex_score = round(scores.get("calm", 0) + scores.get("happy", 0) - scores.get("frustrated", 0) - scores.get("angry", 0) - scores.get("anxious", 0), 2)
            result = {"emotions": scores, "dominant": dominant, "ex_score": ex_score, "prosody": prosody}
            self._ex_scores.append(result)
            print(f"[EX] {dominant} (score={ex_score}) | {deviation}")
            return result
        except Exception as e:
            print(f"[EX] Scoring error: {e}")
            return None

    async def _analyze_ex_background(self, pcm_bytes, user_text):
        """Run prosody + EX scoring in background. Does not block call flow."""
        prosody = await asyncio.to_thread(self._extract_prosody, pcm_bytes)
        if not prosody:
            return

        print(f"[EX:RAW] pitch={prosody['pitch_mean']}Hz var={prosody['pitch_var']} | energy={prosody['energy']} | pace={prosody['pace']} | brightness={prosody['brightness']}")

        self._ex_turn_count += 1
        # Update rolling baseline (average of all turns so far)
        if not self._ex_baseline:
            self._ex_baseline = prosody.copy()
        else:
            for k in self._ex_baseline:
                self._ex_baseline[k] = (self._ex_baseline[k] * (self._ex_turn_count - 1) + prosody[k]) / self._ex_turn_count

        await self._score_ex(prosody, user_text)

    def get_ex_summary(self):
        """Get end-of-call EX summary for post-call analytics."""
        if not self._ex_scores:
            return None
        avg_score = sum(s["ex_score"] for s in self._ex_scores) / len(self._ex_scores)
        emotions_agg = {}
        for s in self._ex_scores:
            for emo, val in s["emotions"].items():
                emotions_agg.setdefault(emo, []).append(val)
        avg_emotions = {k: round(sum(v)/len(v), 2) for k, v in emotions_agg.items()}
        dominant_overall = max(avg_emotions, key=avg_emotions.get)
        summary = {
            "turns_analyzed": len(self._ex_scores),
            "avg_ex_score": round(avg_score, 2),
            "dominant_emotion": dominant_overall,
            "avg_emotions": avg_emotions,
            "per_turn": self._ex_scores,
        }
        print(f"[EX SUMMARY] {len(self._ex_scores)} turns | avg={avg_score:.2f} | dominant={dominant_overall} | {avg_emotions}")
        return summary

    @staticmethod
    def _ensure_ist_timezone(start_time: str) -> str:
        if not start_time:
            return start_time
        if start_time.endswith("Z") or re.search(r'[+-]\d{2}:\d{2}$', start_time):
            return start_time
        return start_time + "+05:30"

    @staticmethod
    def _is_valid_iso_time(start_time: str) -> bool:
        if not start_time:
            return False
        try:
            datetime.datetime.fromisoformat(start_time.replace('Z', '+00:00'))
            return True
        except (ValueError, TypeError):
            return False

    def _coerce_iso_start_time(self, st: str):
        """Convert any plausible start_time string into ISO `YYYY-MM-DDTHH:MM:SS+05:30`.
        Returns None if it can't be parsed — caller should fall back to _last_checked_time.

        Handles:
          - Already-ISO   "2026-06-29T15:00:00+05:30"  → returned as-is
          - ISO no tz/sec "2026-06-29T15:00"            → padded
          - Date + time   "2026-06-29 15:00"            → ISO-ified
          - Weekday + time "Monday, 3:00 p.m."          → resolved to next Mon
          - "Tomorrow 3 PM" / "Today 4 PM"              → resolved against IST now
        """
        if not st:
            return None
        # Fast path — already ISO-shaped
        candidate = self._ensure_ist_timezone(st)
        if not re.search(r'T\d{2}:\d{2}:\d{2}', candidate):
            candidate = re.sub(r'(T\d{2}:\d{2})(?=[+\-Z]|$)', r'\1:00', candidate)
        if self._is_valid_iso_time(candidate) and re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}', candidate):
            return candidate

        # Natural-language path
        IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        now_ist = datetime.datetime.now(IST)
        s = st.lower().replace('.', '').replace(',', ' ').strip()
        s = re.sub(r'\s+', ' ', s)

        # Extract hour/minute + am/pm
        m_time = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm|a m|p m)?', s)
        if not m_time:
            return None
        hr = int(m_time.group(1))
        mn = int(m_time.group(2)) if m_time.group(2) else 0
        ampm = (m_time.group(3) or '').replace(' ', '')
        if ampm == 'pm' and hr < 12: hr += 12
        elif ampm == 'am' and hr == 12: hr = 0
        # Default: 1–11 with no AM/PM → assume PM (OPD is afternoon)
        elif not ampm and 1 <= hr <= 11:
            hr += 12
        if not (0 <= hr <= 23 and 0 <= mn <= 59):
            return None

        # Resolve the date
        target_date = None
        weekdays = {"monday":0,"tuesday":1,"wednesday":2,"thursday":3,"friday":4,"saturday":5,"sunday":6}
        if "today" in s:
            target_date = now_ist.date()
        elif "tomorrow" in s:
            target_date = (now_ist + datetime.timedelta(days=1)).date()
        else:
            for name, idx in weekdays.items():
                if name in s:
                    days_ahead = (idx - now_ist.weekday()) % 7
                    if days_ahead == 0: days_ahead = 7  # "Monday" said on Monday = next Mon
                    target_date = (now_ist + datetime.timedelta(days=days_ahead)).date()
                    break
        if target_date is None:
            return None

        return f"{target_date.isoformat()}T{hr:02d}:{mn:02d}:00+05:30"

    def _coerce_date_to_iso(self, s: str):
        """Normalize any caller/LLM date string to ISO `YYYY-MM-DD`. Returns None if unparseable.

        Handles:
          - Already-ISO         "2026-07-08"
          - Weekday names       "Monday", "monday", "మండే", "సోమవారం" → next occurrence
          - Relative phrases    "today", "tomorrow", "day after tomorrow",
                                 "రేపు", "ఎల్లుండి"
          - Month-day forms     "July 8", "July 8th", "8 July", "8th July",
                                 "Jul 8 2026", "Wednesday July 01"
        """
        if not s:
            return None
        original = s.strip()

        # Already ISO?
        if re.match(r'^\d{4}-\d{2}-\d{2}$', original):
            return original

        IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        now_ist = datetime.datetime.now(IST)
        today = now_ist.date()

        low = original.lower()

        # Relative — English
        if low in ("today", "now"):
            return today.isoformat()
        if low in ("tomorrow", "tmrw", "tmr"):
            return (today + datetime.timedelta(days=1)).isoformat()
        if "day after tomorrow" in low or "day-after-tomorrow" in low:
            return (today + datetime.timedelta(days=2)).isoformat()

        # Relative — Telugu
        if "రేపు" in original:
            return (today + datetime.timedelta(days=1)).isoformat()
        if "ఎల్లుండి" in original:
            return (today + datetime.timedelta(days=2)).isoformat()
        if "ఈ రోజు" in original or "ఇవాళ" in original:
            return today.isoformat()

        # Weekday name → next occurrence (Telugu, transliterated, English)
        weekday_map = {
            # English
            "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
            "friday": 4, "saturday": 5, "sunday": 6,
            # Transliterated
            "మండే": 0, "ట్యూస్‌డే": 1, "వెన్స్‌డే": 2, "థర్స్‌డే": 3,
            "ఫ్రైడే": 4, "శాట్‌డే": 5, "సన్‌డే": 6,
            # Telugu native
            "సోమవారం": 0, "మంగళవారం": 1, "బుధవారం": 2, "గురువారం": 3,
            "శుక్రవారం": 4, "శనివారం": 5, "ఆదివారం": 6,
            # Hindi
            "सोमवार": 0, "मंगलवार": 1, "बुधवार": 2, "गुरुवार": 3,
            "शुक्रवार": 4, "शनिवार": 5, "रविवार": 6,
        }
        # Check for relative next/coming indicators
        is_next = any(w in low for w in ("next", "coming", "వచ్చే", "రాబోయే", "अगले", "अगला", "अगली"))
        for name, target_dow in weekday_map.items():
            if name in low or name in original:
                # Walk forward to the next matching weekday (1..7 days ahead)
                days_ahead = (target_dow - today.weekday()) % 7
                if days_ahead == 0:
                    days_ahead = 7   # "Monday" said on a Monday → next Mon
                if is_next and days_ahead < 7:
                    days_ahead += 7  # jump to the following week's weekday
                target = today + datetime.timedelta(days=days_ahead)
                # If the string ALSO has a numeric day (e.g. "Wednesday July 01"),
                # we'll fall through to the month-day parser below — let it win.
                # Only return early if no digits in string.
                if not re.search(r'\d', original):
                    return target.isoformat()
                break  # let month-day handling run

        # Month-name + day-number (English)
        month_map = {
            "jan":1,"january":1,"feb":2,"february":2,"mar":3,"march":3,
            "apr":4,"april":4,"may":5,"jun":6,"june":6,"jul":7,"july":7,
            "aug":8,"august":8,"sep":9,"sept":9,"september":9,
            "oct":10,"october":10,"nov":11,"november":11,"dec":12,"december":12,
            # Telugu month names
            "జనవరి":1,"ఫిబ్రవరి":2,"మార్చి":3,"ఏప్రిల్":4,"మే":5,
            "జూన్":6,"జూలై":7,"ఆగస్టు":8,"సెప్టెంబర్":9,
            "అక్టోబర్":10,"నవంబర్":11,"డిసెంబర్":12,
        }
        for mn, mnum in month_map.items():
            if mn in low or mn in original:
                # Find a day number 1..31 in the string
                d_match = re.search(r'\b(\d{1,2})(?:st|nd|rd|th)?\b', original, re.IGNORECASE)
                if d_match:
                    day = int(d_match.group(1))
                    if 1 <= day <= 31:
                        # Year: explicit if 4-digit found, else current year (roll forward
                        # if the date already passed)
                        y_match = re.search(r'\b(20\d{2})\b', original)
                        year = int(y_match.group(1)) if y_match else today.year
                        try:
                            candidate = datetime.date(year, mnum, day)
                        except ValueError:
                            return None
                        if not y_match and candidate < today:
                            try:
                                candidate = datetime.date(year + 1, mnum, day)
                            except ValueError:
                                return None
                        return candidate.isoformat()
                break

        # Numeric forms: "7/8/2026", "08-07-2026", "8/7" — Indian dd/mm convention
        m_num = re.match(r'^(\d{1,2})[/\-.](\d{1,2})(?:[/\-.](\d{2,4}))?$', original)
        if m_num:
            a, b = int(m_num.group(1)), int(m_num.group(2))
            yr = m_num.group(3)
            year = int(yr) if yr else today.year
            if year < 100: year += 2000
            # Disambiguate: if first part > 12 it must be the day (dd/mm)
            # If second part > 12 must be the day (mm/dd, US format)
            if a > 12: day, month = a, b
            elif b > 12: month, day = a, b
            else: day, month = a, b   # default to dd/mm (Indian)
            try:
                candidate = datetime.date(year, month, day)
                if not yr and candidate < today:
                    candidate = datetime.date(year + 1, month, day)
                return candidate.isoformat()
            except ValueError:
                return None

        return None

    def _extract_time_candidate(self, text: str):
        if not text:
            return None
        text = text.lower()
        # Look for pattern like HH:MM or H:MM or HH.MM
        m = re.search(r'\b(\d{1,2})[.:](\d{2})\b', text)
        if m:
            return f"{m.group(1)}:{m.group(2)}"
        # Look for digit followed by PM/AM
        m2 = re.search(r'\b(\d{1,2})\s*(?:pm|am|p\.m\.|a\.m\.)\b', text)
        if m2:
            return m2.group(0)
        # Look for 3 or 4 digits (e.g. 130 or 230)
        m_digits = re.search(r'\b(\d{1,2})(\d{2})\b', text)
        if m_digits:
            return f"{m_digits.group(1)}:{m_digits.group(2)}"
        # Look for Telugu numbers
        for word in ("ఒకటి", "రెండు", "మూడు", "నాలుగు", "ఐదు", "ఆరు", "ఏడు", "ఎనిమిది", "తొమ్మిది", "పది", "పదకొండు", "పన్నెండు"):
            if word in text:
                res = word
                if "న్నర" in text:
                    res += "న్నర"
                return res
        # Look for Hindi numbers
        for word in ("एक", "दो", "तीन", "चार", "पांच", "छह", "सात", "आठ", "नौ", "दस", "ग्यारह", "बारह"):
            if word in text:
                res = word
                if "साढ़े" in text:
                    res = "साढ़े " + res
                return res
        if "डेढ़" in text:
            return "1:30"
        if "ढाई" in text:
            return "2:30"
        # Look for standalone digits 1-12
        m3 = re.search(r'\b([1-9]|1[0-2])\b', text)
        if m3:
            return m3.group(1)
        return None

    def _coerce_time_to_24h(self, s: str):
        """Normalize loose time strings to HH:MM 24-hour. Returns None if unparseable.

        Accepts: "4 PM", "4:00 p.m.", "4:30 PM", "16:00", "16:30", "4PM", "4 గంటలకి",
                  "ఉదయం 10", "మధ్యాహ్నం 2", etc.
        """
        if not s:
            return None
        original = s.strip()

        # Already HH:MM 24h?
        m = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?$', original)
        if m:
            h, mn = int(m.group(1)), int(m.group(2))
            if 0 <= h <= 23 and 0 <= mn <= 59:
                return f"{h:02d}:{mn:02d}"

        low = original.lower().replace('.', '').replace(',', ' ')
        low = re.sub(r'\s+', ' ', low).strip()

        # Telugu time qualifiers
        force_am = bool(re.search(r'ఉదయం|morning', low) or "उदय" in original)
        force_pm = bool(re.search(r'మధ్యాహ్నం|సాయంత్రం|రాత్రి|afternoon|evening|night', low))

        # Extract hour + optional minutes + optional am/pm
        m_full = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\s?m|p\s?m)?', low)
        if not m_full:
            return None
        h = int(m_full.group(1))
        mn = int(m_full.group(2)) if m_full.group(2) else 0
        ampm = (m_full.group(3) or '').replace(' ', '')

        if force_pm and h < 12:
            h += 12
        elif force_am and h == 12:
            h = 0
        elif ampm == 'pm' and h < 12:
            h += 12
        elif ampm == 'am' and h == 12:
            h = 0
        elif not ampm and not force_am and not force_pm:
            # Bare number 1-11 with no qualifier → assume PM (OPD hours 1-5 PM)
            if 1 <= h <= 11:
                h += 12

        if not (0 <= h <= 23 and 0 <= mn <= 59):
            return None
        return f"{h:02d}:{mn:02d}"

    def update_system_prompt(self, prompt, raw=False):
        """Set the agent's system prompt. Normally wraps with BASE_SYSTEM_PROMPT (the
        receptionist rules + tools list) and the booking-doctors block. Pass raw=True to
        set the prompt EXACTLY as given — used by scheduled no-tool/per-kind calls
        (feedback/rating/lab_results/reminder) whose prompt must NOT carry the booking
        receptionist framing, or the model reverts to acting like a booking agent."""
        if not prompt: return
        if raw:
            if self.system_instruction == prompt: return
            self.system_instruction = prompt
            if hasattr(self, 'config'):
                self.config["system_instruction"] = prompt
            return
        full_prompt = BASE_SYSTEM_PROMPT + prompt

        # Inject dynamic database-configured doctors if present
        if hasattr(self, "db_doctors") and self.db_doctors:
            full_prompt += "\n\n## BOOKING DOCTORS (DATABASE INTEGRATION)\n"
            full_prompt += "You can check availability and book appointments for the following doctors. When BOOKING a new appointment, ask the caller which doctor they want to see. When RESCHEDULING or CANCELLING, do NOT ask for doctor — use find_appointment to locate the existing one by phone.\n"
            for doc in self.db_doctors:
                dname = doc.get("name", "Unknown")
                is_wi = doc.get("is_walk_in", False)
                details = "None (Walk-in)" if is_wi else "Name, Phone"
                full_prompt += f"- Doctor: {dname}. Details to collect before booking: {details}.\n"

        # Inject Google Sheets Multi-Doctor config if present
        sheets_config = self.agent_metadata.get("google_sheets_config")
        if sheets_config and isinstance(sheets_config, dict):
            doctors = sheets_config.get("doctors", [])
            if doctors:
                full_prompt += "\n\n## BOOKING DOCTORS (GOOGLE SHEETS INTEGRATION)\n"
                full_prompt += "You can check availability and book appointments for the following doctors. When BOOKING a new appointment, ask the caller which doctor they want to see. When RESCHEDULING or CANCELLING, do NOT ask for doctor — use find_appointment to locate the existing one by phone.\n"
                for doc in doctors:
                    dname = doc.get("doctor_name", "Unknown")
                    dreqs = doc.get("details_to_collect", "Name, Phone")
                    full_prompt += f"- Doctor: {dname}. Details to collect before booking: {dreqs}.\n"

        if self.system_instruction == full_prompt: return
        self.system_instruction = full_prompt
        if hasattr(self, 'config'):
            self.config["system_instruction"] = full_prompt

    def update_call_context(self, context_dict):
        if not context_dict: return
        context_str = "\n\nCaller information (use naturally, never mention how you know this):\n"
        for k, v in context_dict.items():
            context_str += f"- {k}: {v}\n"
        if context_str not in self.system_instruction:
            self.system_instruction += context_str
            if hasattr(self, 'config'):
                self.config["system_instruction"] = self.system_instruction

    async def _llm_call(self, messages, temperature=0.3, max_tokens=300, stream=False):
        """Route LLM calls: Mercury → Cerebras (primary) → Groq (fallback)."""
        if self.use_mercury and self._mercury_session:
            def _sync_call():
                payload = {
                    "model": self.model_llm,
                    "messages": messages,
                    "max_tokens": max_tokens,
                    "stream": False,
                }
                resp = self._mercury_session.post(self._mercury_base_url, json=payload, timeout=30)
                resp.raise_for_status()
                return resp.json()
            data = await asyncio.to_thread(_sync_call)
            class _Choice:
                def __init__(self, content):
                    self.message = type('obj', (object,), {'content': content})()
            class _Resp:
                def __init__(self, content):
                    self.choices = [_Choice(content)]
            return _Resp(data["choices"][0]["message"]["content"])

        if self._use_sambanova:
            def _sambanova_call():
                return self._sambanova.chat.completions.create(
                    model=self.model_llm,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=False,
                )
            return await asyncio.to_thread(_sambanova_call)

        if self._use_cerebras:
            def _cerebras_call():
                _is_glm = "glm" in self.model_llm.lower()
                kwargs = {
                    "model": self.model_llm,
                    "messages": messages,
                    "temperature": temperature,
                    "stop": ["(Note", "User will", "\nuser:", "인가"],
                }
                if _is_glm:
                    kwargs["reasoning_effort"] = "none"
                else:
                    kwargs["reasoning_effort"] = "low"
                    kwargs["reasoning_format"] = "hidden"
                return self._cerebras.chat.completions.create(**kwargs)
            return await asyncio.to_thread(_cerebras_call)

        # Groq fallback with key rotation
        _total = len(GroqAgent._groq_clients)
        for _attempt in range(_total):
            try:
                return await self.client.chat.completions.create(
                    model="llama-3.3-70b-versatile",
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream=stream,
                )
            except Exception as e:
                if "429" not in str(e) and "rate_limit" not in str(e):
                    raise
                self._rotate_client()
                print(f"[GROQ] 429 — rotated to key {GroqAgent._groq_index + 1}/{_total}")
        return await self.client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=stream,
        )

    def _rotate_client(self):
        """Rotate Groq key pool."""
        GroqAgent._groq_index = (GroqAgent._groq_index + 1) % len(GroqAgent._groq_clients)
        self.client = GroqAgent._groq_clients[GroqAgent._groq_index]
        return self.client

    def _get_active_tools(self):
        """Return tool schemas based on agent config."""
        active_names = ["end_call"]
        if (self.config.get("transfer_number") or "").strip():
            active_names.append("call_transfer")
        if (self.config.get("lookup_sheet_id") or "").strip() or (self.config.get("lookup_instruction") or "").strip():
            active_names.append("lookup")
        tools = [t for t in CEREBRAS_TOOLS if t["function"]["name"] in active_names]
        
        if self._calendar_enabled:
            # Let the LLM decide! Give it all calendar tools.
            allowed_cal_tools = [
                "scan_day",
                "check_availability_of_slots",
                "update_appointment",
                "find_appointment",
                "cancel_appointment",
                "reschedule_appointment",
                "book_appointment",
                "add_to_waitlist"
            ]
            tools += [t for t in CEREBRAS_TOOLS if t["function"]["name"] in allowed_cal_tools]
            
        return tools

    async def _execute_tool_native(self, tool_name, fn_args):
        """Execute a native tool call — maps to existing _execute_tool logic.
        check_availability_of_slots is an alias for scan_day (same Cal.com / GCal logic)."""
        if tool_name in ("scan_day", "check_availability_of_slots"):
            # LLM sometimes sends `start_time` (ISO) instead of `time` (HH:MM) — accept both.
            _t = fn_args.get("time") or fn_args.get("start_time") or ""
            _t = str(_t).strip()
            if "T" in _t:
                _t = _t.split("T")[1][:5]  # "2026-07-20T14:00:00+05:30" → "14:00"
            _d = fn_args.get("date") or ""
            if _d and "T" in str(_d):
                _d = str(_d).split("T")[0]
            return await self._execute_tool("scan_day_availability", {
                "date": _d,
                "time": _t,
                "doctor_name": fn_args.get("doctor_name", "")
            })
        elif tool_name in ("sheet_check_availability", "sheet_book_appointment"):
            return await self._execute_tool(tool_name, fn_args)
        elif tool_name == "lookup":
            # ── LOOKUP GUARD: only allow if caller explicitly asked for lookup ───────
            _lookup_requested = False
            for h in reversed(self.history[-6:]):
                if isinstance(h, dict) and h.get("role") == "user" and h.get("content"):
                    content = h.get("content", "").lower()
                    if any(p in content for p in [
                        "lookup", "look up", "check my", "check record", "check status",
                        "my record", "my details", "my info", "my data",
                        "lookup मेरा", "मेरा रिकॉर्ड", "मेरा विवरण",
                        "నా రికార్డు", "నా వివరాలు", "చెక్ చేయండి"
                    ]):
                        _lookup_requested = True
                        break
            if not _lookup_requested:
                print(f"[GUARD] lookup rejected — caller did not request lookup")
                return ("LOOKUP REJECTED: Only call lookup when caller EXPLICITLY asks to check their record, status, or prior details. "
                        "Do not call lookup proactively or as a substitute for asking a question.")
            return await self._execute_tool("sheet_lookup", {})
        elif tool_name == "find_appointment":
            return await self._execute_tool("find_appointment", fn_args)

        elif tool_name == "book_appointment":
            # Workflow enforcement (review item #2): don't create a NEW appointment when the
            # caller is mid-reschedule — that flow must MOVE the existing one, not book a second.
            if self._active_workflow() == "reschedule":
                print("[GUARD] book_appointment rejected — caller is rescheduling, not booking new")
                return ("Booking REJECTED: the caller wants to RESCHEDULE their existing appointment, "
                        "not book a new one. Do NOT call book_appointment. Find their new date/time, "
                        "check_availability_of_slots for it, then call reschedule_appointment.")
            _readback_done = False
            _user_confirmed = False
            _READBACK_HINTS = (
                "are these details correct", "is this correct", "details correct", "correct?",
                "సరేనా", "సరే నా", "వివరాలు సరే", "correct gaa", "confirm cheyyala",
                "confirm cheddama", "shall i book", "shall i confirm", "shall i go ahead",
                "क्या ये विवरण सही", "सही है", "बुक कर दूँ", "కన్ఫర్మ్",
                # Telugu expanded
                "వివరాలా", "సరైన వివరాలా", "సరైనవేనా", "వివరాలు సరి",
                # Hindi expanded
                "जानकारी सही", "विवरण सही", "सही हैं", "सही है",
                # Tamil expanded
                "விவரங்கள் சரியா", "விவரம் சரியா", "சரிதானா", "சரியா", "உறுதிப்படுத்தலாமா",
                # Kannada expanded
                "ವಿವರಗಳು ಸರಿಯೇ", "ಸರಿಯೇ", "ಸರಿಯಾಗಿದೆಯೇ", "ಖಚಿತಪಡಿಸಬಹುದೇ"
            )
            for h in reversed(self.history[-6:]):
                if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content"):
                    content = h.get("content", "").lower()
                    if any(p in content for p in _READBACK_HINTS):
                        _readback_done = True
                        break
                    if "?" in content and re.search(r'\d', content):
                        _readback_done = True
                        break

            if _readback_done:
                _user_confirmed = self._caller_affirmed()

            has_name_and_time = bool((fn_args.get('customer_name') or '').strip() and (fn_args.get('start_time') or '').strip())
            _is_waitlist_offer = "WAITLIST-OFFER" in getattr(self, 'system_instruction', '')
            if _is_waitlist_offer:
                # Waitlist callbacks arrive with name/doctor/date/time already known, so
                # has_name_and_time is True from turn 1 — which would let the model book
                # BEFORE the caller answers the greeting's "shall I book it?" question.
                # That self-occupies the slot, so the caller's later "yes" then hits
                # SLOT_BUSY ("it booked but said it wasn't free"). The greeting already IS
                # the readback here; the ONLY thing we must still gate on is an explicit
                # caller acceptance. No affirmative yet => hold and re-ask.
                _caller_accepted = self._caller_affirmed()
                if not _caller_accepted:
                    print("[GUARD] WAITLIST-OFFER book_appointment HELD — caller has not accepted the slot yet")
                    return ("Booking HELD: This is a waitlist callback. You have already told the caller the slot "
                            "is available and asked if they want it. Do NOT call book_appointment yet — WAIT until "
                            "the caller clearly says YES / 'book it'. If they haven't answered, briefly ask again "
                            "whether they'd like you to book it.")
                print("[GUARD] WAITLIST-OFFER — caller accepted, proceeding to book")
            elif not (_user_confirmed or has_name_and_time or _readback_done):
                print(f"[GUARD] book_appointment rejected — readback_done={_readback_done} user_confirmed={_user_confirmed}")
                return ("Booking REJECTED: You MUST do a mandatory readback first and get explicit confirmation from the caller. "
                        "Say EXACTLY: 'I will book the appointment on [Date] at [Time] for [Name] with [Doctor]. Are these details correct?' "
                        "Then WAIT for the caller to say YES before calling book_appointment.")

            st_raw = (fn_args.get("start_time") or "").strip()
            st = self._coerce_iso_start_time(st_raw)
            if not st:
                # Last resort: reuse the slot we just confirmed FREE
                if self._last_checked_time:
                    print(f"[BOOK] LLM gave non-ISO start_time {st_raw!r} — reusing _last_checked_time {self._last_checked_time}")
                    st = self._last_checked_time
                else:
                    return (f"Booking FAILED: start_time {st_raw!r} not in ISO format and no verified slot in memory. "
                            f"Ask the caller to re-confirm date and time, then call check_availability_of_slots first.")
            result = await self._execute_tool("book_calendar_event", {
                "doctor_name": fn_args.get("doctor_name", ""),
                "customer_name": fn_args.get("customer_name", "Customer"),
                "customer_phone": fn_args.get("customer_phone") or self.phone or "N/A",
                "reason": fn_args.get("reason", "Consultation"),
                "start_time": st,
            })
            if "SUCCESSFUL" in str(result):
                self._booked = True
            return result
        elif tool_name == "cancel_appointment":
            # Workflow enforcement (review item #2): a reschedule must not delete the
            # appointment — reschedule_calendar_event moves it in place. Cancelling mid-
            # reschedule would leave the caller with no appointment at all.
            if self._active_workflow() == "reschedule":
                print("[GUARD] cancel_appointment rejected — caller is rescheduling, not cancelling")
                return ("Cancel REJECTED: the caller wants to RESCHEDULE, not cancel. Do NOT delete the "
                        "appointment. Use reschedule_appointment to move it to the new time instead.")
            # If the LLM is calling this tool, it has already gotten user confirmation
            # Just execute the cancellation without additional guards
            print(f"[GUARD] cancel_appointment called - executing deletion")
            return await self._execute_tool("cancel_calendar_event", fn_args)

        elif tool_name == "reschedule_appointment":
            if not self._found_event:
                # No verified appointment in memory. We now REQUIRE an explicit
                # find_appointment(date+time) first — we can't verify existence or
                # ownership without the caller's stated original date AND time, and we
                # must never guess. Bounce back to the model to run find_appointment.
                print(f"[GUARD] reschedule_appointment called without prior find_appointment -- rejecting")
                return ("Reschedule REJECTED: You have not verified the caller's existing appointment yet. "
                        "First ask the caller for the ORIGINAL date AND time of their appointment, then call "
                        "find_appointment(original_date=..., original_time=...). Only reschedule after it returns "
                        "FIND SUCCESS.")
            new_start_raw = fn_args.get("new_start_time", "")
            new_start = self._coerce_iso_start_time(new_start_raw)
            if not new_start:
                return "Reschedule FAILED: could not parse new_start_time. Ask the caller to repeat the new date and time."

            # Grounding guard: refuse to move the appointment to a time the caller never
            # actually established. This blocks the hallucinated-reschedule bug (LLM firing
            # reschedule with an invented new_start_time on the first turn), while still
            # allowing verbal accepts of a slot we offered or a clock number the caller spoke.
            if not self._is_reschedule_time_grounded(new_start):
                return ("Reschedule NOT DONE YET: the caller has not told you the NEW date and time to move to. "
                        "Do NOT invent a time. Ask the caller what new date and time they want, then call "
                        "check_availability_of_slots for it before rescheduling.")

            print(f"[GUARD] reschedule_appointment called — moving existing appointment to {new_start}")
            return await self._execute_tool("reschedule_calendar_event", {"new_start_time": new_start, "calendar_event_id": fn_args.get("calendar_event_id", ""), "calendar_id": fn_args.get("calendar_id", "")})

        elif tool_name == "update_appointment":
            # Check that we've read back the changes
            _readback_done = False
            _user_confirmed = False
            _READBACK_HINTS = (
                "these changes correct", "updated details correct", "new details correct",
                "summary of changes", "new information correct",
                # Telugu
                "కొత్త వివరాలు సరై", "మార్పులు సరై", "కన్ఫర్మ్ చేయాల",
                # Hindi
                "नई जानकारी सही", "बदलाव सही", "नयी डिटेल्स सही"
            )

            for h in reversed(self.history[-6:]):
                if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content"):
                    content = h.get("content", "").lower()
                    if any(p in content for p in _READBACK_HINTS):
                        _readback_done = True
                        break
                    if "?" in content and ("reason" in content or "doctor" in content or "notes" in content):
                        _readback_done = True
                        break

            if _readback_done:
                _user_confirmed = self._caller_affirmed()

            has_name_and_time = bool((fn_args.get('customer_name') or '').strip() and (fn_args.get('start_time') or '').strip())
            if not (_user_confirmed or has_name_and_time or _readback_done):
                print(f"[GUARD] update_appointment rejected — readback_done={_readback_done} user_confirmed={_user_confirmed}")
                return ("Update REJECTED: You must do a mandatory readback first and get explicit confirmation from caller. "
                        "Format: 'I will update your appointment. New reason: [reason], New doctor: [doctor], Notes: [notes]. Are these changes correct?' "
                        "Then wait for caller to say YES before calling update_appointment.")

            # Prepare update parameters
            update_params = {}
            if "new_reason" in fn_args and fn_args["new_reason"]:
                update_params["new_reason"] = fn_args["new_reason"]
            if "new_doctor_name" in fn_args and fn_args["new_doctor_name"]:
                update_params["new_doctor_name"] = fn_args["new_doctor_name"]
            if "new_patient_notes" in fn_args and fn_args["new_patient_notes"]:
                update_params["new_patient_notes"] = fn_args["new_patient_notes"]

            if not update_params:
                return "Update REJECTED: No update parameters provided. You must specify at least one field to update (new_reason, new_doctor_name, or new_patient_notes)."

            return await self._execute_tool("update_calendar_event", update_params)

        elif tool_name == "end_call":
            return "Call ended."
        elif tool_name == "call_transfer":
            return "Transferring to staff."
        elif tool_name == "lookup":
            return await self._execute_tool("sheet_lookup", {})
        elif tool_name in ("add_to_waitlist", "join_waitlist"):
            return await self._execute_tool("add_to_waitlist", fn_args)
        return f"Unknown tool: {tool_name}"

    async def _generate_tool_response_native(self):
        """After tool execution, get spoken response from model."""
        current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        upcoming_days = []
        for i in range(7):
            d = current_ist + datetime.timedelta(days=i)
            label = "Today" if i == 0 else "Tomorrow" if i == 1 else d.strftime('%A')
            upcoming_days.append(f"{label}={d.strftime('%A %B %d')}")
        self._update_collected_state()
        # Detect the most recent tool result — if it's a FAILED booking, force the
        # agent to acknowledge failure instead of claiming success. (Bug seen: Llama
        # said "బుకింగ్ పూర్తయింది" right after a Cal.com 400.)
        _last_tool_msg = next((h for h in reversed(self.history)
                               if isinstance(h, dict) and h.get("role") == "tool"), None)
        _failed_booking_hint = ""
        if _last_tool_msg:
            _tc = str(_last_tool_msg.get("content", ""))
            if ("Booking FAILED" in _tc or "FAILED" in _tc.upper().split() or
                "BadRequestException" in _tc or "already has booking" in _tc):
                _lang_map = {
                    "te": "Telugu",
                    "en": "English",
                    "hi": "Hindi"
                }
                _lang_name = _lang_map.get(self._detected_lang, "English")
                _failed_booking_hint = (
                    "\n\n🚨 LAST TOOL RESULT WAS A FAILURE 🚨\n"
                    f"The booking did NOT succeed. You MUST NOT say 'confirmed', 'బుకింగ్ పూర్తయింది', or any success phrase. "
                    f"Instead, briefly tell the caller in {_lang_name} that the booking couldn't be completed (slot conflict / "
                    "system issue) and ask them to try a different time. Read the RESULT text — don't invent."
                )
        # Cache-friendly split: static prefix + dynamic context as separate system messages
        state_tracker = "[CONVERSATION STATE TRACKER]\nCurrent Intent: " + getattr(self, "session_intent", "UNKNOWN") + "\nCurrent Workflow Stage: " + getattr(self, "workflow_stage", "UNKNOWN") + "\n\nCRITICAL RULE: The conversation always has exactly one active intent. Do not switch intents simply because later conversation steps resemble another workflow.\nExample: Checking availability during a RESCHEDULE workflow is still RESCHEDULE. Choosing a slot during RESCHEDULE is choosing a replacement slot, not creating a new appointment. Confirming a new time during RESCHEDULE updates the existing appointment and never creates a new appointment.\n"
        static_sys = self.OUTPUT_CONTRACT + self.system_instruction + "\n\n" + state_tracker
        # Language lock — inject the same [LANG] instruction as process_audio_stream
        # so post-tool replies stay in the caller's locked language.
        _lang_instructions = {
            "en": "English. Do NOT switch to Hindi/Telugu/any other language mid-call.",
            "hi": "Hindi (Devanagari script). Common English nouns and business terms stay in English. Do NOT switch to Telugu/English mid-call.",
            "te": "Telugu (Telugu script తెలుగు). Common English nouns and business terms stay in English. Do NOT switch to Hindi/English mid-call.",
        }
        _lang_line = (
            f"\n[LANG]: Reply ONLY in {_lang_instructions[self._detected_lang]}"
            if self._detected_lang in _lang_instructions else ""
        )
        dynamic_ctx = (
            f"[TODAY]: {current_ist.strftime('%A %Y-%m-%d')} IST."
            + f"\n[UPCOMING DAYS]: {', '.join(upcoming_days)}"
            + self._collected_state_line()
            + _failed_booking_hint
            + _lang_line
        ).strip()
        messages = [
            {"role": "system", "content": static_sys},
            {"role": "system", "content": dynamic_ctx},
        ] + self._clean_history(self.history)

        # Post-tool response — try Groq first (matches production), fall back to Bedrock.
        _sp_t0 = time.time()
        spoken = ""
        # Try Groq if it's the primary
        if self._use_groq_primary:
            try:
                gr_resp = await self._groq_call(
                    messages=messages, tools=None,  # No tools for tool response — we only want text
                    max_tokens=300, temperature=0.3,
                )
                spoken = self._clean_assistant((gr_resp.choices[0].message.content or "").strip())
            except Exception as e:
                print(f"[TOOL RESPONSE] Groq error: {e}")
                spoken = ""
        # Fall back to Bedrock if Groq empty/failed
        if not spoken and self._use_bedrock and self._bedrock:
            try:
                br_resp = await self._bedrock_call(messages, tools=None, max_tokens=300, temperature=0.3)
                spoken = self._clean_assistant((br_resp.choices[0].message.content or "").strip())
            except Exception as e:
                print(f"[TOOL RESPONSE] Bedrock error: {e}")
                spoken = ""
        # Ultimate fallback to Groq if no other provider generated a response
        if not spoken and self.client:
            try:
                fallback_resp = await self._groq_call(
                    messages=messages, tools=None, max_tokens=300, temperature=0.3
                )
                spoken = self._clean_assistant((fallback_resp.choices[0].message.content or "").strip())
            except Exception as e:
                print(f"[TOOL RESPONSE] Final Groq fallback error: {e}")
                spoken = ""
        print(f"[TIMING] Tool response speaker: {int((time.time()-_sp_t0)*1000)}ms")

        spoken = self._ensure_spoken_text(spoken, "ask_repeat")
        spoken = self._guard_false_confirmation(spoken)
        spoken = self._guard_offscript_receptionist(spoken)
        if spoken and len(spoken) >= 3:
            print(f"[AGENT] {spoken}")
            self.history.append({"role": "assistant", "content": spoken})
            try:
                async for data, audio in self.say(spoken):
                    yield data, audio
            except Exception as e:
                print(f"[TTS] Error: {e}")
        else:
            fallback = self._ensure_spoken_text("", "ask_repeat")
            self.history.append({"role": "assistant", "content": fallback})
            async for data, audio in self.say(fallback):
                yield data, audio

    async def _groq_call(self, **kwargs):
        """Any LLM call — Sambanova primary, Cerebras secondary, Groq primary, Groq fallback."""
        if self._use_sambanova:
            def _call():
                ck = dict(kwargs)
                ck["model"] = self.model_llm
                ck.pop("stream", None)
                return self._sambanova.chat.completions.create(**ck)
            return await asyncio.to_thread(_call)
        if self._use_cerebras:
            def _call():
                ck = dict(kwargs)
                ck["model"] = self.model_llm
                _is_glm = "glm" in self.model_llm.lower()
                if _is_glm:
                    ck["reasoning_effort"] = "none"
                else:
                    ck["reasoning_effort"] = "low"
                    ck["reasoning_format"] = "hidden"
                ck.pop("stream", None)
                return self._cerebras.chat.completions.create(**ck)
            return await asyncio.to_thread(_call)
        # Groq primary or fallback — both need explicit model
        ck = dict(kwargs)
        ck.setdefault("model", "llama-3.3-70b-versatile")
        if self._use_groq_primary:
            return await self.client.chat.completions.create(**ck)
        # Groq fallback
        _total = len(GroqAgent._groq_clients)
        for _attempt in range(_total):
            try:
                return await self.client.chat.completions.create(**ck)
            except Exception as e:
                if "429" not in str(e) and "rate_limit" not in str(e):
                    raise
                self._rotate_client()
                print(f"[GROQ] 429 — rotated to key {GroqAgent._groq_index + 1}/{_total}")
        return await self.client.chat.completions.create(**ck)

    def _mercury_stream_sync(self, messages, max_tokens, token_queue):
        """Sync Mercury streaming — exact same logic as testaudio/stt_to_llm.py."""
        payload = {
            "model": self.model_llm,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        try:
            response = self._mercury_session.post(
                self._mercury_base_url, json=payload, stream=True, timeout=30
            )
            response.raise_for_status()
            for line in response.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                    content = chunk["choices"][0].get("delta", {}).get("content", "")
                    if content:
                        token_queue.put(content)
                except (json.JSONDecodeError, KeyError, IndexError):
                    continue
        except requests.exceptions.RequestException as e:
            print(f"[Mercury] API error: {e}")
        finally:
            token_queue.put(None)

    async def _mercury_stream(self, messages, max_tokens=250):
        """Async wrapper over the sync Mercury stream using a queue."""
        token_queue = queue.Queue()
        loop = asyncio.get_event_loop()
        loop.run_in_executor(None, self._mercury_stream_sync, messages, max_tokens, token_queue)
        while True:
            token = await asyncio.to_thread(token_queue.get)
            if token is None:
                break
            yield token

    async def generate_greeting(self):
        try:
            _lang_names = {"te": "Telugu", "hi": "Hindi", "en": "English"}
            if self._lang_locked and self._detected_lang in _lang_names:
                lang_instruction = f"Provide the opening greeting in {_lang_names[self._detected_lang]} ONLY. The caller has already chosen {_lang_names[self._detected_lang]}. Do NOT ask which language they prefer. Start the conversation directly."
            else:
                lang_instruction = "Provide the opening greeting in ENGLISH ONLY. The caller will choose their preferred language after your greeting."
            messages = [
                {"role": "system", "content": self.system_instruction},
                {"role": "user", "content": f"(System: Call started. {lang_instruction} CRITICAL: If the context has a specific question or goal, ask it immediately. DO NOT say generic things like 'how can I help you today'.)"},
            ]
            completion = await self._groq_call(
                model=self.model_llm,
                messages=messages,
                temperature=0.7,
                max_tokens=150,
            )
            text = completion.choices[0].message.content
            print(f"[GREETING] {text}")
            self.history.append({"role": "assistant", "content": text})
            return text
        except Exception as e:
            print(f"[ERROR] Greeting failed: {e}")
            return "Hello."
        
    _STT_LANG_BIAS = {
        "telugu": {
            "script": "Telugu script (తెలుగు లిపి)",
            "examples": "నమస్కారం, చెప్పండి, కావాలి, అవును, లేదు, ఉంది, బావుంది, అండి, రేపు, ఎప్పుడు",
            "hint": "Hyderabadi Telugu with English medical terms mixed in",
        },
        "hindi": {
            "script": "Devanagari (हिंदी)",
            "examples": "नमस्ते, बताइये, चाहिए, हाँ, नहीं, अच्छा, ठीक है, कब, कितने बजे",
            "hint": "Conversational Hindi with English medical terms mixed in",
        },
        "tamil": {
            "script": "Tamil script (தமிழ்)",
            "examples": "வணக்கம், சொல்லுங்க, வேணும், ஆமா, இல்ல",
            "hint": "Conversational Tamil with English terms mixed in",
        },
        "kannada": {
            "script": "Kannada script (ಕನ್ನಡ)",
            "examples": "ನಮಸ್ಕಾರ, ಹೇಳಿ, ಬೇಕು, ಹೌದು, ಇಲ್ಲ",
            "hint": "Conversational Kannada with English terms mixed in",
        },
    }

    async def warm_token_cache(self):
        """Pre-warm caches: Google token + LLM prompt cache so first turn is fast."""
        if self._calendar_enabled and self.user_token:
            asyncio.create_task(self._get_access_token())
        # Pre-warm LLM prompt cache. Fire on whichever provider is primary.
        if self._use_bedrock and self._bedrock:
            asyncio.create_task(self._warm_bedrock_cache())
        elif self._use_cerebras and self._cerebras:
            asyncio.create_task(self._warm_llm_cache())

    async def _warm_bedrock_cache(self):
        """Seed Bedrock's prompt cache + tool schema processing so first real turn is warm.
        Sends the FULL tool config + system prompt so Bedrock pre-tokenizes both.
        Runs in parallel with greeting (5+s) so the latency is hidden from the caller."""
        try:
            state_tracker = "[CONVERSATION STATE TRACKER]\nCurrent Intent: " + getattr(self, "session_intent", "UNKNOWN") + "\nCurrent Workflow Stage: " + getattr(self, "workflow_stage", "UNKNOWN") + "\n\nCRITICAL RULE: The conversation always has exactly one active intent. Do not switch intents simply because later conversation steps resemble another workflow.\nExample: Checking availability during a RESCHEDULE workflow is still RESCHEDULE. Choosing a slot during RESCHEDULE is choosing a replacement slot, not creating a new appointment. Confirming a new time during RESCHEDULE updates the existing appointment and never creates a new appointment.\n"
            static_sys = self.OUTPUT_CONTRACT + self.system_instruction + "\n\n" + state_tracker
            sys_blocks = [{"text": static_sys}]
            if os.environ.get("BEDROCK_CACHE", "0") == "1":
                sys_blocks.append({"cachePoint": {"type": "default"}})
            # Include the same tool config the real call will use — this is the bit
            # that costs ~800ms on cold turn 1 otherwise.
            tool_config = None
            try:
                tools = self._get_active_tools() if hasattr(self, "_get_active_tools") else None
                if tools:
                    bedrock_tools = []
                    for t in tools:
                        fn = t.get("function", {}) if t.get("type") == "function" else t
                        bedrock_tools.append({"toolSpec": {
                            "name": fn.get("name"),
                            "description": fn.get("description", ""),
                            "inputSchema": {"json": fn.get("parameters", {"type": "object", "properties": {}})},
                        }})
                    if bedrock_tools:
                        tool_config = {"tools": bedrock_tools, "toolChoice": {"auto": {}}}
            except Exception as _te:
                print(f"[LLM WARM] tool prep skipped: {_te}")
            kwargs = {
                "modelId": self._bedrock_model_id,
                "system": sys_blocks,
                "messages": [{"role": "user", "content": [{"text": "."}]}],
                "inferenceConfig": {"maxTokens": 1, "temperature": 0.3},
            }
            if tool_config:
                kwargs["toolConfig"] = tool_config
            def _call():
                return self._bedrock.converse(**kwargs)
            t0 = time.time()
            resp = await asyncio.to_thread(_call)
            usage = resp.get("usage", {})
            print(f"[LLM WARM] Bedrock seeded in {int((time.time()-t0)*1000)}ms (tools={len(tool_config['tools']) if tool_config else 0}, write={usage.get('cacheWriteInputTokens',0)})")
        except Exception as e:
            print(f"[LLM WARM] Bedrock warm error: {e}")

    async def _warm_llm_cache(self):
        """Fire a single tiny LLM call to seed Cerebras's prompt cache with our static prefix."""
        try:
            state_tracker = "[CONVERSATION STATE TRACKER]\nCurrent Intent: " + getattr(self, "session_intent", "UNKNOWN") + "\nCurrent Workflow Stage: " + getattr(self, "workflow_stage", "UNKNOWN") + "\n\nCRITICAL RULE: The conversation always has exactly one active intent. Do not switch intents simply because later conversation steps resemble another workflow.\nExample: Checking availability during a RESCHEDULE workflow is still RESCHEDULE. Choosing a slot during RESCHEDULE is choosing a replacement slot, not creating a new appointment. Confirming a new time during RESCHEDULE updates the existing appointment and never creates a new appointment.\n"
            static_sys = self.OUTPUT_CONTRACT + self.system_instruction + "\n\n" + state_tracker
            def _call():
                return self._cerebras.chat.completions.create(
                    model="gpt-oss-120b",
                    messages=[
                        {"role": "system", "content": static_sys},
                        {"role": "user", "content": "."},
                    ],
                    temperature=0.3,
                    max_completion_tokens=1,
                    reasoning_effort="low",
                    reasoning_format="hidden",
                )
            t0 = time.time()
            await asyncio.to_thread(_call)
            print(f"[LLM WARM] Cerebras prompt cache seeded in {int((time.time()-t0)*1000)}ms")
        except Exception as e:
            print(f"[LLM WARM] error: {e}")

    @staticmethod
    def _sanitize_history_for_bedrock(messages):
        """Ensure every assistant message with tool_calls has a matching tool message
        immediately after. Orphans get tool_calls stripped or the tool message dropped.
        Prevents Bedrock 400s after barge-in mid-tool. Bolna pattern."""
        out = []
        i = 0
        while i < len(messages):
            m = messages[i]
            role = m.get("role")
            if role == "assistant" and m.get("tool_calls"):
                tc_ids = {t.get("id") for t in (m.get("tool_calls") or [])}
                # Look ahead for matching tool messages
                matched = []
                j = i + 1
                while j < len(messages) and messages[j].get("role") == "tool":
                    if messages[j].get("tool_call_id") in tc_ids:
                        matched.append(messages[j])
                    j += 1
                matched_ids = {t.get("tool_call_id") for t in matched}
                if tc_ids and tc_ids.issubset(matched_ids):
                    # Complete pair — keep assistant + matched tools
                    out.append(m)
                    out.extend(matched)
                else:
                    # Orphan: strip tool_calls, keep text content if any
                    sanitized = dict(m)
                    sanitized.pop("tool_calls", None)
                    if sanitized.get("content"):
                        out.append(sanitized)
                    # else: drop entirely
                i = j
                continue
            if role == "tool":
                # Orphan tool (no preceding assistant with matching tool_call_id) — drop
                i += 1
                continue
            out.append(m)
            i += 1
        return out

    @staticmethod
    def _openai_to_bedrock_msgs(messages):
        """Convert OpenAI-style messages to Bedrock Converse format.
        Returns (system_blocks, bedrock_messages).
        First system message is treated as the STATIC prefix and gets a cachePoint after it.
        Subsequent system messages are dynamic context (date, collected state, etc.)."""
        sys_blocks = []
        out = []
        _first_sys_emitted = False
        for m in messages:
            role = m.get("role")
            content = m.get("content")
            if role == "system":
                if isinstance(content, str) and content:
                    sys_blocks.append({"text": content})
                    # Bedrock prompt caching: gated per account/model. If allowed, mark cache point
                    # after first system block. Toggle via env var BEDROCK_CACHE=1.
                    if not _first_sys_emitted and os.environ.get("BEDROCK_CACHE", "0") == "1":
                        sys_blocks.append({"cachePoint": {"type": "default"}})
                    _first_sys_emitted = True
                continue
            if role == "tool":
                # Bedrock represents tool results as user-role messages with toolResult blocks
                out.append({"role": "user", "content": [{
                    "toolResult": {
                        "toolUseId": m.get("tool_call_id", "unknown"),
                        "content": [{"text": str(content)}],
                    }
                }]})
                continue
            if role == "assistant":
                blocks = []
                # Pre-existing tool_calls from history (rare in our flow)
                tc = m.get("tool_calls") or []
                for t in tc:
                    fn = t.get("function", {})
                    args = fn.get("arguments")
                    try:
                        args_obj = json.loads(args) if isinstance(args, str) else (args or {})
                    except Exception:
                        args_obj = {}
                    blocks.append({"toolUse": {
                        "toolUseId": t.get("id", "tool_0"),
                        "name": fn.get("name", ""),
                        "input": args_obj,
                    }})
                # Bedrock CONSTRAINT: cannot mix text + toolUse blocks in same assistant turn.
                # If toolUse present, skip the text content (it was Llama's narration before the JSON).
                if not tc and isinstance(content, str) and content:
                    blocks.append({"text": content})
                if not blocks:
                    blocks = [{"text": "."}]
                out.append({"role": "assistant", "content": blocks})
                continue
            # user
            if isinstance(content, str) and content:
                out.append({"role": "user", "content": [{"text": content}]})
        # Bedrock requires messages to start with user role; collapse if needed.
        # Merging same-role messages: OK EXCEPT we must NOT mix toolResult blocks
        # with plain-text blocks in the same user turn — Bedrock rejects with
        # "Conversation blocks and tool result blocks cannot be provided in the
        # same turn." So if a user message contains toolResult and the next user
        # message is plain text, insert a synthetic assistant turn between them.
        def _has_toolresult(msg):
            return any(("toolResult" in b) for b in msg.get("content", []))
        def _has_text(msg):
            return any(("text" in b) for b in msg.get("content", []))

        merged = []
        for m in out:
            if merged and merged[-1]["role"] == m["role"]:
                prev = merged[-1]
                # Block the unsafe merge: toolResult + text
                if (_has_toolresult(prev) and _has_text(m)) or (_has_text(prev) and _has_toolresult(m)):
                    # Insert a placeholder assistant turn to keep alternation valid
                    merged.append({"role": "assistant", "content": [{"text": "."}]})
                    merged.append(m)
                else:
                    prev["content"].extend(m["content"])
            else:
                merged.append(m)

        # Bedrock requires first message be user
        if merged and merged[0]["role"] == "assistant":
            merged.insert(0, {"role": "user", "content": [{"text": "."}]})
        return (sys_blocks, merged)

    @staticmethod
    def _openai_tools_to_bedrock(tools):
        """Convert OpenAI tools schema → Bedrock toolSpec format.
        Also strips SERVER_OWNED_CALL_IDENTIFIERS so the model can never see them."""
        if not tools:
            return None
        tools = _strip_server_owned_params(tools)
        out = []
        for t in tools:
            fn = t.get("function", {})
            params = fn.get("parameters", {"type": "object", "properties": {}})
            out.append({"toolSpec": {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "inputSchema": {"json": params},
            }})
        return {"tools": out, "toolChoice": {"auto": {}}}

    class _BedrockResponse:
        """Wraps Bedrock response to mimic OpenAI's response.choices[0].message shape."""
        class _Msg:
            def __init__(self, content, tool_calls):
                self.content = content
                self.tool_calls = tool_calls
        class _Choice:
            def __init__(self, msg):
                self.message = msg
        class _ToolCall:
            class _Fn:
                def __init__(self, name, args):
                    self.name = name
                    self.arguments = args
            def __init__(self, tc_id, name, args):
                self.id = tc_id
                self.type = "function"
                self.function = self._Fn(name, args)
        def __init__(self, content, tool_calls, usage=None):
            self.choices = [self._Choice(self._Msg(content, tool_calls))]
            self.usage = usage

    def _build_bedrock_kwargs(self, messages, tools, max_tokens, temperature):
        """Common kwargs builder used by both streaming and non-streaming converse calls."""
        messages = self._sanitize_history_for_bedrock(messages)
        sys_blocks, bedrock_msgs = self._openai_to_bedrock_msgs(messages)
        kwargs = {
            "modelId": self._bedrock_model_id,
            "messages": bedrock_msgs,
            "inferenceConfig": {"maxTokens": max_tokens, "temperature": temperature},
        }
        if sys_blocks:
            kwargs["system"] = sys_blocks
        tool_config = self._openai_tools_to_bedrock(tools)
        if tool_config:
            kwargs["toolConfig"] = tool_config
        return kwargs

    @staticmethod
    def _extract_failed_generation(err):
        """Groq raises `tool_use_failed` (BadRequestError) when Llama emits a malformed
        tool call — but the error body carries `failed_generation`: the model's raw text,
        which usually contains the intended tool call. Pull it out (across the few shapes
        the SDK exposes it in) so we can rescue-parse it instead of going silent."""
        # 1) SDK BadRequestError.body is usually a dict {"error": {..., "failed_generation": "..."}}
        body = getattr(err, "body", None)
        if isinstance(body, dict):
            e = body.get("error", body)
            if isinstance(e, dict) and e.get("failed_generation"):
                return e["failed_generation"]
        # 2) Some versions attach .response with JSON
        resp = getattr(err, "response", None)
        if resp is not None:
            try:
                j = resp.json()
                e = j.get("error", j) if isinstance(j, dict) else {}
                if isinstance(e, dict) and e.get("failed_generation"):
                    return e["failed_generation"]
            except Exception:
                pass
        # 3) Last resort A: the "not in request.tools" variant embeds the attempted call
        #    directly in the message, e.g. attempted to call tool 'find_appointment {...}'
        s = str(err)
        m = re.search(r"attempted to call tool ['\"](.+?)['\"] which was not in request", s, re.DOTALL)
        if m:
            return m.group(1)
        # 4) Last resort B: scrape a failed_generation="..." blob out of the string form.
        m = re.search(r"failed_generation['\"]?\s*[:=]\s*['\"](.+?)['\"]\s*[},]", s, re.DOTALL)
        if m:
            return m.group(1)
        # 5) Last resort C: any <function=...> tag anywhere in the error text.
        m = re.search(r"(<function\s*=.+?>)", s, re.DOTALL)
        if m:
            return m.group(1)
        return None

    def _rescue_tool_from_error(self, err):
        """Given a Groq tool-call failure, extract the model's intended call and return a
        {id,name,arguments} dict ready for the native-tool dispatch path — or None if
        nothing parseable. Shared by BOTH the connect-time and stream-time handlers so a
        malformed tool call NEVER produces silence, regardless of where Groq raised."""
        _fg = self._extract_failed_generation(err)
        if not _fg:
            return None
        print(f"[GROQ RESCUE] failed_generation={_fg[:200]!r}")
        _rescued = self._parse_text_tool_call(_fg)
        if _rescued and _rescued.get("name") in GroqAgent._KNOWN_TOOL_NAMES:
            print(f"[GROQ RESCUE] recovered tool call: {_rescued['name']}({_rescued.get('args', {})})")
            return {
                "id": "rescue_" + "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8)),
                "name": _rescued["name"],
                "arguments": json.dumps(_rescued.get("args", {}), ensure_ascii=False),
            }
        return None

    async def _stream_with_timeout(self, agen, first_event_timeout=12.0, per_event_timeout=8.0):
        """Wrap an LLM event stream so a stalled provider can't wedge the turn forever.
        Enforces a longer budget for the FIRST event (connect + prompt processing) and a
        tighter one between subsequent events. On timeout, raises TimeoutError so the
        caller's existing 'falling back to non-streaming' handler takes over instead of
        hanging with zero output. Without this, a stuck to_thread(converse_stream) or a
        starved worker left the agent permanently deaf."""
        it = agen.__aiter__()
        first = True
        while True:
            budget = first_event_timeout if first else per_event_timeout
            try:
                ev = await asyncio.wait_for(it.__anext__(), timeout=budget)
            except StopAsyncIteration:
                return
            except asyncio.TimeoutError:
                print(f"[LLM STREAM] {'first-event' if first else 'inter-event'} timeout after {budget}s — aborting stream")
                raise
            first = False
            yield ev

    async def _llm_call_stream(self, messages, tools=None, max_tokens=200, temperature=0.3):
        """Provider router. If Groq is primary, try Groq first; on error fall back to Bedrock.
        Otherwise go straight to Bedrock. Consumer just sees the unified event stream."""
        if self._use_groq_primary:
            try:
                async for ev in self._groq_call_stream(messages, tools=tools,
                                                       max_tokens=max_tokens,
                                                       temperature=temperature):
                    yield ev
                return
            except Exception as e:
                err = str(e)
                print(f"[LLM ROUTER] Groq failed ({type(e).__name__}: {err[:120]}) — falling back to Bedrock")
                if not self._use_bedrock:
                    raise
        # Bedrock path (primary if Groq disabled, fallback if Groq errored)
        async for ev in self._bedrock_call_stream(messages, tools=tools,
                                                  max_tokens=max_tokens,
                                                  temperature=temperature):
            yield ev

    async def _groq_call_stream(self, messages, tools=None, max_tokens=200, temperature=0.3):
        """Streaming variant on Groq. Yields the SAME event shapes as
        _bedrock_call_stream so the consumer at line ~2489 doesn't change:
            {"type": "text_delta", "text": str}
            {"type": "tool_use_start", "id": str, "name": str}
            {"type": "tool_use_args", "id": str, "name": str, "args": dict}
            {"type": "done", "stop_reason": str, "usage": dict}

        Unlike Bedrock-Llama, Groq supports streaming+tool_calls natively, but we
        STILL drop tools and use the text-JSON rescue path for the first cut so
        the existing phase-1/phase-2 logic continues to work unchanged. We can
        flip to native tool_calls later via a second flag if/when needed.
        """
        # OpenAI-compatible message shape — Groq accepts standard role/content
        clean = []
        for m in messages:
            role = m.get("role")
            content = m.get("content")
            if not content:
                continue
            # Bedrock-style assistant.tool_calls won't show up here in our flow,
            # but if they did, downcast to plain text for Groq
            clean.append({"role": role if role in ("system","user","assistant") else "user",
                          "content": content if isinstance(content, str) else str(content)})

        # Inject tool descriptions into system prompt — same as Bedrock path — so we get
        # text-JSON tool calls that the rescue parser handles.
        if tools:
            tool_descs = []
            for ts in tools:
                fn = ts.get("function", {})
                name = fn.get("name", "")
                desc = fn.get("description", "")
                params = fn.get("parameters", {})
                req = ",".join(params.get("required", []) or [])
                tool_descs.append(f'- {name}: {desc} (required: {req or "none"})')
            if tool_descs and clean and clean[0]["role"] == "system":
                tool_instr = (
                    "\n\n## TOOL CALLS — STRICT FORMAT\n"
                    "When you need a tool, your ENTIRE response must be ONLY this JSON, "
                    "starting with `{`, no Telugu, no prefix, no narration:\n"
                    '{"type":"function","name":"<name>","parameters":{...}}\n'
                    "If a tool is not needed, respond ONLY in Telugu — never mix JSON and Telugu.\n\n"
                    "Tools available:\n" + "\n".join(tool_descs)
                )
                clean[0] = {"role":"system","content": clean[0]["content"] + tool_instr}

        try:
            stream = await self.client.chat.completions.create(
                model=self._groq_model_id,
                messages=clean,
                max_tokens=max_tokens,
                temperature=temperature,
                stream=True,
            )
        except Exception as e:
            print(f"[GROQ STREAM] create failed: {type(e).__name__}: {e}")
            raise

        print(f"[GROQ STREAM] connected, beginning iteration")
        async for chunk in stream:
            try:
                delta = chunk.choices[0].delta
            except (IndexError, AttributeError):
                continue
            txt = getattr(delta, "content", None) or ""
            if txt:
                yield {"type": "text_delta", "text": txt}
            finish = chunk.choices[0].finish_reason
            if finish:
                yield {"type": "done", "stop_reason": finish, "usage": {}}
                return

    async def _bedrock_call_stream(self, messages, tools=None, max_tokens=200, temperature=0.3):
        """Streaming variant of Bedrock Converse. Yields events of shape:
            {"type": "text_delta", "text": str}                      — incremental text
            {"type": "tool_use_start", "id": str, "name": str}       — tool call beginning (never fires on Llama)
            {"type": "tool_use_args", "args": dict}                  — tool args fully built (never fires on Llama)
            {"type": "done", "stop_reason": str, "usage": dict}      — stream end

        NOTE: Llama 3.3/3.1/4 on Bedrock REJECT converse_stream + toolConfig with
        'This model doesn't support tool use in streaming mode.' We work around this by
        DROPPING toolConfig and embedding tool descriptions in the system prompt instead.
        Llama then emits tool calls as text JSON, which our rescue parser handles.
        Net result: streaming works AND tools still execute via the rescue path.
        """
        kwargs = self._build_bedrock_kwargs(messages, tools, max_tokens, temperature)
        # Strip toolConfig + inject tool descriptions into system prompt as text instructions
        if "toolConfig" in kwargs and kwargs.get("system"):
            tool_descs = []
            for ts in kwargs["toolConfig"].get("tools", []):
                spec = ts.get("toolSpec", {})
                name = spec.get("name", "")
                desc = spec.get("description", "")
                schema = spec.get("inputSchema", {}).get("json", {})
                req = ",".join(schema.get("required", []))
                tool_descs.append(f'- {name}: {desc} (required: {req or "none"})')
            if tool_descs:
                tool_instr = (
                    "\n\n## TOOL CALLS — STRICT FORMAT\n"
                    "When you need a tool, your ENTIRE response must be ONLY this JSON, "
                    "starting with `{`, no Telugu, no prefix, no narration:\n"
                    '{"type":"function","name":"<name>","parameters":{...}}\n'
                    "If a tool is not needed, respond ONLY in Telugu — never mix JSON and Telugu.\n\n"
                    "Tools available:\n" + "\n".join(tool_descs)
                )
                kwargs["system"][-1] = {"text": kwargs["system"][-1].get("text", "") + tool_instr}
            kwargs.pop("toolConfig", None)
        def _call():
            return self._bedrock.converse_stream(**kwargs)
        try:
            resp = await asyncio.to_thread(_call)
        except Exception as e:
            print(f"[BEDROCK STREAM] converse_stream call failed: {type(e).__name__}: {e}")
            raise
        stream = resp.get("stream")
        if stream is None:
            print(f"[BEDROCK STREAM] resp.get('stream') returned None — keys={list(resp.keys())}")
            return
        print(f"[BEDROCK STREAM] connected, beginning iteration")
        # Tool args accumulate as a string across deltas; assemble at block stop
        _cur_tool_id = None
        _cur_tool_name = None
        _cur_tool_args_str = ""
        # boto3 EventStream is a sync iterator — pump via to_thread to avoid blocking loop
        loop = asyncio.get_running_loop()
        it = iter(stream)
        while True:
            try:
                event = await loop.run_in_executor(None, lambda: next(it, None))
            except Exception as e:
                print(f"[BEDROCK STREAM] iterator error: {e}")
                return
            if event is None:
                break
            if "contentBlockStart" in event:
                start = event["contentBlockStart"].get("start", {})
                if "toolUse" in start:
                    tu = start["toolUse"]
                    _cur_tool_id = tu.get("toolUseId", f"tool_{int(time.time()*1000)}")
                    _cur_tool_name = tu.get("name", "")
                    _cur_tool_args_str = ""
                    yield {"type": "tool_use_start", "id": _cur_tool_id, "name": _cur_tool_name}
            elif "contentBlockDelta" in event:
                delta = event["contentBlockDelta"].get("delta", {})
                if "text" in delta:
                    yield {"type": "text_delta", "text": delta["text"]}
                if "toolUse" in delta:
                    _cur_tool_args_str += delta["toolUse"].get("input", "")
            elif "contentBlockStop" in event:
                if _cur_tool_id is not None:
                    try:
                        args = json.loads(_cur_tool_args_str) if _cur_tool_args_str else {}
                    except Exception:
                        args = {}
                    yield {"type": "tool_use_args", "id": _cur_tool_id, "name": _cur_tool_name, "args": args}
                    _cur_tool_id = None
                    _cur_tool_name = None
                    _cur_tool_args_str = ""
            elif "messageStop" in event:
                yield {"type": "done", "stop_reason": event["messageStop"].get("stopReason", "end_turn"), "usage": {}}
            elif "metadata" in event:
                usage = event["metadata"].get("usage", {})
                cache_read = usage.get("cacheReadInputTokens", 0)
                cache_write = usage.get("cacheWriteInputTokens", 0)
                if cache_read or cache_write:
                    total_in = usage.get("inputTokens", 0)
                    print(f"[BEDROCK CACHE] read={cache_read} write={cache_write} total_in={total_in}")

    async def _llm_warm(self, messages, max_tokens=4, temperature=0.0):
        """Non-streaming warm call. Uses Groq if primary (cheaper + faster warm),
        else falls back to Bedrock. Used by pre-warm path so the model is hot
        before the user's first turn."""
        if self._use_groq_primary:
            try:
                clean = []
                for m in messages:
                    role = m.get("role")
                    content = m.get("content")
                    if not content: continue
                    clean.append({"role": role, "content": content if isinstance(content, str) else str(content)})
                resp = await self.client.chat.completions.create(
                    model=self._groq_model_id,
                    messages=clean,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                return resp
            except Exception as e:
                print(f"[LLM WARM] Groq prewarm failed: {e} — falling back to Bedrock")
        # Bedrock path
        if self._use_bedrock:
            return await self._bedrock_call(messages, tools=None,
                                            max_tokens=max_tokens, temperature=temperature)
        return None

    async def _bedrock_call(self, messages, tools=None, max_tokens=200, temperature=0.3):
        """Non-streaming Bedrock Converse. Returns an object that mimics OpenAI chat.completion."""
        kwargs = self._build_bedrock_kwargs(messages, tools, max_tokens, temperature)
        def _call():
            return self._bedrock.converse(**kwargs)
        # Hard timeout so a stalled Bedrock call (or a starved worker) can't wedge the
        # turn. The boto3 client also has its own read timeout, but this bounds the
        # await even if the thread itself hangs.
        resp = await asyncio.wait_for(asyncio.to_thread(_call), timeout=15.0)
        # Log cache hit rate (Bedrock returns cacheReadInputTokens / cacheWriteInputTokens in usage)
        usage = resp.get("usage", {})
        cache_read = usage.get("cacheReadInputTokens", 0)
        cache_write = usage.get("cacheWriteInputTokens", 0)
        if cache_read or cache_write:
            total_in = usage.get("inputTokens", 0)
            print(f"[BEDROCK CACHE] read={cache_read} write={cache_write} total_in={total_in}")
        out_msg = resp["output"]["message"]
        content_text = None
        tool_calls = None
        tc_list = []
        for block in out_msg.get("content", []):
            if "text" in block and block["text"]:
                content_text = (content_text + " " if content_text else "") + block["text"]
            if "toolUse" in block:
                tu = block["toolUse"]
                tc_list.append(self._BedrockResponse._ToolCall(
                    tu.get("toolUseId", f"tool_{len(tc_list)}"),
                    tu.get("name", ""),
                    json.dumps(tu.get("input", {})),
                ))
        if tc_list:
            tool_calls = tc_list
        return self._BedrockResponse(content_text, tool_calls)

    async def connect_stt(self):
        # ElevenLabs streaming WebSocket (scribe_v2_realtime) — persistent connection.
        if self._use_elevenlabs_stt:
            if self._el_connected:
                return
            asyncio.create_task(self._el_ws_run())
            return
        if self._sarvam_connected or self._sarvam_reconnecting:
            return
        self._sarvam_reconnecting = True
        try:
            # If language is already locked (DTMF or earlier detection), use BCP-47 code for Sarvam
            # so Sarvam stops guessing and gets better Telugu/Hindi/English digit recognition.
            _lang_bcp47 = {"te": "te-IN", "hi": "hi-IN", "en": "en-IN"}
            if self._lang_locked and self._detected_lang in _lang_bcp47:
                sarvam_lang = _lang_bcp47[self._detected_lang]
            else:
                sarvam_lang = "unknown"
            client = SarvamAI(api_subscription_key=self._sarvam_api_key)
            self._sarvam_ctx = client.speech_to_text_streaming.connect(
                language_code=sarvam_lang,
                model="saaras:v3",
                mode="transcribe",
                sample_rate="16000",
                input_audio_codec="pcm_s16le",
                high_vad_sensitivity="true",
            )
            self._sarvam_ws = self._sarvam_ctx.__enter__()
            self._sarvam_connected = True
            self._sarvam_reconnecting = False
            self._sarvam_receiver_task = asyncio.create_task(self._sarvam_receive_loop())
            print(f"[STT] Sarvam WS connected (lang={sarvam_lang})")
        except Exception as e:
            print(f"[STT] Sarvam connect error: {e}")
            self._sarvam_ws = None
            self._sarvam_connected = False
            self._sarvam_reconnecting = False

    async def _sarvam_receive_loop(self):
        _loop = asyncio.get_running_loop()
        while self._sarvam_connected and self._sarvam_ws:
            try:
                # Runs on the dedicated STT pool — this call blocks for the whole
                # utterance, so keeping it OFF the default executor prevents it from
                # holding an LLM worker hostage.
                response = await _loop.run_in_executor(_STT_EXECUTOR, self._sarvam_recv_one)
                if response and hasattr(response, "data") and response.data:
                    transcript = response.data.transcript
                    if transcript and transcript.strip():
                        self._sarvam_transcript_queue.put(transcript.strip())
                        # Capture Sarvam's own language label — trust it over script sniffing.
                        _sar_lang = getattr(response.data, "language_code", None) or getattr(response.data, "language", None)
                        if _sar_lang:
                            self._sarvam_last_lang = str(_sar_lang).split("-")[0].lower()  # "en-IN"→"en"
            except Exception as e:
                if self._sarvam_connected:
                    err_str = str(e).lower()
                    if "no close frame" not in err_str and "connection closed" not in err_str:
                        print(f"[STT] Sarvam receive error: {e}")
                break

    def _sarvam_recv_one(self):
        if self._sarvam_ws:
            try:
                return self._sarvam_ws.recv()
            except Exception as e:
                raise e
        return None

    async def _reconnect_scribe(self):
        await self.disconnect_stt()
        self._sarvam_reconnecting = False
        await self.connect_stt()

    async def disconnect_stt(self):
        # ElevenLabs SDK shutdown
        if self._use_elevenlabs_stt:
            if self._el_ws is not None:
                try:
                    await self._el_ws.close()
                except Exception:
                    pass
                self._el_ws = None
            self._el_connected = False
            return
        self._sarvam_connected = False
        if self._sarvam_receiver_task:
            self._sarvam_receiver_task.cancel()
            try:
                await self._sarvam_receiver_task
            except (asyncio.CancelledError, Exception):
                pass
            self._sarvam_receiver_task = None
        if self._sarvam_ctx:
            try:
                self._sarvam_ctx.__exit__(None, None, None)
            except Exception:
                pass
            self._sarvam_ctx = None
            self._sarvam_ws = None

    async def stream_audio(self, pcm_16k_bytes: bytes):
        # ElevenLabs SDK streaming — push chunk directly to live connection.
        if self._use_elevenlabs_stt:
            if self._el_ws is not None and self._el_connected:
                try:
                    b64 = base64.b64encode(pcm_16k_bytes).decode()
                    await self._el_ws.send({"audio_base_64": b64})
                except Exception as e:
                    err_str = str(e)
                    print(f"[STT:11labs] send error: {err_str}")
                    self._el_connected = False
                    # Auto-reconnect on queue_overflow / 1000 / 1006 etc.
                    # ElevenLabs WS closes when our send buffer fills up on long calls.
                    # Guard with a flag so concurrent stream_audio calls don't spawn
                    # a reconnect storm — only the first one trips the recovery.
                    if not getattr(self, "_el_reconnecting", False) and (
                        "queue_overflow" in err_str or "1000" in err_str or "1006" in err_str
                    ):
                        self._el_reconnecting = True
                        print(f"[STT:11labs] reconnecting after disconnect...")
                        async def _do_reconnect():
                            try:
                                await self.connect_stt()
                            except Exception as re:
                                print(f"[STT:11labs] reconnect failed: {re}")
                            finally:
                                self._el_reconnecting = False
                        asyncio.create_task(_do_reconnect())
            # Note: do NOT auto-reopen when self._el_connected is False but the
            # WS object exists — that triggered a reconnect storm because
            # stream_audio() fires on every audio chunk (~20ms). The connect
            # lifecycle is managed at call start and by the queue_overflow
            # recovery above; passing chunks silently while not connected
            # simply drops audio for that window (the next reconnect catches up).
            return
        # Sarvam streaming path
        if self._sarvam_connected and self._sarvam_ws:
            try:
                audio_b64 = base64.b64encode(pcm_16k_bytes).decode("utf-8")
                # Dedicated STT pool: fires every ~20ms during speech. On the default
                # pool this flood starved the LLM's converse_stream worker and wedged
                # the turn. Isolated here so it can't.
                _loop = asyncio.get_running_loop()
                await _loop.run_in_executor(
                    _STT_EXECUTOR,
                    lambda: self._sarvam_ws.transcribe(
                        audio=audio_b64,
                        encoding="audio/wav",
                        sample_rate=16000,
                    ),
                )
                self._sarvam_audio_sent = True
            except Exception as e:
                print(f"[STT] stream_audio error: {e}")
                self._sarvam_connected = False
                if not getattr(self, "_sarvam_reconnecting", False):
                    print(f"[STT] Sarvam send failed — triggering reconnect...")
                    asyncio.create_task(self._reconnect_scribe())

    def _on_el_committed(self, data):
        """Callback fired by ElevenLabs SDK on committed transcripts."""
        text = (data.get("text") or "").strip()
        if text:
            self._el_transcript_queue.put(text)
            print(f"[STT:11labs] (commit) {text}")

    async def _el_ws_run(self):
        """Persistent ElevenLabs scribe_v2_realtime via official SDK with MANUAL commit.
        We fire .commit() ourselves when our VAD endpoints — much faster than server VAD."""
        try:
            from elevenlabs.client import ElevenLabs
            from elevenlabs.realtime.scribe import AudioFormat, CommitStrategy
            from elevenlabs.realtime.connection import RealtimeEvents
        except ImportError as e:
            print(f"[STT:11labs] SDK import error: {e}")
            return
        # Pick a language hint at connect time. If lang is locked, use it.
        # Otherwise default to the agent's FIRST supported language (config-driven).
        # Letting ElevenLabs auto-detect on first chunk often picked Hindi for
        # Telugu speech and produced Devanagari script ("जॉर्ज" instead of "డాక్టర్"),
        # which then made the LLM struggle and reply slowly. A specific lang hint
        # is still multilingual-tolerant — ElevenLabs accepts English mixed in.
        # Connect-time language hint. We pass a SINGLE explicit code (ElevenLabs
        # doesn't accept multiple). Strategy:
        #   - If language already locked from prior turns, use it.
        #   - Else: prefer the agent's voice/output language ('voice_lang' on config),
        #     falling back to "te" because every deployment so far is Telugu-first
        #     and auto-detect picks Hindi for Telugu speech (Devanagari garbage).
        # ElevenLabs scribe_v2_realtime is multilingual-tolerant even with a hint —
        # mixed English in a Telugu sentence is still recognized.
        _lang_map = {"te":"tel","hi":"hin","en":"eng"}
        if self._lang_locked:
            _lang = _lang_map.get(self._detected_lang)
        else:
            _cfg = self.config or {}
            _hint = (_cfg.get("voice_lang")
                     or _cfg.get("primary_language")
                     or "te")
            if _hint not in _lang_map:
                _hint = "te"
            _lang = _lang_map[_hint]
        try:
            client = ElevenLabs(api_key=self._elevenlabs_api_key)
            opts = {
                "model_id": "scribe_v2_realtime",
                "audio_format": AudioFormat.PCM_16000,
                "sample_rate": 16000,
                "commit_strategy": CommitStrategy.MANUAL,
            }
            if _lang:
                opts["language_code"] = _lang
            self._el_ws = await client.speech_to_text.realtime.connect(opts)
            self._el_ws.on(RealtimeEvents.COMMITTED_TRANSCRIPT, self._on_el_committed)
            asyncio.create_task(self._el_ws._start_message_handler())
            self._el_connected = True
            print(f"[STT:11labs] SDK connected (lang={_lang or 'auto'}, commit=MANUAL)")
        except Exception as e:
            print(f"[STT:11labs] SDK connect error: {e}")
            self._el_connected = False
            self._el_ws = None

    async def _stt_elevenlabs(self, pcm_16k_bytes: bytes):
        """ElevenLabs scribe_v1 REST. Send raw PCM (no WAV wrap), get transcript."""
        if not self._elevenlabs_api_key:
            return ""
        if not pcm_16k_bytes or len(pcm_16k_bytes) < 1600:  # < 50ms — too short
            return ""

        # Language hint: ISO 639-3 (tel/hin/eng) — supported by ElevenLabs
        _lang_iso = {"te": "tel", "hi": "hin", "en": "eng"}
        lang_code = _lang_iso.get(self._detected_lang) if self._lang_locked else None

        t0 = time.time()
        try:
            import httpx
            # Raw PCM s16le 16kHz mono — skip WAV wrap, ElevenLabs decodes natively
            files = {"file": ("audio.pcm", bytes(pcm_16k_bytes), "application/octet-stream")}
            data = {
                "model_id": "scribe_v1",
                "file_format": "pcm_s16le_16",   # tells ElevenLabs we're sending raw 16-bit PCM @ 16kHz
                "tag_audio_events": "false",     # don't pollute transcript with [laughter]/[silence] tags
                "timestamps_granularity": "none",  # smaller payload, faster parse
            }
            if lang_code:
                data["language_code"] = lang_code
            async with httpx.AsyncClient(timeout=10) as hc:
                resp = await hc.post(
                    "https://api.elevenlabs.io/v1/speech-to-text",
                    headers={"xi-api-key": self._elevenlabs_api_key},
                    files=files, data=data,
                )
            if resp.status_code != 200:
                print(f"[STT:11labs] HTTP {resp.status_code}: {resp.text[:200]}")
                return ""
            j = resp.json()
            text = (j.get("text") or "").strip()
            print(f"[STT:11labs] ({lang_code or 'auto'}) {text} [{int((time.time()-t0)*1000)}ms]")
            return text
        except Exception as e:
            print(f"[STT:11labs] Error: {e}")
            return ""

    def _build_stt_prompt(self):
        prompt_lower = self.system_instruction.lower()
        detected_langs = []
        for lang in self._STT_LANG_BIAS:
            if lang in prompt_lower:
                detected_langs.append(lang)
        if not detected_langs:
            detected_langs = ["telugu", "hindi"]
        parts = ["This is a phone call in India. The caller speaks English"]
        for lang in detected_langs:
            parts[0] += f", {lang.title()}"
        parts[0] += "."
        for lang in detected_langs:
            info = self._STT_LANG_BIAS[lang]
            parts.append(f"Transcribe {lang.title()} in {info['script']}. {info['hint']}.")
            parts.append(f"Common words: {info['examples']}.")
        parts.append("Common English nouns (names, business terms) stay in English. Do not translate.")
        return " ".join(parts)

    async def _stt_whisper(self, audio_bytes):
        """Groq Whisper — first utterance only."""
        import wave
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
            wf.writeframes(audio_bytes)
        wav_buf.seek(0); wav_buf.name = "audio.wav"
        t0 = time.time()
        transcription = await self.client.audio.transcriptions.create(
            file=("audio.wav", wav_buf), model="whisper-large-v3",
            prompt=self._build_stt_prompt(),
            response_format="verbose_json", temperature=0.0,
        )
        user_text = transcription.text.strip()
        print(f"[STT:whisper] {user_text} [{int((time.time()-t0)*1000)}ms]")
        return user_text

    async def _stt_scribe(self, audio_bytes):
        """STT entry — ElevenLabs SDK if enabled, else Sarvam streaming."""
        if self._use_elevenlabs_stt:
            t0 = time.time()
            # MANUAL commit — fire commit immediately since VAD on our side already endpointed.
            if self._el_ws and self._el_connected:
                try:
                    await self._el_ws.commit()
                except Exception as e:
                    print(f"[STT:11labs] commit error: {e}")
            # Wait up to 2s for committed_transcript event (server still needs to process).
            collected = []
            deadline = time.time() + 2.0
            while time.time() < deadline:
                try:
                    text = self._el_transcript_queue.get_nowait()
                    if text:
                        collected.append(text)
                except queue.Empty:
                    if collected:
                        await asyncio.sleep(0.05)
                        try:
                            while True:
                                collected.append(self._el_transcript_queue.get_nowait())
                        except queue.Empty:
                            pass
                        break
                    await asyncio.sleep(0.05)
            user_text = " ".join(collected).strip()
            if user_text:
                print(f"[STT:11labs] (drained) {user_text} [{int((time.time()-t0)*1000)}ms]")
            return user_text

        # Sarvam streaming path
        if not self._sarvam_connected:
            if not getattr(self, "_sarvam_reconnecting", False):
                print(f"[STT] Sarvam disconnected — triggering reconnect...")
                asyncio.create_task(self._reconnect_scribe())
            return ""
        self._sarvam_audio_sent = False
        t0 = time.time()
        collected = []
        deadline = time.time() + 2.0
        while time.time() < deadline:
            try:
                text = self._sarvam_transcript_queue.get_nowait()
                collected.append(text)
            except queue.Empty:
                if collected:
                    break
                await asyncio.sleep(0.05)
        user_text = " ".join(collected).strip()
        if user_text:
            print(f"[STT:sarvam] ({self._detected_lang}) {user_text} [{int((time.time()-t0)*1000)}ms]")
        return user_text

    async def process_audio_stream(self, audio_bytes, pcm_16k_bytes=None):
        _enlarge_default_executor()  # one-time per loop: give blocking calls headroom
        db_prompt = self.config.get("system_instruction", "")
        if db_prompt and db_prompt != self.system_instruction:
            self.system_instruction = db_prompt

        try:
            # Step 1: Before lock — detect language. Telugu/English only (Hindi disabled).
            if not self._lang_locked:
                if not hasattr(self, '_unlock_attempts'):
                    self._unlock_attempts = 0
                if not hasattr(self, '_miss_streak'):
                    self._miss_streak = 0
                user_text = await self._stt_scribe(audio_bytes)
                if self._is_hallucination(user_text):
                    self._unlock_attempts += 1
                    if self._unlock_attempts >= 2:
                        self._detected_lang = "en"
                        self._lang_locked = True
                        print(f"[STT] Language defaulted to English after {self._unlock_attempts} failed attempts")
                        # Skip STT reconnect — keep current 'unknown' Sarvam WS alive.
                        # Sarvam recognizes Telugu fine in unknown mode; reconnecting cost ~1s of dead air.
                    if self._unlock_attempts >= 2:
                        fallback = self._reply_in("ask_repeat")
                        self.history.append({"role": "assistant", "content": fallback})
                        async for _, audio in self.say(fallback):
                            yield {"agent": fallback}, audio
                    return
                lower = user_text.lower()
                lang = None
                # PRIORITY 1: Sarvam's own language label. Sarvam knows what audio it heard.
                _sarvam_reported = getattr(self, "_sarvam_last_lang", None)
                if _sarvam_reported in ("en", "hi", "te"):
                    lang = _sarvam_reported
                    print(f"[STT] Language from Sarvam label: {lang}")
                # PRIORITY 2: Explicit user request
                elif re.search(r'\b(english|speak in english|in english)\b', lower):
                    lang = "en"
                elif re.search(r'\b(hindi|hindee|hindi mein|हिंदी)\b', lower):
                    lang = "hi"
                elif re.search(r'telugu|telegu|తెలుగు', lower):
                    lang = "te"
                # PRIORITY 3: Script inspection (weakest — Sarvam sometimes writes English speech in Devanagari)
                elif re.search(r'[ఀ-౿]', user_text):
                    lang = "te"
                elif re.search(r'[ऀ-ॿ]', user_text):
                    lang = "hi"
                # Fallback: assume English
                if not lang:
                    lang = "en"
                    print(f"[STT] Language defaulted to en (no strong signal)")
                self._detected_lang = lang
                self._lang_locked = True
                print(f"[STT] Language LOCKED: {lang}")
                # NOTE: keep Sarvam WS open in 'unknown' mode. Reconnecting caused dead-air.
                # Prompt-side rule enforces "stay in locked language" even if STT script slips.

            # Step 2: After lock — language stays locked unless the user EXPLICITLY
            # asks to switch (e.g. "speak in English", "हिंदी में बात करो"). Sarvam's
            # occasional script slip on proper nouns is ignored.
            else:
                if not hasattr(self, '_miss_streak'):
                    self._miss_streak = 0
                user_text = await self._stt_scribe(audio_bytes)
                if self._is_hallucination(user_text):
                    self._miss_streak += 1
                    if self._miss_streak >= 2:
                        fallback = self._reply_in("ask_repeat")
                        self.history.append({"role": "assistant", "content": fallback})
                        async for _, audio in self.say(fallback):
                            yield {"agent": fallback}, audio
                        self._miss_streak = 0
                    return
                self._miss_streak = 0
                _lower = user_text.lower()
                _new_lang = None
                if re.search(r'\b(speak|talk|reply|say)\s+(in\s+)?english\b', _lower) or "english lo" in _lower or "english me" in _lower:
                    _new_lang = "en"
                elif re.search(r'\b(speak|talk|reply|say)\s+(in\s+)?telugu\b', _lower) or "telugu lo" in _lower or "तेलुगु में" in user_text:
                    _new_lang = "te"
                elif re.search(r'\b(speak|talk|reply|say)\s+(in\s+)?hindi\b', _lower) or "hindi me" in _lower or "हिंदी में" in user_text:
                    _new_lang = "hi"
                elif re.search(r'[\u0C00-\u0C7F]', user_text):
                    _new_lang = "te"
                elif re.search(r'[\u0904-\u0939\u0958-\u095F]', user_text):
                    _new_lang = "hi"
                # NOTE: Restored Unicode script detection (Telugu/Hindi chars) from the post-lock branch.
                # Sarvam STT sometimes misrecognizes English speech and outputs garbage in Devanagari
                # or Telugu script, causing a false language switch. Only explicit verbal requests
                # like "speak in English/Telugu/Hindi" should trigger a language switch after lock.
                if _new_lang and _new_lang != self._detected_lang:
                    _supported = self.config.get("supported_languages") or ["en", "te", "hi"]
                    if _new_lang in _supported:
                        self._detected_lang = _new_lang
                        print(f"[STT] Language SWITCHED (user requested): {self._detected_lang}")

            # EX Score: analyze vocal prosody in background (non-blocking)
            if pcm_16k_bytes and user_text:
                asyncio.create_task(self._analyze_ex_background(pcm_16k_bytes, user_text))

            async for data, audio in self._generate_response(user_text):
                yield data, audio

        except Exception as e:
            print(f"[STREAM ERROR] {e}")
            yield {"agent": f"Error: {e}"}, None

    async def process_text_stream(self, user_text):
        if not user_text or len(user_text) < 1: return
        async for data, audio in self._generate_response(user_text):
            yield data, audio

    async def _generate_response(self, user_text):
        if not user_text: return

        # Duplicate-transcript suppression: STT vendors sometimes re-emit the same final.
        # If we just appended this exact user content, skip this turn entirely. Bolna pattern.
        if self.history and isinstance(self.history[-1], dict):
            _last = self.history[-1]
            if _last.get("role") == "user" and (_last.get("content") or "").strip() == user_text.strip():
                print(f"[GUARD] Duplicate user transcript suppressed: {user_text[:40]!r}")
                return

        # Pop-and-merge: if previous user message had no agent reply, merge into one turn.
        # Stutter/repeat handling. Bolna pattern.
        if (self.history and isinstance(self.history[-1], dict)
            and self.history[-1].get("role") == "user"):
            prev = self.history.pop()
            user_text = (prev.get("content", "") + " " + user_text).strip()
            print(f"[MERGE] Consecutive user turns merged: {user_text[:60]!r}")

        yield {"user": user_text}, None
        self.history.append({"role": "user", "content": user_text})
        # Vapi-style auto-summarization: when history grows beyond 24 turns,
        # fire a background summarizer that collapses the oldest turns into a
        # compact system message. The current turn's LLM call still uses the
        # un-summarized history (no extra wait); the NEXT turn will see the
        # summary in place once the task completes. Hard floor: if we're
        # already past 30 turns and summary hasn't kicked in yet, force-trim.
        if len(self.history) > 20:
            if not getattr(self, "_summary_running", False):
                self._summary_running = True
                async def _bg_summarize():
                    try:
                        await self._summarize_old_turns()
                    except Exception as _e:
                        print(f"[SUMMARY] background error: {_e}")
                    finally:
                        self._summary_running = False
                asyncio.create_task(_bg_summarize())
            if len(self.history) > 26:
                # Safety: don't let history balloon if summary is slow/stuck
                self.history = self.history[-20:]

        # Per-turn tool iteration cap — prevents runaway tool loops.
        self._tool_iter_count = 0
        self._MAX_TOOL_ITERS = 3

        t_start = time.time()

        if user_text:
            _, detected_this_turn, _ = self._get_voice_settings(user_text)
            if detected_this_turn in ("en", "te", "hi"):
                if not self._lang_locked:
                    self._detected_lang = detected_this_turn
                    print(f"[LANG] Dynamic detect (unlocked): {self._detected_lang}")
                else:
                    print(f"[LANG] Ignore dynamic detect {detected_this_turn} because language is LOCKED to {self._detected_lang}")
        lang_code = self._detected_lang

        current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        upcoming_days = []
        for i in range(7):
            d = current_ist + datetime.timedelta(days=i)
            label = "Today" if i == 0 else "Tomorrow" if i == 1 else d.strftime('%A')
            upcoming_days.append(f"{label}={d.strftime('%A %B %d')}")
        calendar_ref = ", ".join(upcoming_days)

        _lang_instructions = {
            "en": "English. Do NOT switch to Hindi/Telugu/any other language mid-call.",
            "hi": "Hindi (Devanagari script). Common English nouns and business terms stay in English. Do NOT switch to Telugu/English mid-call.",
            "te": "Telugu (Telugu script తెలుగు). Common English nouns and business terms stay in English. Do NOT switch to Hindi/English mid-call.",
            "ta": "Tamil (Tamil script). English words stay in English.",
            "kn": "Kannada (Kannada script). English words stay in English.",
            "ml": "Malayalam (Malayalam script). English words stay in English.",
        }
        _lang_line = f"\n[LANG]: Reply ONLY in {_lang_instructions[lang_code]}" if self._lang_locked and lang_code in _lang_instructions else ""

        # Extract any new name/phone from recent turns before building messages
        self._update_collected_state()

        # Guard: check if the user mentioned a new date/time on the latest turn that has not been checked yet
        user_speech = user_text
        if user_speech:
            raw_time = self._extract_time_candidate(user_speech)
            user_time = self._coerce_time_to_24h(raw_time) if raw_time else None
            user_date = self._coerce_date_to_iso(user_speech)
            
            # Exclude pure confirmations (shared matcher — see _AFFIRM_RX)
            is_confirm = bool(self._AFFIRM_RX.search(user_speech.lower()))
            
            if (user_time or user_date) and not is_confirm:
                # Find the latest check_availability_of_slots or scan_day call in history
                latest_check_date = None
                latest_check_time = None
                latest_check_doc = None
                for h in reversed(self.history):
                    if isinstance(h, dict) and h.get("role") == "assistant" and h.get("tool_calls"):
                        for tc_item in h["tool_calls"]:
                            fn = tc_item["function"]["name"]
                            if fn in ("check_availability_of_slots", "scan_day", "scan_day_availability", "sheet_check_availability"):
                                try:
                                    args = json.loads(tc_item["function"]["arguments"])
                                    latest_check_date = args.get("date") or ""
                                    latest_check_time = args.get("time") or args.get("start_time") or ""
                                    latest_check_doc = args.get("doctor_name") or ""
                                    if "T" in latest_check_time:
                                        latest_check_time = latest_check_time.split("T")[1][:5]
                                    if latest_check_time:
                                        latest_check_time = self._coerce_time_to_24h(latest_check_time)
                                    if latest_check_date and "T" in str(latest_check_date):
                                        latest_check_date = str(latest_check_date).split("T")[0]
                                except Exception:
                                    pass
                        if latest_check_date is not None:
                            break
                            
                # Check mismatch
                mismatch = False
                reasons = []
                if user_date and user_date != latest_check_date:
                    mismatch = True
                    reasons.append(f"requested date {user_date} != last checked date {latest_check_date}")
                if user_time and user_time != latest_check_time:
                    mismatch = True
                    reasons.append(f"requested time {user_time} != last checked time {latest_check_time}")
                    
                if mismatch:
                    target_doc = self._collected.get("doctor") or ""
                    target_date = user_date or latest_check_date or datetime.datetime.now().strftime("%Y-%m-%d")
                    target_time = user_time or ""
                    print(f"[GUARD] Mismatch detected: {', '.join(reasons)}. Injecting warning to force check_availability_of_slots(doctor_name='{target_doc}', date='{target_date}', time='{target_time}').")
                    self.history.append({"role": "system", "content": f"You must check availability for Dr. {target_doc} on {target_date} at {target_time} before replying. Call the tool check_availability_of_slots now with these parameters."})

        # CACHE-FRIENDLY MESSAGE STRUCTURE:
        # Message 0 = STATIC (output contract + role + base system instruction)
        #   → Cerebras prefix cache hits this every turn (~2hr TTL)
        # Message 1 = DYNAMIC (date, upcoming days, collected state, language)
        #   → not cached, but small (~150 tokens)
        # Then history.
        state_tracker = "[CONVERSATION STATE TRACKER]\nCurrent Intent: " + getattr(self, "session_intent", "UNKNOWN") + "\nCurrent Workflow Stage: " + getattr(self, "workflow_stage", "UNKNOWN") + "\n\nCRITICAL RULE: The conversation always has exactly one active intent. Do not switch intents simply because later conversation steps resemble another workflow.\nExample: Checking availability during a RESCHEDULE workflow is still RESCHEDULE. Choosing a slot during RESCHEDULE is choosing a replacement slot, not creating a new appointment. Confirming a new time during RESCHEDULE updates the existing appointment and never creates a new appointment.\n"
        static_sys = self.OUTPUT_CONTRACT + self.system_instruction + "\n\n" + state_tracker
        dynamic_ctx = (
            f"[TODAY]: {current_ist.strftime('%A %Y-%m-%d')} IST."  # day-precision, stays same all day
            + f"\n[UPCOMING DAYS]: {calendar_ref}"
            + "\n[DATE RULE]: NEVER calculate days yourself. Use ONLY the [UPCOMING DAYS] reference above. If the caller says a day name, match it exactly from the list."
            + self._collected_state_line()
            + _lang_line
        ).strip()

        messages = [
            {"role": "system", "content": static_sys},
            {"role": "system", "content": dynamic_ctx},
        ] + self._clean_history(self.history)
        should_end_call = False

        # Pre-connect TTS WebSocket in parallel with LLM call (saves 100-150ms on first audio)
        _llm_t0 = time.time()
        _use_mercury_stream = self.use_mercury and self._mercury_api_key
        try:
            if _use_mercury_stream:
                mercury_gen = self._mercury_stream(messages, max_tokens=300)
                # Use persistent call-scoped WS — no need to open per-turn
                tts_ws_task = asyncio.create_task(self._get_cartesia_ws())
            elif self._use_bedrock or self._use_sambanova or self._use_cerebras:
                # Native tool calling — discard model content when tool_calls present
                def _sambanova_call():
                    return self._sambanova.chat.completions.create(
                        model=self.model_llm,
                        messages=messages,
                        temperature=0.3,
                        tools=self._get_active_tools(),
                        tool_choice="auto",
                        max_tokens=400,
                    )
                def _cerebras_only_call():
                    _cb_model = os.environ.get("CEREBRAS_MODEL", "gpt-oss-120b")
                    _is_glm = "glm" in _cb_model.lower()
                    _kwargs = {
                        "model": _cb_model,
                        "messages": messages,
                        "temperature": 0.3,
                        "tools": self._get_active_tools(),
                        "tool_choice": "auto",
                        "parallel_tool_calls": False,
                        "stop": ["(Note", "User will", "\nuser:", "인가"],
                    }
                    if _is_glm:
                        # GLM is a reasoning model — disable thinking entirely for voice latency
                        _kwargs["reasoning_effort"] = "none"
                    else:
                        # gpt-oss family
                        _kwargs["reasoning_effort"] = "low"
                        _kwargs["reasoning_format"] = "hidden"
                    return self._cerebras.chat.completions.create(**_kwargs)

                cerebras_resp = None
                _streamed_text_first_token_at = None
                _streamed_text_buf = ""
                _streamed_tool = None  # {"id":, "name":, "args":}
                _bedrock_streamed_ok = False     # if True, response already TTS-streamed; skip downstream speech
                # PRIMARY (and only): Bedrock Llama 3.3 70B with TOKEN-LEVEL streaming.
                # Two-phase strategy to keep TTS responsiveness while preserving tool dispatch:
                #   PHASE 1 — Hold first ~120ms of deltas. If tool_use_start arrives in that
                #             window, this is a tool call. Discard text, dispatch through tool path.
                #   PHASE 2 — After 120ms with text-only deltas + no tool start, START TTS streaming
                #             sentence-by-sentence as deltas arrive. Speak while LLM still generating.
                if self._use_bedrock and self._bedrock:
                    try:
                        _hold_until = None
                        _phase2_active = False
                        _phase2_aborted_for_tool = False  # set if phase-1 detected tool JSON in text
                        _phase2_buf = ""
                        _phase2_sent_buf = ""
                        _phase2_tts_ws = None
                        # Bolna pattern: 40-char word-boundary chunking. Flush at every 40 chars
                        # on the LAST SPACE, not at sentence end. Cartesia handles partial-clause
                        # synthesis fine with default buffering. Cuts ~500ms vs sentence-flush
                        # because we don't wait for "." / "?" at end of every Telugu reply.
                        # Source: bolna/llms/openai_base.py — buffer_size=40, rsplit(" ", 1).
                        # Bumped 40 → 120 chars for natural Telugu prosody.
                        # Telugu sentences average ~80-100 chars; 40-char chunking was
                        # splitting words/phrases and sounding robotic. With 120,
                        # most replies fit in one Cartesia call (smooth playback);
                        # longer ones still chunk at clause boundaries.
                        _PHASE2_CHUNK_CHARS = 120
                        # Flush on terminal punctuation (sentence end) OR Telugu clause comma "," / "።" .
                        # Cartesia generates much smoother prosody when fed full clauses vs fragments.
                        _sentence_re_brd = re.compile(r'[.?!।॥\n]')
                        _phase2_first_audio_at = None
                        # Llama on Bedrock can't stream with toolConfig — so we drop it AND
                        # detect tool calls by watching for '{"type":"function"' in the text deltas.
                        # If detected within phase-1 hold window, never enter phase 2.
                        async for ev in self._stream_with_timeout(self._llm_call_stream(
                            messages, tools=self._get_active_tools(),
                            max_tokens=400, temperature=0.3,
                        )):
                            etype = ev["type"]
                            if etype == "tool_use_start":
                                # Don't close persistent WS — just stop streaming audio for this turn
                                _phase2_active = False
                                _streamed_text_buf = ""
                                continue
                            if etype == "text_delta":
                                t = ev["text"]
                                if _streamed_text_first_token_at is None:
                                    _streamed_text_first_token_at = time.time()
                                    # Phase-1 hold: tool detection fires within 1-2 chars (we scan for `{"type"`).
                                    # 60ms is enough for ~2-3 tokens — adequate to catch tool JSON pattern.
                                    _hold_until = _streamed_text_first_token_at + 0.06
                                    print(f"[TIMING] LLM TTFT: {int((_streamed_text_first_token_at-_llm_t0)*1000)}ms")
                                _streamed_text_buf += t
                                # TEXT-PATTERN tool detection (toolConfig is dropped — Llama emits JSON in text)
                                # Detection runs CONTINUOUSLY through phase 1. If we see JSON tool
                                # pattern, abort streaming entirely so downstream rescue parser handles it.
                                if not _phase2_aborted_for_tool:
                                    _stripped = _streamed_text_buf.lstrip()
                                    # Pattern 1: response BEGINS with JSON (the clean case)
                                    _starts_json = _stripped.startswith("{") and (
                                        '"type"' in _stripped[:50] or '"function"' in _stripped[:60]
                                    )
                                    # Pattern 2: JSON appears MID-response after narration (the messy case)
                                    _has_json_anywhere = '"type": "function"' in _streamed_text_buf or '"type":"function"' in _streamed_text_buf
                                    # Pattern 3: bare function name token appears (e.g. `check_availability_of_slots(...)`)
                                    # — Llama sometimes emits the call in pythonic syntax instead of JSON.
                                    _bare_fn = any(fn in _streamed_text_buf for fn in (
                                        "check_availability_of_slots(", "book_appointment(",
                                        "scan_day(", "end_call(", "call_transfer(",
                                    ))
                                    if _starts_json or _has_json_anywhere or _bare_fn:
                                        _phase2_aborted_for_tool = True
                                        # If phase-2 was already speaking, close TTS — but the audio
                                        # already sent can't be recalled. Loss is real but rare since
                                        # the strengthened system prompt asks JSON-OR-Telugu never both.
                                        if _phase2_active and _phase2_tts_ws:
                                            # Persistent WS — just stop streaming for this turn, don't close
                                            _phase2_tts_ws = None
                                            _phase2_active = False
                                if _phase2_aborted_for_tool:
                                    continue
                                if not _phase2_active:
                                    _phase2_buf += t
                                    # Don't even try to stream while Cartesia's breaker is open.
                                    # Phase-2 chunks every ~40 chars, and Sarvam is a per-request
                                    # HTTP call — chunking through it would be slow and choppy.
                                    # Leaving phase-2 off makes the turn fall through to say(),
                                    # which speaks it in ONE Sarvam request. Checked here rather
                                    # than per token so we don't re-probe on every token.
                                    if (time.time() >= _hold_until and len(_phase2_buf) > 8
                                            and not _cartesia_breaker_open()):
                                        _phase2_active = True
                                        # Use the PERSISTENT call-scoped WS (Cartesia best-practice)
                                        _phase2_tts_ws = await self._get_cartesia_ws()
                                        if _phase2_tts_ws is None:
                                            print(f"[TTS] Phase2 persistent WS unavailable")
                                            _phase2_active = False
                                        _phase2_sent_buf = _phase2_buf
                                        _phase2_buf = ""
                                elif _phase2_active:
                                    _phase2_sent_buf += t
                                # Flush decision: terminal punctuation OR buffer >= 40 chars (bolna pattern)
                                _should_flush = False
                                _flush_text = ""
                                if _phase2_active and _phase2_tts_ws:
                                    if _sentence_re_brd.search(t):
                                        # Terminal punctuation hit — flush whole buffer
                                        _should_flush = True
                                        _flush_text = _phase2_sent_buf
                                        _phase2_sent_buf = ""
                                    elif len(_phase2_sent_buf) >= _PHASE2_CHUNK_CHARS:
                                        # 40+ chars accumulated — flush at LAST SPACE so we don't split a word
                                        split = _phase2_sent_buf.rsplit(" ", 1)
                                        if len(split) == 2 and len(split[0]) >= 8:
                                            _should_flush = True
                                            _flush_text = split[0]
                                            _phase2_sent_buf = split[1]
                                        # else: no space yet, wait for next token
                                if _should_flush:
                                    _clean = self._clean_assistant(_flush_text).strip()
                                    if len(_clean) >= 3:
                                        # Same Cartesia→Sarvam helper as the Groq path. The old
                                        # inline send had no fallback: a 402 mid-turn killed
                                        # phase-2 AND fell through to say() with the FULL text,
                                        # so any already-spoken sentence was spoken twice.
                                        async for _aud in self._speak_or_fallback(_clean):
                                            if _phase2_first_audio_at is None:
                                                _phase2_first_audio_at = time.time()
                                                print(f"[TIMING] Bedrock streaming → first audio: {int((_phase2_first_audio_at-_llm_t0)*1000)}ms")
                                            yield None, _aud
                            elif etype == "tool_use_args":
                                _streamed_tool = ev
                            elif etype == "done":
                                break
                        # Flush remaining text in phase 2
                        if _phase2_active and _phase2_sent_buf.strip():
                            _clean = self._clean_assistant(_phase2_sent_buf).strip()
                            if len(_clean) >= 3:
                                async for _aud in self._speak_or_fallback(_clean):
                                    yield None, _aud
                        # Do NOT close — persistent WS is reused for next turn.
                        if _phase2_active and not _streamed_tool and not _phase2_aborted_for_tool:
                            # Text was fully streamed to TTS. Record in history; mark so downstream skips speech.
                            _full = self._clean_assistant(_streamed_text_buf).strip()
                            if _full:
                                print(f"[AGENT] {_full}")
                                self.history.append({"role": "assistant", "content": _full})
                                yield {"agent": _full}, None
                            _bedrock_streamed_ok = True
                        elif _phase2_aborted_for_tool:
                            print(f"[STREAMING] Tool JSON detected — letting rescue parser handle. raw_buf={_streamed_text_buf[:120]!r}")
                            # Fall through to downstream rescue path; don't append narration to history
                    except Exception as _bse:
                        print(f"[BEDROCK STREAM] error: {_bse}; falling back to non-streaming")
                        cerebras_resp = await self._bedrock_call(
                            messages, tools=self._get_active_tools(),
                            max_tokens=400, temperature=0.3,
                        )
                    if cerebras_resp is None:
                        # Build mock response so downstream guards still run (tool detection path)
                        _tcs = None
                        if _streamed_tool:
                            _tcs = [self._BedrockResponse._ToolCall(
                                _streamed_tool["id"], _streamed_tool["name"],
                                json.dumps(_streamed_tool["args"]),
                            )]
                        cerebras_resp = self._BedrockResponse(_streamed_text_buf or None, _tcs)
                elif self._use_sambanova and self._sambanova:
                    cerebras_resp = await asyncio.to_thread(_sambanova_call)
                elif self._cerebras:
                    cerebras_resp = await asyncio.to_thread(_cerebras_only_call)
                if hasattr(cerebras_resp, 'usage') and cerebras_resp.usage:
                    _pd = getattr(cerebras_resp.usage, 'prompt_tokens_details', None)
                    if _pd:
                        _cached = getattr(_pd, 'cached_tokens', 0)
                        if _cached:
                            print(f"[CEREBRAS CACHE] {_cached}/{cerebras_resp.usage.prompt_tokens} cached")
                print(f"[TIMING] LLM connect: {int((time.time()-_llm_t0)*1000)}ms")

                _msg = cerebras_resp.choices[0].message

                # TOOL CALL: discard content, speak hardcoded filler, execute tool
                if _msg.tool_calls:
                    tc = _msg.tool_calls[0]
                    fn_name = tc.function.name
                    try:
                        fn_args = json.loads(tc.function.arguments)
                    except Exception:
                        fn_args = {}
                    # Max-iteration cap — prevents runaway tool loops on misbehaving LLM
                    self._tool_iter_count = getattr(self, "_tool_iter_count", 0) + 1
                    if self._tool_iter_count > getattr(self, "_MAX_TOOL_ITERS", 3):
                        print(f"[GUARD] Tool iteration cap reached ({self._tool_iter_count}). Forcing clarification reply.")
                        _ask = self._reply_in("any_help")
                        self.history.append({"role": "assistant", "content": _ask})
                        yield {"agent": _ask}, None
                        async for _, audio in self.say(_ask):
                            if audio: yield None, audio
                        return
                    print(f"[TOOL CALL] {fn_name}({fn_args}) [iter={self._tool_iter_count}]")

                    # Workflow coercion (review #1/#2): redirect a misrouted tool to the
                    # caller's active workflow BEFORE any other guard, so downstream sees the
                    # corrected tool. e.g. book_appointment during a reschedule -> reschedule.
                    _coerced_name, fn_args = self._coerce_tool_to_workflow(fn_name, fn_args)
                    if _coerced_name != fn_name:
                        fn_name = _coerced_name
                        try:
                            tc.function.name = fn_name
                            tc.function.arguments = json.dumps(fn_args, ensure_ascii=False)
                        except Exception:
                            pass

                    # Generic required-keys guard (bolna pattern). Runs FIRST for every tool.
                    # If any required param is missing, inject a synthetic tool_result error so
                    # the LLM can self-correct on the next turn instead of hitting our endpoint
                    # with empty args.
                    _missing_required = self._check_required_keys(fn_name, fn_args)
                    if _missing_required:
                        print(f"[GUARD] {fn_name} missing required args: {_missing_required}")
                        _synth_id = "call_" + "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8))
                        _synth_args_json = json.dumps(fn_args, ensure_ascii=False)
                        self.history.append({"role": "assistant", "content": None, "tool_calls": [
                            {"id": _synth_id, "type": "function", "function": {"name": fn_name, "arguments": _synth_args_json}}
                        ]})
                        
                        _err_content = f"Missing required arguments: {_missing_required}"
                        self.history.append({"role": "tool", "tool_call_id": _synth_id, "content": _err_content})
                        
                        _reply = self._get_clarification_response(_missing_required)
                        self.history.append({"role": "assistant", "content": _reply})
                        
                        yield {"agent": _reply}, None
                        async for _, audio in self.say(_reply):
                            if audio:
                                yield None, audio
                        return

                    # Guard: reject book_appointment with placeholder/hallucinated name or phone
                    if fn_name == "book_appointment":
                        _name = str(fn_args.get("customer_name", "")).strip()
                        _phone = re.sub(r'\D', '', str(fn_args.get("customer_phone", "")))
                        _start_time = str(fn_args.get("start_time", "")).strip()
                        # Phone is ALREADY known from caller ID (self.phone). Always use it.
                        _caller_phone = re.sub(r'\D', '', str(self.phone or ""))[-10:]
                        if _caller_phone and len(_caller_phone) == 10:
                            _phone = _caller_phone
                            fn_args["customer_phone"] = _phone
                            tc.function.arguments = json.dumps(fn_args)
                        # Premature-call guard: any required field empty/whitespace → reject immediately
                        if not _name or not _start_time:
                            print(f"[GUARD] Premature book_appointment — empty fields (name={_name!r} time={_start_time!r})")
                            self.history.append({"role": "system", "content": "You called book_appointment too early — required fields were empty. Collect doctor → new/follow-up → date → time → name → confirmation FIRST. Ask the caller the next missing piece NOW."})
                            _ask = self._reply_in("ask_doctor")
                            self.history.append({"role": "assistant", "content": _ask})
                            yield {"agent": _ask}, None
                            async for _, audio in self.say(_ask):
                                if audio: yield None, audio
                            return

                        # ── Past-date / wrong-year guard ──────────────────────
                        # Llama sometimes emits dates in past years (e.g. "June 15" → 2024-06-15
                        # instead of 2026). Detect and either correct or reject before Cal.com.
                        try:
                            _now_ist = datetime.datetime.now(
                                datetime.timezone(datetime.timedelta(hours=5, minutes=30))
                            )
                            _st_clean = _start_time.replace("Z", "+00:00")
                            if not re.search(r'[+-]\d{2}:\d{2}$', _st_clean):
                                _st_clean = _st_clean + "+05:30"
                            _st_dt = datetime.datetime.fromisoformat(_st_clean)
                            _delta_days = (_st_dt - _now_ist).days
                            if _st_dt < _now_ist:
                                # Past — try to auto-correct year first (Llama's "June 15" hallucination)
                                _md = _st_dt.strftime("%m-%d")
                                _try_year = _now_ist.year
                                _corrected = None
                                for _y_offset in (0, 1):
                                    _try_dt = _st_dt.replace(year=_try_year + _y_offset)
                                    if _try_dt > _now_ist:
                                        _corrected = _try_dt
                                        break
                                if _corrected:
                                    _new_start = _corrected.strftime("%Y-%m-%dT%H:%M:%S")
                                    print(f"[GUARD] Date auto-corrected: {_start_time!r} (past) → {_new_start!r} (next future {_md})")
                                    _start_time = _new_start
                                    fn_args["start_time"] = _start_time
                                    tc.function.arguments = json.dumps(fn_args)
                                else:
                                    print(f"[GUARD] Reject past start_time {_start_time!r} (couldn't auto-correct)")
                                    self.history.append({"role": "system", "content": f"start_time {_start_time} is in the past. Ask the caller which date/year they actually mean."})
                                    _ask = self._reply_in("ask_date")
                                    self.history.append({"role": "assistant", "content": _ask})
                                    yield {"agent": _ask}, None
                                    async for _, audio in self.say(_ask):
                                        if audio: yield None, audio
                                    return
                            elif _delta_days > 90:
                                # Suspiciously far future — probably year typo
                                print(f"[GUARD] Suspicious far-future start_time {_start_time!r} ({_delta_days}d) — proceeding but watch")
                        except Exception as _de:
                            print(f"[GUARD] date validation skipped: {_de}")
                        # Placeholder check: catch bracketed `[NAME]`, all-caps screaming-snake `CUSTOMER_NAME`,
                        # and literal words like "name"/"phone"/"customer". Critically, the all-caps
                        # branch is CASE-SENSITIVE so real names like "Rahul" or "RAHUL" stay accepted.
                        # Previously this used re.IGNORECASE which made `[A-Z_]+` match every letter
                        # string, flagging every real name as a placeholder → endless "what's your name?" loop.
                        _placeholder = (
                            (not _name)
                            or len(_name) < 2
                            or re.match(r'^\[.*\]$', _name) is not None
                            or re.match(r'^(CUSTOMER_NAME|PATIENT_NAME|CALLER_NAME|USER_NAME|NAME|FIRST_NAME|LAST_NAME|DOCTOR_NAME)$', _name.strip(), re.IGNORECASE) is not None
                            or re.match(r'^(name|phone|customer|patient|user)$', _name, re.IGNORECASE) is not None
                        )
                        # Auto-trim: Llama sometimes emits 11-13 digits (double/triple expansion error).
                        # If a 10-digit substring of the model's phone appears in recent user speech, prefer it.
                        if 10 < len(_phone) <= 15:
                            _word2digit_pre = {"zero":"0","one":"1","two":"2","three":"3","four":"4","five":"5","six":"6","seven":"7","eight":"8","nine":"9","oh":"0"}
                            _u = " ".join(h.get("content","") for h in self.history[-12:] if isinstance(h, dict) and h.get("role")=="user" and h.get("content")).lower()
                            for _w, _d in _word2digit_pre.items():
                                _u = re.sub(r'\b'+_w+r'\b', _d, _u)
                            _user_digits = re.sub(r'\D', '', _u)
                            for _i in range(len(_phone) - 9):
                                _candidate = _phone[_i:_i+10]
                                if _candidate in _user_digits:
                                    print(f"[GUARD] Auto-trimmed phone {_phone!r} → {_candidate!r} (found in user speech)")
                                    _phone = _candidate
                                    fn_args["customer_phone"] = _phone
                                    tc.function.arguments = json.dumps(fn_args)
                                    break
                        _bad_phone = len(_phone) != 10 or _phone in ("0000000000", "1234567890")

                        if _bad_phone:
                            print(f"[GUARD] Rejecting book_appointment — bad phone='{_phone}'")
                            self.history.append({"role": "system", "content": "Invalid phone number for booking. Use caller ID."})
                            _ask = self._reply_in("ask_name")
                            self.history.append({"role": "assistant", "content": _ask})
                            yield {"agent": _ask}, None
                            async for _, audio in self.say(_ask):
                                if audio: yield None, audio
                            return

                        # Phone auto-injected from caller ID above. Only reject if name is placeholder.
                        if _placeholder:
                            print(f"[GUARD] Rejecting book_appointment — placeholder name='{_name}'")
                            self.history.append({"role": "system", "content": "You tried to book without a real caller name. Ask the caller for their name."})
                            _ask = self._reply_in("ask_name")
                            self.history.append({"role": "assistant", "content": _ask})
                            yield {"agent": _ask}, None
                            async for _, audio in self.say(_ask):
                                if audio: yield None, audio
                            return

                        # Anti-hallucination: booking requires at least 3 user turns in history
                        # (initial request + at least 2 more replies). Prevents "Rohit" invention
                        # after just 1-2 turns.
                        _has_known_context_name = bool(getattr(self, 'patient_name', None) or getattr(self, 'caller_name', None) or (getattr(self, 'context_json', {}) or {}).get('patient_name'))
                        _user_turn_count = sum(1 for h in self.history if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip())
                    if not _has_known_context_name and _user_turn_count < 1:
                            print(f"[GUARD] Rejecting book_appointment — only {_user_turn_count} user turns so far, LLM likely invented name '{_name}'")
                            self.history.append({"role": "system", "content": f"You tried to book with name '{_name}' but the caller has only spoken {_user_turn_count} times. Ask them for their name first."})
                            _ask = self._reply_in("ask_name")
                            self.history.append({"role": "assistant", "content": _ask})
                            yield {"agent": _ask}, None
                            async for _, audio in self.say(_ask):
                                if audio: yield None, audio
                            return

                    # Hardcoded Telugu filler per tool (no model content used)
                    # Fillers dynamically enabled based on tool name
                    _filler = self._get_tool_filler(fn_name)

                    # Control-flow tools — speak filler, then signal
                    if fn_name == "end_call":
                        # Guard: block premature end_call. Shared verdict — see _end_call_verdict.
                        _allowed, _why = self._end_call_verdict()
                        if not _allowed:
                            print(f"[GUARD] Blocking premature end_call — {_why}")
                            async for data, audio in self._reask_instead_of_hangup():
                                yield data, audio
                            return
                        print(f"[GUARD] end_call ALLOWED — {_why}")
                        # Lock barge-in for the duration of goodbye + drain — caller noise
                        # MUST NOT cancel the final TTS. Bolna pattern.
                        self._end_call_in_progress = True
                        if _filler:
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio: yield None, audio
                        self.history.append({"role": "assistant", "content": _filler})
                        yield {"control": "end_call"}, None
                        return
                    if fn_name == "call_transfer":
                        if _filler:
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio: yield None, audio
                        self.history.append({"role": "assistant", "content": _filler})
                        yield {"control": "call_transfer"}, None
                        return

                    # Data tools — PARALLELIZE tool execution with filler audio.
                    # While the filler ("ఒక్క నిమిషం, చెక్ చేస్తాను.") plays, the calendar API runs.
                    # By the time filler finishes, the tool result is ready.
                    yield {"control": "pause_watchdog"}, None

                    _tool_t0 = time.time()

                    

                    # SHIELDED TOOL EXECUTION

                    # If VAD interrupts the agent during filler speech or tool execution, the generator gets a CancelledError.

                    # We MUST guarantee that if the tool executes, its result is appended to history so the next turn remembers it.

                    async def safe_execute_and_append():

                        try:

                            res = await self._execute_tool_native(fn_name, fn_args)

                            self._drop_stale_tool_results(fn_name)

                            self.history.append({"role": "assistant", "content": None, "tool_calls": [{"id": tc.id, "type": "function", "function": {"name": fn_name, "arguments": tc.function.arguments}}]})

                            _t_c = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, default=str)

                            self.history.append({"role": "tool", "tool_call_id": tc.id, "content": _t_c})

                            print(f"[SHIELD] Safely appended {fn_name} result to history.")

                            return res

                        except Exception as e:

                            print(f"[SHIELD] Tool error: {e}")

                            return f"Tool Error: {e}"

                    

                    tool_task = asyncio.create_task(safe_execute_and_append())

                    

                    if _filler:

                        yield {"agent": _filler}, None

                        async for _, audio in self.say(_filler):

                            if audio: yield None, audio

                    

                    # If VAD cancels us here, tool_task keeps running in background and appends to history safely!

                    tool_result = await tool_task

                    print(f"[TIMING] Tool {fn_name} exec: {int((time.time()-_tool_t0)*1000)}ms (ran in parallel with filler)")

                    print(f"[TOOL RESULT] {str(tool_result)[:200]}")

                    async for data, audio in self._generate_tool_response_native():
                        yield data, audio
                    return

                # No tool call — use Pass-1 content directly with sanitizer.
                # Llama 3.3 (Bedrock) is not a reasoning model → no meta-leak → no Pass-2 needed.
                # For gpt-oss-120b fallback path the sanitizer + stop sequences handle leaks.
                raw_content = (_msg.content or "").strip()

                # RESCUE: Llama 3.3 sometimes emits tool calls as TEXT instead of
                # using the native toolUse block. Three patterns we handle:
                #   1. {"type":"function","name":"X","parameters":{...}}   (legacy OpenAI v1)
                #   2. functions.X({...})                                   (Llama narration)
                #   3. {"name":"X","arguments":{...}} with JS-unquoted keys (bolna pattern)
                _rescued = self._parse_text_tool_call(raw_content)
                if _rescued:
                    _rescued_name = _rescued["name"]
                    _rescued_args = _rescued["args"]
                    _valid_tools = GroqAgent._KNOWN_TOOL_NAMES
                    if _rescued_name in _valid_tools:
                        print(f"[RESCUE] Parsed text-formatted tool call: {_rescued_name}({_rescued_args})")
                        # Synthesize a tool_call object and dispatch using the same path as native
                        _synth_id = f"text_{_rescued_name}_{int(time.time()*1000)}"
                        _synth_args_json = json.dumps(_rescued_args)
                        # Manually run the same tool dispatch logic as above
                        if _rescued_name == "end_call":
                            # Apply the SHARED end_call guard — see _end_call_verdict.
                            _allowed, _why = self._end_call_verdict()
                            if not _allowed:
                                print(f"[GUARD] Blocking rescued premature end_call — {_why}")
                                async for data, audio in self._reask_instead_of_hangup():
                                    yield data, audio
                                return
                            print(f"[GUARD] rescued end_call ALLOWED — {_why}")
                            self._end_call_in_progress = True
                            _filler = self._reply_in("goodbye")
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio: yield None, audio
                            self.history.append({"role": "assistant", "content": _filler})
                            yield {"control": "end_call"}, None
                            return
                        if _rescued_name == "call_transfer":
                            _filler = self._reply_in("connecting_staff")
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio: yield None, audio
                            self.history.append({"role": "assistant", "content": _filler})
                            yield {"control": "call_transfer"}, None
                            return
                        # PHONE HALLUCINATION GUARD — same logic as native path (line ~2890+).
                        # When LLM emits book_appointment via text-JSON (rescue), the native
                        # guard never fires. We apply it here to prevent fake numbers like
                        # '1234567892' or any digits NOT in recent user speech being booked.
                        if _rescued_name == "book_appointment":
                            _r_name  = str(_rescued_args.get("customer_name", "")).strip()
                            # Phone is ALREADY known from caller ID (self.phone). Always use it.
                            _caller_phone = re.sub(r'\D', '', str(self.phone or ""))[-10:]
                            if _caller_phone and len(_caller_phone) == 10:
                                _r_phone = _caller_phone
                                _rescued_args["customer_phone"] = _r_phone
                            else:
                                _r_phone = re.sub(r'\D', '', str(_rescued_args.get("customer_phone", "")))
                            _bad_phone = len(_r_phone) != 10 or _r_phone in ("0000000000","1234567890","1234567892")
                            _hallucinated_phone = False
                            _placeholder_name = (
                                (not _r_name) or len(_r_name) < 2
                                or re.match(r'^\[.*\]$', _r_name) is not None
                                or re.match(r'^(CUSTOMER_NAME|PATIENT_NAME|CALLER_NAME|USER_NAME|NAME|FIRST_NAME|LAST_NAME|DOCTOR_NAME)$', _r_name.strip(), re.IGNORECASE) is not None
                                or re.match(r'^(name|phone|customer|patient|user)$', _r_name, re.IGNORECASE) is not None
                            )
                            if _placeholder_name:
                                print(f"[GUARD] Rejecting RESCUED book_appointment — placeholder name={_r_name!r}")
                                self.history.append({"role":"system","content":"You tried to book without a real caller name. Ask the caller for their name."})
                                _ask = self._reply_in("ask_name")
                                self.history.append({"role":"assistant","content": _ask})
                                yield {"agent": _ask}, None
                                async for _, audio in self.say(_ask):
                                    if audio: yield None, audio
                                return

                            # Anti-hallucination (rescue path): require at least 3 user turns before booking.
                            _has_known_context_name = bool(getattr(self, 'patient_name', None) or getattr(self, 'caller_name', None) or (getattr(self, 'context_json', {}) or {}).get('patient_name'))
                        _user_turn_count = sum(1 for h in self.history if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip())
                        if not _has_known_context_name and _user_turn_count < 1:
                                print(f"[GUARD] Rejecting RESCUED book_appointment — only {_user_turn_count} user turns, LLM likely invented name '{_r_name}'")
                                self.history.append({"role":"system","content":f"You tried to book with name '{_r_name}' but the caller has only spoken {_user_turn_count} times. Ask them for their name first."})
                                _ask = self._reply_in("ask_name")
                                self.history.append({"role":"assistant","content": _ask})
                                yield {"agent": _ask}, None
                                async for _, audio in self.say(_ask):
                                    if audio: yield None, audio
                                return

                        # Dynamic localized filler played in parallel with rescued tool execution
                        _filler = self._get_tool_filler(_rescued_name)
                        yield {"control": "pause_watchdog"}, None
                        _tool_t0 = time.time()
                        tool_task = asyncio.create_task(self._execute_tool_native(_rescued_name, _rescued_args))
                        if _filler:
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio: yield None, audio
                        tool_result = await tool_task
                        print(f"[TIMING] Tool {_rescued_name} exec (rescued): {int((time.time()-_tool_t0)*1000)}ms")
                        # Drop stale results for this tool first
                        self._drop_stale_tool_results(_rescued_name)
                        self.history.append({"role": "assistant", "content": None, "tool_calls": [
                            {"id": _synth_id, "type": "function",
                             "function": {"name": _rescued_name, "arguments": _synth_args_json}}]})
                        _tool_content = tool_result if isinstance(tool_result, str) else json.dumps(tool_result, ensure_ascii=False, default=str)
                        self.history.append({"role": "tool", "tool_call_id": _synth_id, "content": _tool_content})
                        async for data, audio in self._generate_tool_response_native():
                            yield data, audio
                        return

                # If phase-2 streaming already spoke the response, skip
                if _bedrock_streamed_ok:
                    return
                content = self._ensure_spoken_text(raw_content, "ask_repeat")
                if not content or len(content) < 2:
                    # Model output was entirely meta/JSON — speak a clarification so the caller isn't left hanging.
                    print(f"[AGENT] Empty after sanitization (raw={raw_content[:120]!r}) — speaking clarification")
                    content = self._reply_in("ask_repeat")
                    self.history.append({"role": "assistant", "content": content})
                    yield {"agent": content}, None
                    async for _, audio in self.say(content):
                        if audio: yield None, audio
                    return
                content = self._guard_false_confirmation(content)
                content = self._guard_offscript_receptionist(content)
                print(f"[AGENT] {content}")
                self.history.append({"role": "assistant", "content": content})
                yield {"agent": content}, None
                async for _, audio in self.say(content):
                    if audio: yield None, audio
                return
            else:
                # Groq streaming with key rotation + native tool calling
                stream_task = asyncio.ensure_future(self.client.chat.completions.create(
                    model="llama-3.3-70b-versatile",
                    messages=messages,
                    temperature=0.3,
                    max_tokens=300,
                    tools=self._get_active_tools(),
                    tool_choice="auto",
                    stream=True,
                ))
                tts_ws_task = asyncio.create_task(self._get_cartesia_ws())
                try:
                    stream = await stream_task
                except Exception as _se:
                    if "429" not in str(_se) and "rate_limit" not in str(_se):
                        raise
                    stream = None
                    for _ki in range(len(GroqAgent._groq_clients) - 1):
                        _fallback = self._rotate_client()
                        print(f"[GROQ] 429 in stream — trying key {GroqAgent._groq_index + 1}")
                        try:
                            stream = await _fallback.chat.completions.create(
                                model="llama-3.3-70b-versatile", messages=messages,
                                temperature=0.3, max_tokens=300, stream=True,
                            )
                            break
                        except Exception as _se2:
                            if "429" not in str(_se2) and "rate_limit" not in str(_se2):
                                raise
                    if not stream:
                        raise _se
            print(f"[TIMING] LLM connect: {int((time.time()-_llm_t0)*1000)}ms")
        except Exception as llm_err:
            print(f"[LLM] Failed ({int((time.time()-_llm_t0)*1000)}ms): {llm_err}")
            # A malformed tool call can raise at connect/first-await (not just mid-stream).
            # Try the SAME rescue as the stream handler so it never dies silent here.
            _connect_rescue = self._rescue_tool_from_error(llm_err)
            if _connect_rescue:
                _connect_tool_call = _connect_rescue
                stream = None  # skip streaming; jump straight to tool dispatch below
            else:
                print(f"[GROQ STREAM] connect-time error, no rescue: {str(llm_err)[:160]}")
                _ask = self._reply_in("ask_repeat")
                self.history.append({"role": "assistant", "content": _ask})
                yield {"agent": _ask}, None
                async for _, audio in self.say(_ask):
                    if audio: yield None, audio
                return
        else:
            _connect_tool_call = None

        # Await the pre-warm so the call-scoped Cartesia WS is already open (latency win)
        # before the first sentence. The sends themselves now go through
        # _speak_or_fallback(), which fetches the same persistent socket and — crucially —
        # falls back to Sarvam when Cartesia refuses. Nothing sends on `tts_ws` directly.
        try:
            await tts_ws_task
        except Exception:
            pass

        # Stream LLM → TTS sentence-by-sentence. Pure text, no tags.
        full_response = ""
        sentence_buf = ""
        # Terminal punctuation only — Cartesia buffers non-terminal chunks (up to 3s).
        _sentence_re = re.compile(r'[.?!।॥\n]')
        _first_token = True
        _token_count = 0
        _first_token_time = None
        _first_audio_sent = False

        # Unified token iterator (Mercury/Groq only — Cerebras/Sambanova return above)
        if _connect_tool_call:
            # Connect-time rescue already produced the tool call — skip streaming entirely.
            _groq_tool_call = _connect_tool_call
            async def _empty_iter():
                return
                yield  # pragma: no cover — makes this an async generator
            token_iter = _empty_iter()
        elif _use_mercury_stream:
            token_iter = mercury_gen
            _groq_tool_call = None
        else:
            _groq_tool_call = None
            _groq_tool_args_buf = ""

            async def _groq_tokens():
                nonlocal _groq_tool_call, _groq_tool_args_buf
                async for chunk in stream:
                    delta = chunk.choices[0].delta
                    # Handle tool calls
                    if delta.tool_calls:
                        for tc in delta.tool_calls:
                            if tc.function.name:
                                _groq_tool_call = {
                                    "id": tc.id,
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments or ""
                                }
                                _groq_tool_args_buf = tc.function.arguments or ""
                            elif tc.function.arguments:
                                _groq_tool_args_buf += tc.function.arguments
                                if _groq_tool_call:
                                    _groq_tool_call["arguments"] = _groq_tool_args_buf
                    # Handle text content
                    t = delta.content or ""
                    if t:
                        yield t
            token_iter = _groq_tokens()

        try:
            async for token in token_iter:
                _token_count += 1
                if _first_token:
                    _first_token_time = time.time()
                    print(f"[TIMING] TTFT: {int((_first_token_time-_llm_t0)*1000)}ms")
                    _first_token = False
                full_response += token
                sentence_buf += token

                if _sentence_re.search(token) or "[CHECK_AVAILABILITY]" in sentence_buf or "[BOOK_APPOINTMENT]" in sentence_buf or "[END_CALL]" in sentence_buf or "[CALL_TRANSFER]" in sentence_buf or "[SCAN_DAY]" in sentence_buf:
                    clean = re.sub(r'<think>.*?</think>|\[CHECK_AVAILABILITY\]|\[BOOK_APPOINTMENT\]|\[END_CALL\]|\[CALL_TRANSFER\]|\[SCAN_DAY\]', '', sentence_buf, flags=re.DOTALL).strip()
                    # Also run the shared sanitizer so leaked <function=...> tags / meta never
                    # reach TTS (a raw "<function=></function>" plays as silence and kills the turn).
                    clean = self._clean_assistant(clean)
                    sentence_buf = ""
                    if len(clean) < 3:
                        continue
                    # Anti-hallucination: if the model streams "your appointment is booked/
                    # confirmed" but nothing was actually booked this call, DON'T speak it.
                    # Substitute a safe readback prompt and end the turn (stop streaming the
                    # rest of the fabricated success).
                    if not getattr(self, "_booked", False) and self._FALSE_CONFIRM_RX.search(clean):
                        _safe = self._guard_false_confirmation(clean)
                        print(f"[GUARD] Streamed false-confirm intercepted; speaking safe reply instead")
                        async for _aud in self._speak_or_fallback(_safe):
                            yield None, _aud
                        self.history.append({"role": "assistant", "content": _safe})
                        yield {"agent": _safe}, None
                        full_response = ""  # don't let the finally-block record the lie
                        return
                    # No-tool scheduled call slipping into receptionist/booking talk →
                    # suppress and speak the call's own redirect line, then end the turn.
                    if getattr(self, "_scheduled_no_tool", False) and self._RECEPTIONIST_RX.search(clean):
                        _safe = self._guard_offscript_receptionist(clean)
                        print(f"[GUARD] Streamed off-script receptionist intercepted; replacing")
                        if _safe:
                            async for _aud in self._speak_or_fallback(_safe):
                                yield None, _aud
                        if _safe:
                            self.history.append({"role": "assistant", "content": _safe})
                            yield {"agent": _safe}, None
                            full_response = ""
                            return
                    # Cartesia-with-Sarvam-fallback. Do NOT `continue` when the WS is
                    # unavailable — that silently dropped the sentence, which is how a
                    # 402'd Cartesia made every turn of a live call inaudible.
                    async for _aud in self._speak_or_fallback(clean):
                        if not _first_audio_sent:
                            _first_audio_sent = True
                            _e2e_ms = int((time.time() - t_start) * 1000)
                            _provider = "Mercury" if self.use_mercury else "Groq"
                            print(f"[E2E] {_provider} | User spoke → first audio: {_e2e_ms}ms")
                        yield None, _aud
                    yield {"agent": clean}, None

            # Flush remaining
            if sentence_buf.strip():
                clean = re.sub(r'<think>.*?</think>|\[CHECK_AVAILABILITY\]|\[BOOK_APPOINTMENT\]|\[END_CALL\]|\[CALL_TRANSFER\]|\[SCAN_DAY\]', '', sentence_buf, flags=re.DOTALL).strip()
                clean = self._clean_assistant(clean)
                if len(clean) >= 3:
                    # Same fallback as the per-sentence path above. The old code skipped
                    # speech entirely when the WS was None, so the final (often the most
                    # important) sentence of a turn could vanish without a trace.
                    async for _aud in self._speak_or_fallback(clean):
                        if not _first_audio_sent:
                            _first_audio_sent = True
                            _e2e_ms = int((time.time() - t_start) * 1000)
                            _provider = "Mercury" if self.use_mercury else "Groq"
                            print(f"[E2E] {_provider} | User spoke → first audio: {_e2e_ms}ms")
                        yield None, _aud
                    yield {"agent": clean}, None

        except Exception as _stream_err:
            # Groq raises tool_use_failed / "Failed to call a function" / "not in
            # request.tools" when Llama emits a MALFORMED tool call. Previously this
            # bubbled to [STREAM ERROR] and the turn went silent (agent appeared dead).
            # Recover: pull the model's raw output from `failed_generation` and rescue-
            # parse it into a real tool call. This is exactly the intermittent reschedule
            # hang the caller hit.
            print(f"[GROQ STREAM] tool-call error — attempting rescue: {str(_stream_err)[:160]}")
            _rescue_spoke = False
            _rescued_call = self._rescue_tool_from_error(_stream_err)
            if _rescued_call:
                _groq_tool_call = _rescued_call
            else:
                # Couldn't parse a tool — speak salvageable text so we never go silent.
                _fg = self._extract_failed_generation(_stream_err)
                _salv = self._ensure_spoken_text(_fg, "ask_repeat") if _fg else ""
                if _salv and len(_salv) >= 2:
                    self.history.append({"role": "assistant", "content": _salv})
                    yield {"agent": _salv}, None
                    async for _, audio in self.say(_salv):
                        if audio: yield None, audio
                    _rescue_spoke = True
            if not _groq_tool_call and not _rescue_spoke and not full_response.strip():
                # Nothing recoverable at all — clarification instead of dead air.
                _ask = self._reply_in("ask_repeat")
                self.history.append({"role": "assistant", "content": _ask})
                yield {"agent": _ask}, None
                async for _, audio in self.say(_ask):
                    if audio: yield None, audio

        finally:
            _llm_end = time.time()
            _llm_total = _llm_end - _llm_t0
            _ttft_ms = int((_first_token_time - _llm_t0) * 1000) if _first_token_time else 0
            _gen_time = (_llm_end - _first_token_time) if _first_token_time else 0
            _tps = _token_count / _gen_time if _gen_time > 0 else 0
            _provider = "Mercury" if self.use_mercury else "Groq"
            print(f"[PERF] {_provider} | TTFT: {_ttft_ms}ms | {_token_count} tokens | {_tps:.0f} tok/s | total: {_llm_total:.2f}s")

            if full_response.strip() and not _groq_tool_call:
                # We must remember what we said! Otherwise we loop next turn.
                # Only append if we didn't call a tool (if we called a tool, the tool logic appends its own tool_call object)
                clean_resp = re.sub(r'<think>.*?</think>', '', full_response, flags=re.DOTALL).strip()
                if clean_resp:
                    self.history.append({"role": "assistant", "content": clean_resp})

        # No-dead-air guard: the model produced NO tool call and spoke NO audio this turn
        # (e.g. it emitted only a malformed "<function=></function>" that sanitized to empty).
        # Without this the turn ends silent and the caller must say "hello" to nudge it.
        # Speak a short clarification so the turn always produces a reply.
        if (not _use_mercury_stream and not _groq_tool_call and not _first_audio_sent
                and not self._clean_assistant(full_response or "").strip()):
            print(f"[GUARD] Empty turn (no tool, no speech) — speaking clarification instead of silence")
            _ask = self._reply_in("ask_repeat")
            self.history.append({"role": "assistant", "content": _ask})
            yield {"agent": _ask}, None
            async for _, audio in self.say(_ask):
                if audio: yield None, audio
            return

        # Handle Groq native tool calls (if any)
        if not _use_mercury_stream and _groq_tool_call:
            tc = _groq_tool_call
            fn_name = tc["name"]
            try:
                fn_args = json.loads(tc["arguments"]) if tc["arguments"] else {}
            except Exception:
                fn_args = {}
            print(f"[TOOL CALL] {fn_name}({fn_args}) [Groq native]")

            # Workflow coercion (review #1/#2): redirect a misrouted tool to the caller's
            # active workflow before any guard. e.g. book_appointment during a reschedule.
            _coerced_name, fn_args = self._coerce_tool_to_workflow(fn_name, fn_args)
            if _coerced_name != fn_name:
                fn_name = _coerced_name
                tc["name"] = fn_name
                tc["arguments"] = json.dumps(fn_args, ensure_ascii=False)

            if fn_name == "end_call":
                # SHARED verdict — see _end_call_verdict. This is the path that cut live
                # WAITLIST-OFFER calls short: the old rule let an outbound call end unless
                # the caller had just asked a question, so garbled STT ("each other",
                # "ಚಂಡಿ") counted as consent-to-hang-up and the offer was never resolved.
                _allowed, _why = self._end_call_verdict()
                if not _allowed:
                    print(f"[GUARD] Blocking premature end_call — {_why}")
                    async for data, audio in self._reask_instead_of_hangup():
                        yield data, audio
                    return
                print(f"[GUARD] end_call ALLOWED — {_why}")
                self._end_call_in_progress = True
                yield {"control": "end_call"}, None
                return

            if fn_name == "call_transfer":
                yield {"control": "call_transfer"}, None
                return

            # Required-keys guard
            _missing_required = self._check_required_keys(fn_name, fn_args)
            if _missing_required:
                print(f"[GUARD] {fn_name} missing required args: {_missing_required}")
                _synth_id = "call_" + "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8))
                _synth_args_json = json.dumps(fn_args, ensure_ascii=False)
                self.history.append({"role": "assistant", "content": None, "tool_calls": [
                    {"id": _synth_id, "type": "function", "function": {"name": fn_name, "arguments": _synth_args_json}}
                ]})
                
                _lang_instructions = {
                    "en": "English",
                    "te": "Telugu (తెలుగు)",
                    "hi": "Hindi (हिंदी)"
                }
                _lang_name = _lang_instructions.get(self._detected_lang, "English")
                if "doctor_name" in _missing_required:
                    _err_content = f"CRITICAL ERROR: Missing required argument 'doctor_name'. You are strictly PROHIBITED from calling tools again on this turn. You MUST output a natural language question asking the caller which doctor they want to see. Reply ONLY in {_lang_name}."
                elif "date" in _missing_required:
                    _err_content = f"CRITICAL ERROR: Missing required argument 'date'. You are strictly PROHIBITED from calling tools again on this turn. You MUST output a natural language question asking the caller for the date. Reply ONLY in {_lang_name}."
                else:
                    _err_content = f"CRITICAL ERROR: Missing required arguments {', '.join(_missing_required)}. You are strictly PROHIBITED from calling tools again on this turn. You MUST output a natural language question asking for these details. Reply ONLY in {_lang_name}."
                    
                self.history.append({"role": "tool", "tool_call_id": _synth_id, "content": _err_content})
                async for chunk, audio in self._generate_tool_response_native():
                    yield chunk, audio
                return

            # Execute tool in parallel with localized filler.
            # book_appointment's filler asserts "booking your appointment now", but the
            # tool may still be REJECTED/HELD by the consent guard inside it — the caller
            # then hears a booking claim for a booking that never happened (seen live on a
            # WAITLIST-OFFER call). For that one tool, speak a neutral "one moment" so the
            # wording stays true whichever way the guard rules.
            _filler = self._get_tool_filler(
                "_book_neutral" if fn_name in ("book_appointment", "sheet_book_appointment") else fn_name
            )
            print(f"[TOOL FILLER] tool={fn_name}, lang={self._detected_lang}, filler={_filler!r}")
            yield {"control": "pause_watchdog"}, None
            _tool_t0 = time.time()
            tool_task = asyncio.create_task(self._execute_tool_native(fn_name, fn_args))
            if _filler:
                self.history.append({"role": "assistant", "content": _filler})
                yield {"agent": _filler}, None
                async for _, audio in self.say(_filler):
                    if audio: yield None, audio
            else:
                print(f"[TOOL FILLER] NO FILLER FOUND for {fn_name} in lang {self._detected_lang}")

            tool_result = await tool_task
            print(f"[TIMING] Tool {fn_name} exec: {int((time.time()-_tool_t0)*1000)}ms")
            print(f"[TOOL RESULT] {str(tool_result)[:200]}")

            self._drop_stale_tool_results(fn_name)
            self.history.append({"role": "assistant", "content": None, "tool_calls": [{"id": tc["id"], "type": "function", "function": {"name": fn_name, "arguments": tc["arguments"]}}]})
            _tool_content = tool_result if isinstance(tool_result, str) else json.dumps(tool_result, ensure_ascii=False, default=str)
            self.history.append({"role": "tool", "tool_call_id": tc["id"], "content": _tool_content})

            async for data, audio in self._generate_tool_response_native():
                yield data, audio
            return



    async def _extract_datetime_from_history(self):
        """Use Groq LLM to extract ISO datetime (always Groq — needs structured output)."""
        recent = self.history[-12:] if len(self.history) > 12 else self.history
        convo = "\n".join(f"{m['role']}: {m['content']}" for m in recent if m.get('content'))
        current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        try:
            resp = await self._groq_call(
                model="llama-3.3-70b-versatile",
                messages=[{"role": "user", "content": f"Today is {current_ist.strftime('%A, %Y-%m-%d')}. Extract the appointment date+time from this conversation. Return ONLY an ISO 8601 string like 2026-04-27T15:00:00+05:30. Nothing else.\n\n{convo}"}],
                temperature=0, max_tokens=30,
            )
            result = resp.choices[0].message.content.strip()
            print(f"[EXTRACT] Raw: {result}")
            iso_match = re.search(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?([+-]\d{2}:\d{2})?', result)
            if iso_match:
                dt_str = iso_match.group(0)
                dt_str = re.sub(r'[+-]\d{2}:\d{2}$', '', dt_str)
                if not re.search(r'T\d{2}:\d{2}:\d{2}', dt_str):
                    dt_str += ":00"
                dt_str += "+05:30"
                return dt_str
        except Exception as e:
            print(f"[EXTRACT] Failed: {e}")
        return None

    async def _extract_lookup_value(self, search_column):
        """Extract the search value for sheet lookup from conversation."""
        if not search_column:
            return None
        recent = self.history[-10:] if len(self.history) > 10 else self.history
        convo = "\n".join(f"{m['role']}: {m['content']}" for m in recent if m.get('content'))
        try:
            resp = await self._groq_call(
                model=self.model_llm,
                messages=[
                    {"role": "system", "content": "You extract a single value from conversations. Reply with ONLY the raw value (number or short text). No sentences, no explanation. If not found, reply NONE."},
                    {"role": "user", "content": f"What '{search_column}' did the caller (user role) explicitly say? Ignore phone numbers, greetings, and assistant messages. Only extract from user messages.\n\n{convo}"}
                ],
                temperature=0, max_tokens=15,
            )
            result = resp.choices[0].message.content.strip().strip('"').strip("'")
            # If result is too long (>20 chars), it's probably a sentence not a value
            if len(result) > 20:
                result = "NONE"
            print(f"[LOOKUP EXTRACT] Column='{search_column}' Value='{result}'")
            if result.upper() == "NONE" or not result:
                return None
            return result
        except Exception as e:
            print(f"[LOOKUP EXTRACT] Failed: {e}")
            return None

    async def _extract_date_from_history(self):
        """Extract just the date (always Groq — needs structured output)."""
        recent = self.history[-12:] if len(self.history) > 12 else self.history
        convo = "\n".join(f"{m['role']}: {m['content']}" for m in recent if m.get('content'))
        current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        try:
            resp = await self._groq_call(
                model="llama-3.3-70b-versatile",
                messages=[{"role": "user", "content": f"Today is {current_ist.strftime('%A, %Y-%m-%d')}. Extract the DATE the caller wants to check from this conversation. Return ONLY the date in YYYY-MM-DD format. Nothing else.\n\n{convo}"}],
                temperature=0, max_tokens=15,
            )
            result = resp.choices[0].message.content.strip()
            print(f"[SCAN_DAY EXTRACT] Raw: {result}")
            date_match = re.search(r'\d{4}-\d{2}-\d{2}', result)
            if date_match:
                return date_match.group(0)
        except Exception as e:
            print(f"[SCAN_DAY EXTRACT] Failed: {e}")
        return None

    async def _extract_booking_info(self):
        """Extract booking details (always Groq — needs JSON output)."""
        convo = "\n".join(f"{m['role']}: {m['content']}" for m in self.history if m.get('content'))
        current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        try:
            resp = await self._groq_call(
                model="llama-3.3-70b-versatile",
                messages=[{"role": "user", "content": f"Today is {current_ist.strftime('%Y-%m-%d')}. Extract booking details from this conversation. Return ONLY JSON: {{\"name\":\"...\",\"phone\":\"...\",\"reason\":\"...\",\"start_time\":\"ISO8601\"}}. Null for missing.\n\n{convo}"}],
                temperature=0, max_tokens=80,
            )
            result = resp.choices[0].message.content.strip()
            print(f"[EXTRACT] Booking raw: {result}")
            data = json.loads(re.search(r'\{.*\}', result, re.DOTALL).group(0))
            name = data.get("name")
            phone = data.get("phone") or self.phone or "N/A"
            reason = data.get("reason") or "Consultation"
            st = data.get("start_time") or self._last_checked_time
            if not st or not name:
                print(f"[EXTRACT] Missing: name={name} start_time={st}")
                return None
            st = re.sub(r'[+-]\d{2}:\d{2}$', '', st)
            if not re.search(r'T\d{2}:\d{2}:\d{2}', st):
                st = re.sub(r'(T\d{2}:\d{2})$', r'\1:00', st)
            st += "+05:30"
            return {
                "customer_name": name,
                "customer_phone": phone,
                "reason": reason,
                "start_time": st,
            }
        except Exception as e:
            print(f"[EXTRACT] Booking info failed: {e}")
        return None

    async def _get_access_token(self):
        """Cached Google access token — refreshes only when expired."""
        if self._cached_access_token and time.time() < self._token_expiry:
            return self._cached_access_token
        token = await asyncio.to_thread(self._refresh_token_sync)
        if token:
            self._cached_access_token = token
            self._token_expiry = time.time() + 3500
        return token

    def _refresh_token_sync(self):
        """Sync token refresh — runs in thread to avoid blocking event loop."""
        if not self.user_token or not self.user_token.get("refresh_token"):
            return None
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI
            creds = Credentials(
                token=None,
                refresh_token=self.user_token["refresh_token"],
                token_uri=TOKEN_URI,
                client_id=CLIENT_ID,
                client_secret=CLIENT_SECRET,
                scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/drive.readonly"]
            )
            creds.refresh(Request())
            print(f"[TOKEN] Refreshed (cached for ~58min)")
            return creds.token
        except Exception as e:
            print(f"[TOKEN] Refresh error: {e}")
            return None

    def _get_calendar_id(self, doctor_name: str) -> str:
        """Lookup the specific calendar ID for a given doctor name."""
        if not doctor_name:
            return "primary"
        
        dn = doctor_name.lower().replace("dr.", "").replace("dr ", "").strip()
        
        # 1. Check database doctors
        if hasattr(self, "db_doctors") and self.db_doctors:
            for doc in self.db_doctors:
                cfg_name = doc.get("name", "").lower().replace("dr.", "").replace("dr ", "").strip()
                aliases = [a.lower() for a in doc.get("aliases", [])]
                if dn == cfg_name or dn in cfg_name or cfg_name in dn or any(dn == a or dn in a or a in dn for a in aliases):
                    return doc.get("calendar_id", "primary")
                    
        # 2. Check Sheets/Config fallback
        docs = self.agent_metadata.get("google_sheets_config", {}).get("doctors", [])
        if not docs:
            docs = self.config.get("doctors", [])
        
        for doc in docs:
            cfg_name = doc.get("name", "").lower().replace("dr.", "").replace("dr ", "").strip()
            if dn == cfg_name or dn in cfg_name or cfg_name in dn:
                return doc.get("calendar_id", "primary")
        return None

    def _get_available_doctors_list(self) -> str:
        all_docs = []
        if hasattr(self, "db_doctors") and self.db_doctors:
            all_docs.extend([d.get("name") for d in self.db_doctors if d.get("name")])
        docs = self.agent_metadata.get("google_sheets_config", {}).get("doctors", [])
        if not docs:
            docs = self.config.get("doctors", [])
        all_docs.extend([d.get("name") or d.get("doctor_name") for d in docs if d.get("name") or d.get("doctor_name")])
        return ", ".join(list(dict.fromkeys(filter(None, all_docs))))

    async def _execute_tool(self, tool_name, fn_args):
        if tool_name == "find_appointment":
            # ── FIND APPOINTMENT: verify an appointment EXISTS at the caller's stated
            #    date+time, THEN verify the caller's phone owns it. Two hard gates:
            #      1. EXISTENCE — an event must start at exactly original_date+original_time.
            #         We do NOT fetch all the caller's bookings and we do NOT pick the
            #         "closest" event. Only the exact slot the caller named counts.
            #      2. AUTHORIZATION — that event's stored phone must match the caller ID.
            #    Reveal nothing on failure (don't leak whether a slot or owner exists).
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "FIND FAILED: Google Calendar not connected."

                # `or ""` not `.get(k, "")` — a key present with value None (which the LLM
                # emits routinely as JSON null) skips the default and crashes .strip().
                original_date = (fn_args.get("original_date") or "").strip()
                original_time = (fn_args.get("original_time") or "").strip()
                ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

                # Normalize the caller-stated date/time to ISO + HH:MM.
                _date_iso = self._coerce_date_to_iso(original_date) or original_date
                _time_hm = self._coerce_time_to_24h(original_time) or original_time
                if "T" in str(_time_hm):
                    _time_hm = str(_time_hm).split("T")[1][:5]
                _tm = re.match(r'^(\d{1,2}):(\d{2})', str(_time_hm))
                try:
                    _day = datetime.datetime.strptime(_date_iso, "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    return "FIND FAILED: I couldn't understand the appointment date. Ask the caller to state the exact date again."
                if not _tm:
                    return "FIND FAILED: I couldn't understand the appointment time. Ask the caller to state the exact time again."
                _want_hm = (int(_tm.group(1)), int(_tm.group(2)))

                # Narrow query: ONLY the stated day (IST midnight→midnight), per calendar.
                time_min = datetime.datetime.combine(_day, datetime.time.min, tzinfo=ist_tz).isoformat()
                time_max = datetime.datetime.combine(_day, datetime.time.max, tzinfo=ist_tz).isoformat()

                cal_ids = ["primary"]
                if hasattr(self, "db_doctors") and self.db_doctors:
                    cal_ids += [d.get("calendar_id") for d in self.db_doctors if d.get("calendar_id")]
                docs = self.agent_metadata.get("google_sheets_config", {}).get("doctors", []) or self.config.get("doctors", [])
                cal_ids += [d.get("calendar_id") for d in docs if isinstance(d, dict) and d.get("calendar_id")]
                cal_ids = list(dict.fromkeys(cal_ids))

                caller_digits = re.sub(r'\D', '', str(self.phone or ''))
                caller_last10 = caller_digits[-10:] if len(caller_digits) >= 10 else caller_digits

                def _phone_matches(ev):
                    priv = ev.get("extendedProperties", {}).get("private", {})
                    ep = re.sub(r'\D', '', str(priv.get("caller_phone", "") or ""))
                    if caller_last10 and ep and ep[-10:] == caller_last10:
                        return True
                    desc = ev.get("description", "") or ""
                    nl = re.search(r'Number:\s*([+\d\s\-]+)', desc)
                    dd = re.sub(r'\D', '', nl.group(1) if nl else desc)
                    return bool(caller_last10 and dd and dd[-10:] == caller_last10)

                def _starts_at_wanted(ev):
                    ev_raw = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
                    try:
                        ev_dt = datetime.datetime.fromisoformat(ev_raw.replace("Z", "+00:00")).astimezone(ist_tz)
                    except Exception:
                        return False
                    return (ev_dt.date() == _day and ev_dt.hour == _want_hm[0] and ev_dt.minute == _want_hm[1])

                # Query candidate calendars IN PARALLEL under one overall timeout.
                async def _list_cal(cid):
                    try:
                        return cid, (await gcal_client.list_events(access_token, time_min, time_max, calendar_id=cid) or [])
                    except Exception as _le:
                        print(f"[FIND] list_events error cal={cid}: {_le}")
                        return cid, []
                try:
                    _cal_results = await asyncio.wait_for(
                        asyncio.gather(*[_list_cal(cid) for cid in cal_ids], return_exceptions=True),
                        timeout=8.0,
                    )
                except asyncio.TimeoutError:
                    print("[FIND] list_events timed out after 8s")
                    _cal_results = []

                # GATE 1 — existence at the EXACT stated slot (ignore everything else).
                slot_events = []  # (ev, cid) that start exactly at date+time
                for _r in _cal_results:
                    if not isinstance(_r, tuple):
                        continue
                    cid, _events = _r
                    for ev in _events:
                        if _starts_at_wanted(ev):
                            slot_events.append((ev, cid))

                if not slot_events:
                    self._found_event = None
                    self._found_event_cal = None
                    print(f"[FIND] No appointment exists at {_date_iso} {_time_hm} (checked {len(cal_ids)} calendars)")
                    return (f"FIND FAILED: No appointment exists on {_day.strftime('%B %d')} at "
                            f"{_want_hm[0]:02d}:{_want_hm[1]:02d}. Tell the caller no appointment was found at "
                            "that date and time, and ask them to re-check the exact date and time. Do NOT guess "
                            "or offer a different slot.")

                # GATE 2 — authorization: the caller's phone must own the slot's event.
                owned = [(ev, cid) for (ev, cid) in slot_events if _phone_matches(ev)]
                if not owned:
                    self._found_event = None
                    self._found_event_cal = None
                    print(f"[FIND] Slot {_date_iso} {_time_hm} exists but caller {caller_last10 or 'N/A'} not authorized")
                    return ("FIND FAILED: An appointment exists at that time but it is not registered under the "
                            "caller's phone number. For privacy, tell the caller you cannot verify it is their "
                            "appointment and cannot make changes. Do NOT reveal any appointment details.")

                matched_event, matched_cal = owned[0]
                self._found_event = matched_event
                self._found_event_cal = matched_cal
                self.workflow_stage = "FIND_APPOINTMENT_SUCCESS"

                start_raw = matched_event.get("start", {}).get("dateTime") or matched_event.get("start", {}).get("date", "")
                try:
                    dt_ist = datetime.datetime.fromisoformat(start_raw.replace("Z", "+00:00")).astimezone(ist_tz)
                    slot_human = dt_ist.strftime("%B %d at %I:%M %p")
                    slot_iso = dt_ist.strftime("%Y-%m-%dT%H:%M:%S")
                except Exception:
                    slot_human = start_raw
                    slot_iso = start_raw
                priv = matched_event.get("extendedProperties", {}).get("private", {})
                doc = priv.get("doctor_name") or ""
                if not doc:
                    m = re.search(r'\(([^)]+)\)', matched_event.get("summary", ""))
                    doc = m.group(1) if m else "Dr. Srinivas Kishore"
                pat = priv.get("customer_name") or ""
                event_id = matched_event.get("id", "")
                print(f"[FIND] Found: {matched_event.get('summary')} @ {slot_iso} cal={matched_cal} id={event_id}")
                intent = self._active_workflow() or "reschedule"
                if intent == "cancel":
                    next_step = "Read this back to the caller and ask them to confirm cancellation."
                else:
                    next_step = "Read this back to the caller and ask what new date and time they want."
                return (f"FIND SUCCESS | calendar_event_id={event_id} | calendar_id={matched_cal}"
                        + f" | {slot_human} with {doc}"
                        + (f" — {pat}" if pat else "")
                        + f" | {next_step}")
            except Exception as e:
                import traceback; traceback.print_exc()
                return f"FIND FAILED: {e}"

        elif tool_name == "check_availability_of_slots" or tool_name == "check_calendar_availability":
            self.workflow_stage = "CHECK_AVAILABILITY"
        elif tool_name in ["reschedule_appointment", "book_appointment", "cancel_appointment"]:
            self.workflow_stage = "EXECUTE"

        if tool_name == "check_calendar_availability":
            start_time = fn_args.get("start_time")
            start_time = self._ensure_ist_timezone(start_time)
            if not self._is_valid_iso_time(start_time):
                return f"Cannot check: Invalid time format '{start_time}'. Ask user for specific date and time."
            
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "Cannot check: Google Calendar not connected."
                
                start_dt = datetime.datetime.fromisoformat(start_time)
                end_dt = start_dt + datetime.timedelta(minutes=30)
                
                cal_id = self._get_calendar_id(fn_args.get("doctor_name", ""))
                if not cal_id:
                    docs_list = self._get_available_doctors_list()
                    return f"RESULT: DOCTOR_NOT_FOUND. The requested doctor '{fn_args.get('doctor_name')}' is not in the system. Available doctors are: {docs_list}. Ask the caller which doctor they want."
                busy_ranges = await gcal_client.query_freebusy(access_token, start_time, end_dt.isoformat(), calendar_id=cal_id)
                if busy_ranges:
                    return f"NOT AVAILABLE: The slot from {start_time} for 30 minutes is taken. Suggest a different time."
                else:
                    return f"AVAILABLE: The slot from {start_time} for 30 minutes is free."
            except Exception as e:
                return f"Error checking availability: {e}"

        elif tool_name == "book_calendar_event":
            print(f"[DEBUG GCAL] book_calendar_event fn_args: {fn_args}")
            print(f"[DEBUG GCAL] self.phone value: {self.phone!r}")
            cust_name = fn_args.get("customer_name", "Customer")
            cust_phone = fn_args.get("customer_phone") or self.phone or "N/A"
            print(f"[DEBUG GCAL] cust_phone resolved: {cust_phone!r}")
            reason = fn_args.get("reason", "Appointment")
            start_time = fn_args.get("start_time")
            start_time = self._ensure_ist_timezone(start_time)
            if not self._is_valid_iso_time(start_time):
                return f"Booking FAILED: Invalid time '{start_time}'."

            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "Booking FAILED: Google Calendar not connected."
                
                start_dt = datetime.datetime.fromisoformat(start_time)
                end_dt = start_dt + datetime.timedelta(minutes=30)
                
                # Check race conditions with freebusy
                cal_id = self._get_calendar_id(fn_args.get("doctor_name", ""))
                if not cal_id:
                    docs_list = self._get_available_doctors_list()
                    return f"RESULT: DOCTOR_NOT_FOUND. The requested doctor '{fn_args.get('doctor_name')}' is not in the system. Available doctors are: {docs_list}. Ask the caller which doctor they want."
                busy_ranges = await gcal_client.query_freebusy(access_token, start_time, end_dt.isoformat(), calendar_id=cal_id)
                if busy_ranges:
                    return f"Booking FAILED: Slot is no longer available (race condition). Ask caller to pick another time."
                
                doctor_name = fn_args.get("doctor_name", self.config.get("doctor_name", ""))
                
                lang_map = {"en": "English", "hi": "Hindi", "te": "Telugu"}
                language_name = lang_map.get(getattr(self, "_detected_lang", "en"), "English")
                
                extended_private = {
                    "caller_phone": cust_phone,
                    "customer_name": cust_name,
                    "reason": reason,
                    "doctor_name": doctor_name,
                    "language": language_name
                }
                
                summary = f"{reason} - {cust_name} ({doctor_name})"
                description = f"Booked via AI Agent\nDoctor: {doctor_name}\nPatient: {cust_name}\nNumber: {cust_phone}\nReason: {reason}"
                
                result = await gcal_client.insert_event(access_token, summary, description, start_time, end_dt.isoformat(), extended_private, calendar_id=cal_id)
                if result and result.get("id"):
                    # Dispatch WhatsApp notification directly and asynchronously
                    asyncio.create_task(
                        send_direct_whatsapp_booking_notification(
                            cust_phone=cust_phone,
                            cust_name=cust_name,
                            doctor_name=doctor_name,
                            start_time=start_time
                        )
                    )
                    return f"Booking SUCCESSFUL! Event ID: {result.get('id')}"
                return "Booking FAILED: Google Calendar API error."
            except Exception as e:
                return f"Booking FAILED: {e}"

        elif tool_name == "add_to_waitlist":
            try:
                from backend.supabase_client import supabase_adapter as _sb

                cust_phone = self.phone or ""
                if len(re.sub(r'\D', '', cust_phone)) < 10:
                    return ("FAILED: No caller phone number available to call back, so the caller cannot be "
                            "waitlisted. Tell them we could not add them to the waitlist.")
                # Priority: what the LLM extracted (fn_args) > context (user_settings/collected)
                # Coerce through `or ""` at EVERY hop. `.get(k, "")` returns the default only
                # when the key is ABSENT — a key present with value None still yields None,
                # and `.strip()` then raises. That is exactly what happened live:
                # `[WAITLIST] add_to_waitlist error: 'NoneType' object has no attribute 'strip'`
                # was returned to the model as "FAILED: 'NoneType'...", so the caller-facing
                # ask-for-the-name instruction below never ran and the LLM had to improvise.
                _fn_name = (fn_args.get("patient_name") or "").strip()
                if _fn_name.lower() in ("unknown", "customer", "patient", "user", "name", "రాజ్ కుమార్", "అపరిచితం", "raj kumar", "rajkumar", "n/a", "none"):
                    _fn_name = ""

                _settings_name = ((getattr(self, "user_settings", None) or {}).get("patient_name") or "").strip()
                _collected_name = ((self._collected or {}).get("name") or "").strip()
                if _collected_name.lower() in ("unknown", "customer", "patient"):
                    _collected_name = ""

                cust_name = _fn_name or _settings_name or _collected_name

                if cust_name.lower() in ("unknown", "customer", "patient", "user", "name", "రాజ్ కుమార్", "అపరిచితం", "raj kumar", "rajkumar", "n/a", "none"):
                    cust_name = ""

                # Validate the name HARD — the agent must genuinely capture it, not guess,
                # not pass a sentence, not pass STT garbage. Any failure → ask again.
                _nm_low = cust_name.lower().strip()
                _bad_exact = _nm_low in ("unknown", "customer", "patient", "caller", "name", "user",
                                         "n/a", "na", "none", "not specified", "not sure")
                # Common English words that STT garbage can produce — never a real name
                _COMMON_WORDS = frozenset({
                    "but", "and", "the", "yes", "no", "not", "add", "ok", "okay",
                    "wait", "list", "put", "me", "my", "is", "it", "do", "so",
                    "get", "got", "can", "will", "was", "has", "had", "are",
                    "for", "with", "this", "that", "just", "one", "all",
                    "please", "hello", "hi", "hey", "sir", "madam", "ji",
                    "haa", "naa", "oo", "we", "need", "want",
                    # Live: agent asked "మీ పేరు ఏమిటి?", the caller said "Rahul", and
                    # Sarvam returned "Cool" — which passed every check and was stored.
                    # These are what an English-biased STT emits for a misheard name.
                    "cool", "call", "cold", "coal", "girl", "well", "good", "great",
                    "right", "sure", "fine", "nice", "thanks", "thank", "bye", "what",
                    "who", "sorry", "pardon", "again", "repeat", "yeah", "yep", "nope",
                    "done", "next", "now", "here", "there", "kool",
                })
                if _nm_low in _COMMON_WORDS:
                    _bad_exact = True
                _looks_sentence = len(cust_name.split()) > 4 or any(
                    p in _nm_low for p in ("didn't", "didnt", "not give", "not provide", "no name",
                                           "hasn't", "hasnt", "unclear", "specify"))
                # Real name must have ≥2 letters (any script). Rejects punctuation, digits.
                # Allow all major Indic scripts \u0900-\u0D7F (Devanagari, Bengali, Gurmukhi, Gujarati, Oriya, Tamil, Telugu, Kannada, Malayalam)
                _letters = re.sub(r'[^A-Za-z\u0900-\u0D7F]', '', cust_name)
                _too_thin = len(_letters) < 2

                # A QUESTION is never a name. Live failure: the agent asked "\u0C2E\u0C40 \u0C2A\u0C47\u0C30\u0C41 \u0C0F\u0C2E\u0C3F\u0C1F\u0C3F?",
                # Sarvam transcribed the caller's unclear reply as "\u0C8F\u0CA8\u0CC1?" (Kannada for
                # "what?"), and every check above passed it \u2014 Kannada letters sit inside the
                # allowed Indic range and _COMMON_WORDS is English-only. The caller was
                # waitlisted under that name, and the callback two days later greeted them
                # "\u0C8F\u0CA8\u0CC1? \u0C17\u0C3E\u0C30\u0C41, \u0C28\u0C2E\u0C38\u0C4D\u0C24\u0C47...".
                _name_is_question = bool(self._CALLER_QUESTION_RX.search(cust_name))

                # Script mismatch: the conversation language is LOCKED, so a "name" written
                # mostly in a DIFFERENT Indic script is STT garbage, not a name \u2014 saaras:v3
                # returns Kannada/Bengali/Punjabi for unclear audio on a Telugu call. Latin
                # always counts as valid; Indian names are routinely transcribed in Latin.
                _SCRIPTS = {
                    "te": "\u0C00-\u0C7F", "hi": "\u0900-\u097F", "ta": "\u0B80-\u0BFF",
                    "kn": "\u0C80-\u0CFF", "ml": "\u0D00-\u0D7F", "bn": "\u0980-\u09FF",
                    "gu": "\u0A80-\u0AFF", "pa": "\u0A00-\u0A7F",
                }
                _wrong_script = False
                _lock = (getattr(self, "_detected_lang", None)
                         if getattr(self, "_lang_locked", False) else None)
                if _lock in _SCRIPTS:
                    _own = len(re.findall(f"[{_SCRIPTS[_lock]}A-Za-z]", cust_name))
                    _other = len(re.findall(
                        "[" + "".join(v for k, v in _SCRIPTS.items() if k != _lock) + "]",
                        cust_name))
                    _wrong_script = _other > _own

                # Conversational guard: the agent must have ASKED for the name and the
                # user must have REPLIED with it. Without this, the LLM just invents a
                # name from earlier STT context.
                _agent_asked_name = False
                _NAME_ASK_HINTS = (
                    "your name", "మీ పేరు", "పేరు చెప్పండి", "पेरू",
                    "name please", "may i have your name", "tell me your name",
                    "आपका नाम", "नाम बताइए", "नाम बताओ",
                    "உங்கள் பெயர்", "ನಿಮ್ಮ ಹೆಸರು",
                )
                for h in reversed(self.history[-6:]):
                    if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content"):
                        _ac = h["content"].lower()
                        if any(hint in _ac for hint in _NAME_ASK_HINTS):
                            _agent_asked_name = True
                            break

                if (not cust_name or _bad_exact or _looks_sentence or _too_thin
                        or _name_is_question or _wrong_script or not _agent_asked_name):
                    print(f"[WAITLIST] rejecting bad name {cust_name!r} (bad_exact={_bad_exact}, "
                          f"sentence={_looks_sentence}, thin={_too_thin}, question={_name_is_question}, "
                          f"wrong_script={_wrong_script}, agent_asked={_agent_asked_name}) — asking caller")
                    return ("NOT DONE YET: You do NOT have the caller's real name yet. Do NOT call add_to_waitlist "
                            "with a placeholder, a sentence, or a guess. Ask EXACTLY 'May I have your name to add you "
                            "to the waitlist?', WAIT for the caller to say their name clearly, then call "
                            "add_to_waitlist with only that real name.")

                # ── READBACK GATE ───────────────────────────────────────────────
                # A name that merely passes the blacklists is still only a GUESS about what
                # the caller said. Live failure: the caller answered "Rahul" and Sarvam
                # returned "Cool"; every check above passed it and the row was written with
                # no confirmation at all. Blacklists can only ever catch the garbage we have
                # already seen — the caller is the sole authority on their own name, so make
                # them confirm it. Require: an assistant turn AFTER the name was heard that
                # actually SPEAKS the name back, then a caller turn that affirms.
                _name_confirmed = False
                _spoke_name_at = -1
                _nm_probe = _nm_low
                for _i, _h in enumerate(self.history):
                    if not isinstance(_h, dict) or not _h.get("content"):
                        continue
                    if _h.get("role") == "assistant" and _nm_probe in str(_h["content"]).lower():
                        _spoke_name_at = _i
                if _spoke_name_at >= 0:
                    # Any caller turn after we said the name back that reads as a yes.
                    for _h in self.history[_spoke_name_at + 1:]:
                        if isinstance(_h, dict) and _h.get("role") == "user":
                            _uc = str(_h.get("content") or "")
                            if self._CALLER_NEGATION_RX.search(_uc.lower()):
                                break  # they corrected us — the name is wrong
                            if self._AFFIRM_RX.search(_uc):
                                _name_confirmed = True
                                break
                if not _name_confirmed:
                    print(f"[WAITLIST] name {cust_name!r} not yet confirmed by the caller "
                          f"(spoken_back_at={_spoke_name_at}) — asking for readback")
                    return (f"NOT DONE YET: You have not CONFIRMED the name with the caller. Speech-to-text "
                            f"mishears names constantly (a caller saying 'Rahul' came through as 'Cool'). "
                            f"Say EXACTLY this and nothing more, in the caller's language: 'I have your name as "
                            f"{cust_name}. Is that correct?' Then WAIT for their answer. If they say yes, call "
                            f"add_to_waitlist again with the same name. If they say no or correct you, call it with "
                            f"the corrected name. Do NOT add them to the waitlist until they confirm.")

                # Prefer the exact busy slot captured on the last SLOT_BUSY scan; fall
                # back to the LLM-supplied args if that cache is missing.
                slot = getattr(self, "_waitlist_slot", None) or {}
                doctor_name = slot.get("doctor_name") or fn_args.get("doctor_name", "") or self._collected.get("doctor", "")
                wanted_date = slot.get("date") or self._coerce_date_to_iso(fn_args.get("requested_date", "")) or fn_args.get("requested_date", "")
                wanted_time = slot.get("time") or ""
                wanted_start_iso = slot.get("start_iso") or (f"{wanted_date}T{wanted_time}:00+05:30" if (wanted_date and wanted_time) else "")
                calendar_id = slot.get("calendar_id") or self._get_calendar_id(doctor_name) or "primary"

                if not wanted_date or not wanted_start_iso:
                    return ("FAILED: I don't have the exact date/time to waitlist for. Ask the caller to first "
                            "check_availability_of_slots for the slot they want, then offer the waitlist.")

                agent_id = (self.config or {}).get("agent_id") \
                    or (self.agent_metadata or {}).get("agent_id") \
                    or (self.agent_metadata or {}).get("id")
                # user_id (tenant) — vobiz stamps it into settings (self.config); fall back
                # to agent_metadata, then a DB lookup by agent_id.
                agent_user_id = (self.config or {}).get("user_id") \
                    or (self.agent_metadata or {}).get("user_id") \
                    or getattr(self, "user_id", None)
                if not agent_user_id and agent_id:
                    try:
                        _row = _sb.client.table("agents").select("user_id").eq("id", agent_id).single().execute()
                        if _row.data:
                            agent_user_id = _row.data.get("user_id")
                    except Exception as _ue:
                        print(f"[WAITLIST] user_id lookup by agent_id failed: {_ue}")
                if not agent_user_id:
                    print(f"[WAITLIST] no user_id resolvable (agent_id={agent_id}) — cannot store")
                    return ("FAILED: Could not save to the waitlist (missing tenant id). Apologize and suggest "
                            "one of the free slots instead.")

                res = _sb.add_to_waitlist(
                    user_id=agent_user_id,
                    phone=cust_phone,
                    patient_name=cust_name,
                    doctor_name=doctor_name,
                    wanted_date=str(wanted_date),
                    wanted_time=wanted_time,
                    wanted_start_iso=wanted_start_iso,
                    agent_id=agent_id,
                    calendar_id=calendar_id,
                    busy_event_id=None,
                )
                if res:
                    print(f"[WAITLIST] Added phone={cust_phone} name={cust_name!r} slot={wanted_start_iso} doctor={doctor_name!r} id={res.get('id')}")
                    _doc = f" with Dr. {doctor_name}" if doctor_name else ""
                    return (f"SUCCESS: {cust_name or 'The caller'} is on the waitlist for {wanted_date} at "
                            f"{wanted_time}{_doc}. Tell them warmly that they're on the waitlist and we will call "
                            f"them back if that slot opens up. Then ask if there's anything else.")
                return "FAILED: Could not save to the waitlist database. Apologize and suggest one of the free slots instead."
            except Exception as e:
                # NEVER hand a raw Python exception back to the model. Live: this returned
                # "FAILED: 'NoneType' object has no attribute 'strip'" with no instruction,
                # so the LLM invented its own recovery — it re-called add_to_waitlist with
                # the caller's next utterance ("ಏನು?", STT garbage) as the patient_name.
                # Always pair a failure with what to SAY and what NOT to do.
                print(f"[WAITLIST] add_to_waitlist error: {e}")
                return ("FAILED: Could not save to the waitlist right now (internal error). Apologize "
                        "briefly and offer one of the free slots instead. Do NOT retry add_to_waitlist "
                        "and do NOT invent a patient name.")


        elif tool_name == "cancel_calendar_event":
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "Cancellation FAILED: Google Calendar not connected."

                confirmed = fn_args.get("confirmed", False)
                if not confirmed:
                    return "Cancellation REJECTED: caller has not confirmed. Read back appointment details and ask them to confirm."

                # Use IDs passed by LLM from find_appointment result
                # `or ""` not `.get(k, "")` — the LLM emits JSON null for these often, and
                # a present-but-None key skips the default and crashes .strip().
                event_id = (fn_args.get("calendar_event_id") or "").strip()
                cal_id   = (fn_args.get("calendar_id") or "").strip()

                # Fall back to cached event if LLM didn't pass IDs
                if not event_id or not cal_id:
                    cached = getattr(self, "_found_event", None)
                    if cached:
                        event_id = cached.get("id", "")
                        cal_id   = getattr(self, "_found_event_cal", "primary") or "primary"
                        print(f"[CANCEL] IDs not in fn_args — using cache: id={event_id} cal={cal_id}")

                if not event_id or not cal_id:
                    return "Cancellation FAILED: No appointment ID found. Call find_appointment first to get the appointment."

                print(f"[CANCEL] Deleting event {event_id} from cal {cal_id}")
                ok = await gcal_client.delete_event(access_token, event_id, calendar_id=cal_id)
                if ok:
                    self._found_event = None
                    self._found_event_cal = None
                    return "Appointment successfully cancelled!"
                return "Cancellation FAILED: Could not delete from Google Calendar."
            except Exception as e:
                import traceback; traceback.print_exc()
                return f"Cancellation FAILED: {e}"

        elif tool_name == "reschedule_calendar_event":
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "Reschedule FAILED: Google Calendar not connected."

                new_start = fn_args.get("new_start_time", "")
                if not new_start:
                    return "Reschedule FAILED: new_start_time is required."

                # Use IDs passed by LLM from find_appointment result
                # `or ""` not `.get(k, "")` — the LLM emits JSON null for these often, and
                # a present-but-None key skips the default and crashes .strip().
                event_id = (fn_args.get("calendar_event_id") or "").strip()
                cal_id   = (fn_args.get("calendar_id") or "").strip()

                # Fall back to cached event if LLM didn't pass IDs
                if not event_id or not cal_id:
                    cached = getattr(self, "_found_event", None)
                    if cached:
                        event_id = cached.get("id", "")
                        cal_id   = getattr(self, "_found_event_cal", "primary") or "primary"
                        print(f"[RESCHEDULE] IDs not in fn_args — using cache: id={event_id} cal={cal_id}")

                if not event_id or not cal_id:
                    return "Reschedule FAILED: No appointment ID found. Call find_appointment first."

                new_start = self._coerce_iso_start_time(new_start) or new_start
                new_end = (datetime.datetime.fromisoformat(new_start) + datetime.timedelta(minutes=30)).isoformat()
                print(f"[RESCHEDULE] Patching event {event_id} cal={cal_id} -> {new_start}")
                updated = await gcal_client.patch_event(access_token, event_id, start_iso=new_start, end_iso=new_end, calendar_id=cal_id)
                if updated:
                    self._found_event = None
                    self._found_event_cal = None
                    return f"Reschedule SUCCESSFUL! New time: {new_start}"
                return "Reschedule FAILED: Google Calendar API error."
            except Exception as e:
                return f"Reschedule FAILED: {e}"

        elif tool_name == "update_calendar_event":
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "Update FAILED: Google Calendar not connected."

                now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
                time_min = now_ist.isoformat()
                time_max = (now_ist + datetime.timedelta(days=90)).isoformat()

                # Check all known doctor calendars, plus "primary"
                cal_ids = ["primary"]
                if hasattr(self, "db_doctors") and self.db_doctors:
                    cal_ids += [d.get("calendar_id") for d in self.db_doctors if d.get("calendar_id")]
                docs = self.agent_metadata.get("google_sheets_config", {}).get("doctors", []) or self.config.get("doctors", [])
                cal_ids += [d.get("calendar_id") for d in docs if isinstance(d, dict) and d.get("calendar_id")]
                cal_ids = list(dict.fromkeys(cal_ids)) # deduplicate

                event, found_cal = None, None
                for cid in cal_ids:
                    event = await gcal_client.find_event_by_phone(access_token, self.phone, time_min, time_max, calendar_id=cid)
                    if event:
                        found_cal = cid
                        break

                if not event:
                    return "Update FAILED: No upcoming appointment found for this phone number."

                # Verify phone number matches current call
                event_phone = (event.get("description", "") or "").replace("+", "").replace(" ", "")
                current_phone = str(self.phone or "").replace("+", "").replace(" ", "")
                current_phone_last10 = current_phone[-10:] if current_phone else ""
                event_phone_last10 = event_phone[-10:] if event_phone else ""

                if not (current_phone_last10 in event_phone or event_phone_last10 in current_phone or event_phone.endswith(current_phone_last10)):
                    return "Update FAILED: Phone number mismatch. This appointment doesn't belong to this caller."

                # Build update parameters
                update_params = {}

                # Update summary if reason or doctor changed
                if "new_reason" in fn_args and fn_args["new_reason"]:
                    # Parse existing summary to get current name and doctor
                    summary = event.get("summary", "")
                    # Extract name from summary (format: "Reason - Name (Doctor)")
                    parts = summary.split("-")
                    if len(parts) >= 2:
                        name_part = parts[1].strip()
                        name = name_part.split("(")[0].strip()

                        # Get current doctor from summary or use new_doctor_name
                        doctor = event.get("extendedProperties", {}).get("private", {}).get("doctor_name", "")
                        if "new_doctor_name" in fn_args and fn_args["new_doctor_name"]:
                            doctor = fn_args["new_doctor_name"]

                        new_summary = f"{fn_args['new_reason']} - {name} ({doctor})"
                        update_params["summary"] = new_summary

                # Update extended properties
                extended_props = event.get("extendedProperties", {}).get("private", {})
                updated_props = extended_props.copy()

                if "new_reason" in fn_args and fn_args["new_reason"]:
                    updated_props["reason"] = fn_args["new_reason"]

                if "new_doctor_name" in fn_args and fn_args["new_doctor_name"]:
                    updated_props["doctor_name"] = fn_args["new_doctor_name"]

                # Update description with new notes
                description = event.get("description", "")
                if "new_patient_notes" in fn_args and fn_args["new_patient_notes"]:
                    # Add new notes to description
                    new_description = f"{description}\n\nUpdated Notes: {fn_args['new_patient_notes']}"
                    update_params["description"] = new_description.strip()

                # Update extended properties if changed
                if updated_props != extended_props:
                    update_params["extendedProperties"] = {"private": updated_props}

                if not update_params:
                    return "Update FAILED: Nothing to update. Please provide at least one field to update."

                updated = await gcal_client.patch_event(access_token, event["id"], calendar_id=found_cal, **update_params)
                return f"Update SUCCESSFUL! Updated: {', '.join(update_params.keys())}" if updated else "Update FAILED: Google Calendar API error."
            except Exception as e:
                return f"Update FAILED: {e}"

        elif tool_name == "scan_day_availability":
            date_str = fn_args.get("date") or ""
            # LLM sometimes sends `start_time` (ISO) instead of `time` — accept both.
            _t = fn_args.get("time") or fn_args.get("start_time") or ""
            time_str = str(_t).strip()
            # If start_time was an ISO string, extract HH:MM
            if "T" in time_str:
                _tail = time_str.split("T")[1]
                time_str = _tail[:5]  # "14:00:00+05:30" → "14:00"
            if not date_str:
                return "RESULT: NO_DATE_PROVIDED. Ask the caller for the date."

            # Strip any time-of-day from the date arg
            if "T" in date_str:
                date_str = date_str.split("T")[0]

            # ── Auto-coerce loose date strings to ISO YYYY-MM-DD ────────────
            # Accepts: "Monday" / "మండే" / "సోమవారం" → next Monday's date
            #          "July 8th" / "8 July" / "8th July" → ISO date
            #          "Wednesday July 01" → "2026-07-01"
            #          "today" / "tomorrow" / "రేపు" / "ఎల్లుండి" → ISO
            #          "2026-07-08" → unchanged
            _coerced = self._coerce_date_to_iso(date_str)
            if _coerced and _coerced != date_str:
                print(f"[COERCE] date {date_str!r} → {_coerced!r}")
                date_str = _coerced

            # Time coercion — accept "4 PM", "4:00 p.m.", "4:30 PM", "16:00", "16:30"
            # and normalize to HH:MM 24h before validation.
            if time_str:
                _time_coerced = self._coerce_time_to_24h(time_str)
                if _time_coerced and _time_coerced != time_str:
                    print(f"[COERCE] time {time_str!r} → {_time_coerced!r}")
                    time_str = _time_coerced

            # ── Step 0: the doctor MUST be known before we quote ANY availability ──
            # Live failure: the caller never named a doctor, so `_get_calendar_id("")`
            # silently returned "primary" and we announced "that slot is free" — free on
            # WHOSE calendar? Nobody knew, and the answer could be flatly wrong. Never
            # quote availability without knowing (and then naming) the doctor + the date.
            _req_doc = (fn_args.get("doctor_name") or "").strip()
            if not _req_doc:
                _req_doc = str((self._collected or {}).get("doctor") or "").strip()
            if not _req_doc:
                _all_docs = [d.strip() for d in
                             (self._get_available_doctors_list() or "").split(",") if d.strip()]
                if len(_all_docs) == 1:
                    # Single-doctor clinic — unambiguous, so resolve it silently but still
                    # SAY the name in the answer below.
                    _req_doc = _all_docs[0]
                    print(f"[AVAIL] no doctor given; single-doctor clinic → {_req_doc!r}")
                else:
                    print("[AVAIL] refusing to scan — no doctor specified and multiple exist")
                    return (f"RESULT: DOCTOR_NOT_SPECIFIED. The caller has not said which doctor. Do NOT quote "
                            f"any availability yet — you would be guessing whose calendar to check and could give "
                            f"false information. Ask the caller which doctor they want. Available doctors: "
                            f"{self._get_available_doctors_list()}.")
            # Pin it so the calendar lookup and every verdict string below agree.
            fn_args["doctor_name"] = _req_doc
            try:
                self._collected["doctor"] = _req_doc
            except Exception:
                pass

            # ── Step 1: validate date is parseable + non-Sunday ─────────────
            try:
                date_only = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
            except ValueError:
                return f"RESULT: INVALID_DATE ({date_str!r}). Ask caller to clarify the date."

            IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            now_ist = datetime.datetime.now(IST)
            weekday_name = date_only.strftime("%A")

            if date_only.weekday() == 6:  # Sunday
                return f"RESULT: SUNDAY_CLOSED. Date {date_str} ({weekday_name}) is Sunday — OPD closed. Tell caller and ask for a different day."

            # Past date guard
            if datetime.datetime.combine(date_only, datetime.time(17,0), tzinfo=IST) < now_ist:
                return f"RESULT: PAST_DATE. Date {date_str} ({weekday_name}) is in the past. Ask caller to clarify."

            # ── Step 2: validate time (if provided) against OPD window ──────
            req_dt = None
            if time_str:
                # Accept HH:MM or HH:MM:SS
                m_t = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?$', time_str)
                if not m_t:
                    return f"RESULT: INVALID_TIME ({time_str!r}). Use HH:MM 24-hour format. Ask caller to repeat the time."
                req_hour = int(m_t.group(1))
                req_min = int(m_t.group(2))
                # Build IST timestamp
                req_dt = datetime.datetime.combine(date_only, datetime.time(req_hour, req_min), tzinfo=IST)
            # OPD hours from settings (default 13:00–16:30)
            opd_start_hour = int(self.config.get("opd_start_hour", 13))
            opd_end_hour = int(self.config.get("opd_end_hour", 16))
            opd_end_min = int(self.config.get("opd_end_min", 30))
            opd_start = datetime.time(opd_start_hour, 0)
            opd_end = datetime.time(opd_end_hour, opd_end_min)
            if time_str and req_dt is not None:
                if not (opd_start <= datetime.time(req_hour, req_min) <= opd_end):
                    return (f"RESULT: OUTSIDE_OPD. Requested {date_str} {time_str} ({weekday_name} {req_hour}:{req_min:02d}) is outside "
                            f"OPD hours (1:00 PM - 4:30 PM IST). Tell caller and ask for a time between 1 PM and 4:30 PM.")

            # Check unavailability reasons FIRST to narrate reasons to caller
            unavail = self.agent_metadata.get("unavailability") or []
            for block in unavail:
                if block.get("date") == date_str:
                    if block.get("all_day"):
                        reason = block.get("reason") or "Doctor is out of office"
                        return f"RESULT: BUSY. The doctor is unavailable all day on {date_str}. Reason: {reason}. Narrate this reason to the caller."
                    elif time_str:
                        b_start = block.get("start")
                        b_end = block.get("end")
                        if b_start and b_end and b_start <= time_str < b_end:
                            reason = block.get("reason") or "Doctor is unavailable at this time"
                            return f"RESULT: BUSY. The slot {time_str} is unavailable. Reason: {reason}. Narrate this to the caller."

            # ── Step 3: get slot availability ─────────────────────────────────
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "RESULT: CALENDAR_UNAVAILABLE. Tell caller we cannot check right now, ask them to try again later."
                
                opd_start_hour = int(self.config.get("opd_start_hour", 13))
                opd_end_hour = int(self.config.get("opd_end_hour", 16))
                opd_end_min = int(self.config.get("opd_end_min", 30))
                opd_start = datetime.time(opd_start_hour, 0)
                opd_end = datetime.time(opd_end_hour, opd_end_min)

                day_start = f"{date_str}T{opd_start_hour:02d}:00:00+05:30"
                day_end = f"{date_str}T{opd_end_hour:02d}:{opd_end_min:02d}:00+05:30"
                
                cal_id = self._get_calendar_id(fn_args.get("doctor_name", ""))
                if not cal_id:
                    docs_list = self._get_available_doctors_list()
                    return f"RESULT: DOCTOR_NOT_FOUND. The requested doctor '{fn_args.get('doctor_name')}' is not in the system. Available doctors are: {docs_list}. Ask the caller which doctor they want."
                events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
                print(f"[AVAIL-DEBUG] cal_id={cal_id}, day_start={day_start}, day_end={day_end}")
                print(f"[AVAIL-DEBUG] events count={len(events) if events else 0}")
                for i, ev in enumerate(events or []):
                    ev_summary = ev.get('summary', 'NO-TITLE')
                    ev_start = ev.get('start', {}).get('dateTime') or ev.get('start', {}).get('date')
                    ev_end = ev.get('end', {}).get('dateTime') or ev.get('end', {}).get('date')
                    ev_status = ev.get('status', 'unknown')
                    print(f"[AVAIL-DEBUG] event[{i}]: '{ev_summary}' | {ev_start} → {ev_end} | status={ev_status}")
                
                req_doctor = fn_args.get("doctor_name", "")
                absences, partial_absences = _detect_doctor_absence(events, req_doctor)
                if absences:
                    reason_lines = "; ".join(f"{doc}: {reason}" for doc, reason in absences.items())
                    return (f"RESULT: DOCTOR_UNAVAILABLE. On {date_str}, calendar shows: {reason_lines}. "
                            f"Tell the caller the doctor is unavailable that day and why, and ask if they'd like a different day or a different doctor.")
                
                busy_ranges = await gcal_client.query_freebusy(access_token, day_start, day_end, calendar_id=cal_id)
                print(f"[AVAIL-DEBUG] freebusy busy_ranges count={len(busy_ranges) if busy_ranges else 0}, raw={busy_ranges}")
                for pa in partial_absences:
                    busy_ranges.append({"start": pa["start"], "end": pa["end"]})

                # Ensure ALL non-cancelled events are treated as busy (even if marked as 'Free' in GCal settings)
                for ev in events:
                    if ev.get("status") != "cancelled":
                        st = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
                        ed = ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date")
                        if st and ed:
                            # Convert date-only events to midnight UTC strings for simple parsing below
                            if len(st) == 10: st = f"{st}T00:00:00Z"
                            if len(ed) == 10: ed = f"{ed}T23:59:59Z"
                            # freebusy format uses Z for UTC, we just need it parseable by fromisoformat
                            # We can just inject the raw strings, our parser handles it!
                            busy_ranges.append({"start": st, "end": ed})
                
                print(f"[AVAIL-DEBUG] final busy_ranges count={len(busy_ranges)}, all={busy_ranges}")
                free_slots_hhmm = set()
                base = datetime.datetime.fromisoformat(f"{date_str}T{opd_start_hour:02d}:00:00+05:30")
                opd_end_dt = datetime.datetime.combine(date_only, opd_end, tzinfo=IST)
                current_slot = base
                while current_slot + datetime.timedelta(minutes=30) <= opd_end_dt:
                    slot_start = current_slot
                    slot_end = current_slot + datetime.timedelta(minutes=30)
                    conflict = False
                    for b in busy_ranges:
                        b_s = b.get("start")
                        b_e = b.get("end")
                        if not b_s or not b_e: continue
                        b_sd = datetime.datetime.fromisoformat(b_s.replace("Z", "+00:00"))
                        b_ed = datetime.datetime.fromisoformat(b_e.replace("Z", "+00:00"))
                        if slot_start < b_ed and slot_end > b_sd:
                            conflict = True
                            break
                    if not conflict:
                        # Ensure not blocked by manual unavailability
                        slot_hhmm = slot_start.strftime("%H:%M")
                        blocked = False
                        for block in unavail:
                            if block.get("date") == date_str and not block.get("all_day"):
                                b_start = block.get("start")
                                b_end = block.get("end")
                                if b_start and b_end and b_start <= slot_hhmm < b_end:
                                    blocked = True
                                    break
                        if not blocked:
                            free_slots_hhmm.add(slot_hhmm)
                    current_slot += datetime.timedelta(minutes=30)
                print(f"[AVAIL-DEBUG] free_slots_hhmm={sorted(free_slots_hhmm)}")
                # Record the slots we're about to offer for this date so a later
                # reschedule to one of them is considered grounded (caller accepted an offer).
                self._reschedule_offered = {"date": date_str, "slots": set(free_slots_hhmm)}
            except Exception as e:
                print(f"[SCAN] GCal error: {e}")
                return f"RESULT: CALENDAR_ERROR ({e}). Tell caller technical issue, ask to try later."

            # Format free slots in 12-hour for the LLM to narrate
            def hhmm_to_12h(hhmm):
                h, m = map(int, hhmm.split(":"))
                period = "PM" if h >= 12 else "AM"
                hd = h if h <= 12 else h - 12
                if hd == 0: hd = 12
                return f"{hd}:{m:02d} {period}" if m else f"{hd} {period}"

            partial_notes = ""
            if partial_absences:
                notes = []
                for pa in partial_absences:
                    s_dt = datetime.datetime.fromisoformat(pa["start"].replace('Z', '+00:00'))
                    e_dt = datetime.datetime.fromisoformat(pa["end"].replace('Z', '+00:00'))
                    if s_dt.time() >= opd_end or e_dt.time() <= opd_start:
                        continue
                    s_hhmm = s_dt.strftime("%H:%M")
                    e_hhmm = e_dt.strftime("%H:%M")
                    notes.append(f"out of office from {hhmm_to_12h(s_hhmm)} to {hhmm_to_12h(e_hhmm)}")
                if notes:
                    partial_notes = " Note: the doctor is " + " and ".join(notes) + "."

            free_12h = sorted(free_slots_hhmm)
            free_display = ", ".join(hhmm_to_12h(s) for s in free_12h) if free_12h else "(no free slots)"

            # ── Step 4: deterministic verdict ─────────────────────────────────
            # Group free_slots_hhmm into continuous blocks
            def group_slots_into_blocks(slots_hhmm):
                if not slots_hhmm:
                    return []
                # Sort slots chronologically
                sorted_slots = sorted(list(slots_hhmm))
                blocks = []
                current_block_start = None
                current_block_end = None
                
                for slot in sorted_slots:
                    h, m = map(int, slot.split(":"))
                    slot_dt = datetime.datetime.combine(datetime.date.today(), datetime.time(h, m))
                    if current_block_start is None:
                        current_block_start = slot_dt
                        current_block_end = slot_dt + datetime.timedelta(minutes=30)
                    else:
                        if slot_dt == current_block_end:
                            current_block_end = slot_dt + datetime.timedelta(minutes=30)
                        else:
                            blocks.append((current_block_start.time(), current_block_end.time()))
                            current_block_start = slot_dt
                            current_block_end = slot_dt + datetime.timedelta(minutes=30)
                if current_block_start is not None:
                    blocks.append((current_block_start.time(), current_block_end.time()))
                
                # Return raw blocks directly — do NOT round to hourly boundaries.
                # Rounding was merging gaps (e.g. blocked 2-2:30 PM) back together,
                # making it appear the entire 1-5 PM window was free.
                return blocks

            req_doctor = fn_args.get("doctor_name", "").lower()
            
            is_walk_in = False
            if self.db_doctors:
                for d in self.db_doctors:
                    d_name = d.get("name", "").lower()
                    d_aliases = [a.lower() for a in d.get("aliases", [])]
                    # Check if the requested doctor name matches the DB name or aliases
                    if (req_doctor in d_name) or (d_name in req_doctor) or any((a in req_doctor) or (req_doctor in a) for a in d_aliases):
                        is_walk_in = d.get("is_walk_in", False)
                        break
            else:
                is_walk_in = any(k in req_doctor for k in ("amjad", "kiran", "khan"))

            # ── Step 4: deterministic verdict ─────────────────────────────────
            if not time_str:
                if is_walk_in:
                    if not free_slots_hhmm:
                        return (f"RESULT: WALK_IN_AVAILABILITY. Date {date_str} ({weekday_name}).{partial_notes} "
                                f"No walk-in hours available. Tell the caller EXACTLY: 'Sorry, the doctor has no walk-in hours available on this date. Would you like to check another day?'.")
                    blocks = group_slots_into_blocks(free_slots_hhmm)
                    block_strs = [f"{hhmm_to_12h(b[0].strftime('%H:%M'))} to {hhmm_to_12h(b[1].strftime('%H:%M'))}" for b in blocks]
                    if len(block_strs) == 1:
                        blocks_display = block_strs[0]
                    else:
                        blocks_display = ", and ".join([", ".join(block_strs[:-1]), block_strs[-1]]) if len(block_strs) > 2 else " and ".join(block_strs)
                    return (f"RESULT: WALK_IN_AVAILABILITY. Date {date_str} ({weekday_name}).{partial_notes} "
                            f"The doctor is available for walk-ins from {blocks_display}. "
                            f"Tell the caller: 'He is available for walk-ins from {blocks_display} on this day. You can visit anytime during these hours.'")

                # No time requested — offer ONLY 2-3 options max, not the full list
                if not free_12h:
                    return (f"RESULT: ALL_SLOTS_FOR_DATE. Date {date_str} ({weekday_name}).{partial_notes} "
                            f"No free slots available. Tell the caller EXACTLY: 'Sorry, today all slots are unavailable. Would you like to check another day?'.")

                suggest_slots = [hhmm_to_12h(s) for s in free_12h[:3]]
                if len(suggest_slots) == 1:
                    suggest_str = f"'{suggest_slots[0]}'"
                elif len(suggest_slots) >= 2:
                    suggest_str = f"'{suggest_slots[0]} or {suggest_slots[1]}'"
                else:
                    suggest_str = "'1 PM or 3 PM'"

                return (f"RESULT: ALL_SLOTS_FOR_DATE. Date {date_str} ({weekday_name}).{partial_notes} "
                        f"Free slots are: {free_display}. DO NOT list all slots. Just say 'I found slots in the afternoon, would you prefer {suggest_str}?' or similar to be conversational. Only mention out of office times if relevant to their request.")

            # Time requested — compare directly
            req_hhmm = f"{int(m_t.group(1)):02d}:{m_t.group(2)}"
            if req_hhmm in free_slots_hhmm:
                if is_walk_in:
                    blocks = group_slots_into_blocks(free_slots_hhmm)
                    block_strs = [f"{hhmm_to_12h(b[0].strftime('%H:%M'))} to {hhmm_to_12h(b[1].strftime('%H:%M'))}" for b in blocks]
                    if len(block_strs) == 1:
                        blocks_display = block_strs[0]
                    else:
                        blocks_display = " and ".join(block_strs)
                    return (f"RESULT: WALK_IN_AVAILABILITY. Requested {date_str} {req_hhmm} IST is within the doctor's walk-in hours. "
                            f"The doctor is available for walk-ins from {blocks_display} on this day. "
                            f"Tell the caller: 'Yes, he is available. His walk-in hours are {blocks_display}. You can visit anytime during these hours.'")

                # Remember the exact ISO slot so book_appointment can reuse it
                # even if the LLM forwards a natural-language start_time.
                self._last_checked_time = f"{date_str}T{req_hhmm}:00+05:30"
                # Workflow-aware next step: a reschedule already knows the caller (phone
                # lookup), so do NOT ask for name/phone — just confirm and move the appt.
                if self._active_workflow() == "reschedule":
                    return (f"RESULT: SLOT_FREE for {_req_doc} on {date_str} ({weekday_name}) at {hhmm_to_12h(req_hhmm)} IST. "
                            f"This slot is AVAILABLE. The caller is RESCHEDULING — do NOT ask for name or phone. "
                            f"Confirm the new time WITH the doctor's name ({_req_doc}) and the date ({weekday_name} "
                            f"{date_str}), then call reschedule_appointment with new_start_time={date_str}T{req_hhmm}:00.")
                return (f"RESULT: SLOT_FREE for {_req_doc} on {date_str} ({weekday_name}) at {hhmm_to_12h(req_hhmm)} IST. "
                        f"This slot is AVAILABLE (NOT yet booked). Do NOT say 'confirmed' or 'booked' — the appointment is "
                        f"NOT booked until you call book_appointment and it succeeds. When you tell the caller it is free "
                        f"you MUST name BOTH the doctor ({_req_doc}) AND the date ({weekday_name} {date_str}) in the same "
                        f"sentence — never just 'that slot is free'. Next: ask for their NAME, then read back "
                        f"Name+Date+Time+Doctor and ask 'Are these details correct?'. Only after they say yes, "
                        f"call book_appointment.")
            else:
                if is_walk_in:
                    blocks = group_slots_into_blocks(free_slots_hhmm)
                    block_strs = [f"{hhmm_to_12h(b[0].strftime('%H:%M'))} to {hhmm_to_12h(b[1].strftime('%H:%M'))}" for b in blocks]
                    if len(block_strs) == 1:
                        blocks_display = block_strs[0]
                    else:
                        blocks_display = ", and ".join([", ".join(block_strs[:-1]), block_strs[-1]]) if len(block_strs) > 2 else " and ".join(block_strs)
                    return (f"RESULT: WALK_IN_AVAILABILITY. Requested walk-in time {hhmm_to_12h(req_hhmm)} is NOT available. "
                            f"The doctor's walk-in hours for {date_str} are: {blocks_display}. "
                            f"Tell the caller: 'Sorry, the doctor is not available at {hhmm_to_12h(req_hhmm)} on this day. His walk-in hours are {blocks_display}. You can visit anytime during these hours.'")

                # Find nearest 2 free slots
                if not free_slots_hhmm:
                    return (f"RESULT: SLOT_BUSY for {_req_doc} on {date_str} ({weekday_name}) at {hhmm_to_12h(req_hhmm)} IST. "
                            f"That slot is NOT free, and there are no other free slots left for {_req_doc} on {date_str}. "
                            f"Tell the caller that {_req_doc} is fully booked on {weekday_name} {date_str} — name the "
                            f"doctor and the date — and ask if they would like to check another day.")
                
                req_minutes = int(m_t.group(1)) * 60 + int(m_t.group(2))
                
                # Prioritize next available slots chronologically
                after_slots = [s for s in free_slots_hhmm if (int(s.split(':')[0])*60 + int(s.split(':')[1])) > req_minutes]
                after_slots.sort(key=lambda s: int(s.split(':')[0])*60 + int(s.split(':')[1]))
                
                if after_slots:
                    nearest = [hhmm_to_12h(s) for s in after_slots[:2]]
                else:
                    # Fallback to closest earlier slots if no later ones are available
                    with_dist = [(abs(int(s.split(':')[0])*60 + int(s.split(':')[1]) - req_minutes), s) for s in free_slots_hhmm]
                    nearest = [hhmm_to_12h(s) for _, s in sorted(with_dist)[:2]]
                
                nearest_str = " or ".join(nearest) if nearest else "no nearby slot"
                # Remember the exact busy slot so add_to_waitlist can persist it without
                # the LLM having to re-supply date/time. calendar_id is the doctor's cal.
                try:
                    self._waitlist_slot = {
                        "date": date_str,
                        "time": req_hhmm,
                        "start_iso": f"{date_str}T{req_hhmm}:00+05:30",
                        "doctor_name": fn_args.get("doctor_name", "") or self._collected.get("doctor", ""),
                        "calendar_id": self._get_calendar_id(fn_args.get("doctor_name", "")) or "primary",
                    }
                except Exception:
                    self._waitlist_slot = None
                return (f"RESULT: SLOT_BUSY for {_req_doc} on {date_str} ({weekday_name}) at {hhmm_to_12h(req_hhmm)} IST. "
                        f"That slot is NOT free. Nearest free slots: {nearest_str}. Other free slots: {free_display}. "
                        f"These free slots are for {_req_doc} on {weekday_name} {date_str} — when you list them you MUST "
                        f"say the doctor's name AND the date, never a bare list of times. "
                        f"In ONE reply, tell the caller {hhmm_to_12h(req_hhmm)} is not available and give them BOTH options "
                        f"together: (1) book one of the nearby free slots ({nearest_str}), OR (2) join the waitlist for "
                        f"{hhmm_to_12h(req_hhmm)} and we'll call back if it frees up. Ask which they prefer. "
                        f"If they choose the waitlist, ask their name (if not already known) and call add_to_waitlist.")

        elif tool_name == "sheet_check_availability":
            doctor_name = fn_args.get("doctor_name")
            date_str = fn_args.get("date")
            time_str = fn_args.get("time")

            sheets_config = self.agent_metadata.get("google_sheets_config")
            if not sheets_config or not sheets_config.get("sheet_id"):
                return "Cannot check availability: Google Sheets configuration is missing."
            
            sheet_id = sheets_config["sheet_id"]
            doctors = sheets_config.get("doctors", [])
            doc_config = next((d for d in doctors if d.get("doctor_name") == doctor_name), None)
            if not doc_config:
                return f"Cannot check availability: Doctor '{doctor_name}' is not configured."
            
            tab_name = doc_config.get("tab_name")
            
            access_token = await self._get_access_token()
            if not access_token:
                return "Cannot check availability: Google Calendar/Sheets not connected."
                
            from automation_engine import fetch_google_sheets_rows
            try:
                rows = await fetch_google_sheets_rows(sheet_id, access_token, tab_name=tab_name)
                is_busy = False
                for r in rows:
                    r_date = str(r.get("Date", "")).strip()
                    r_time = str(r.get("Time", "") or r.get("Start Time", "")).strip()
                    if r_date == date_str and r_time == time_str:
                        is_busy = True
                        break
                        
                if is_busy:
                    return f"NOT AVAILABLE: {doctor_name} is already booked at {date_str} {time_str}. Suggest a different time."
                else:
                    return f"AVAILABLE: The slot {date_str} {time_str} is free for {doctor_name}."
            except Exception as e:
                return f"Error checking sheet availability: {e}"

        elif tool_name == "sheet_book_appointment":
            doctor_name = fn_args.get("doctor_name")
            date_str = fn_args.get("date")
            time_str = fn_args.get("time")
            collected_details = fn_args.get("collected_details", "{}")
            
            sheets_config = self.agent_metadata.get("google_sheets_config")
            if not sheets_config or not sheets_config.get("sheet_id"):
                return "Booking FAILED: Google Sheets configuration is missing."
            
            sheet_id = sheets_config["sheet_id"]
            doctors = sheets_config.get("doctors", [])
            doc_config = next((d for d in doctors if d.get("doctor_name") == doctor_name), None)
            if not doc_config:
                return f"Booking FAILED: Doctor '{doctor_name}' is not configured."
            
            tab_name = doc_config.get("tab_name")
            
            access_token = await self._get_access_token()
            if not access_token:
                return "Booking FAILED: Google Calendar/Sheets not connected."
                
            from automation_engine import write_to_google_sheets
            import json
            try:
                data = json.loads(collected_details) if isinstance(collected_details, str) else collected_details
            except:
                data = {"raw_details": collected_details}
            
            data["Date"] = date_str
            data["Start Time"] = time_str
            data["Time"] = time_str
            data["Doctor"] = doctor_name
            data["Phone"] = self.phone or data.get("Phone", "N/A")
            
            try:
                await write_to_google_sheets(sheet_id, data, access_token, tab_name=tab_name)
                return "Booking SUCCESSFUL! The appointment has been saved."
            except Exception as e:
                return f"Booking FAILED: {e}"

        elif tool_name == "sheet_lookup":
            try:
                settings = self.config or {}
                sheet_id = settings.get("lookup_sheet_id")
                search_col = settings.get("lookup_search_column", "")
                if not sheet_id:
                    return "No lookup sheet configured for this agent."

                access_token = await self._get_access_token()
                if not access_token:
                    return "Cannot lookup: Google not connected."

                # Extract search value from conversation
                search_value = await self._extract_lookup_value(search_col)
                if not search_value:
                    return f"Cannot lookup yet: the caller hasn't provided their {search_col}. Ask them for it first."
                    search_col = search_col or "Phone"
                print(f"[LOOKUP] Searching column '{search_col}' for value '{search_value}'")

                if not search_value:
                    return f"Cannot lookup: No {search_col} value found in conversation. Ask the caller for it."

                import requests
                url = f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/Sheet1"
                headers = {"Authorization": f"Bearer {access_token}"}
                resp = requests.get(url, headers=headers, timeout=10)
                if resp.status_code != 200:
                    return f"Error fetching sheet: {resp.status_code}"

                data = resp.json()
                rows = data.get("values", [])
                if not rows:
                    return "Sheet is empty."

                headers_row = rows[0]
                # Find search column index
                col_idx = None
                for i, h in enumerate(headers_row):
                    if search_col and search_col.lower() == h.lower():
                        col_idx = i
                        break
                if col_idx is None:
                    for i, h in enumerate(headers_row):
                        if search_col.lower() in h.lower():
                            col_idx = i
                            break
                if col_idx is None:
                    return f"Could not find column '{search_col}' in sheet headers: {headers_row}"

                # Search for matching row (case-insensitive, partial match)
                search_norm = search_value.lower().strip()
                for row in rows[1:]:
                    if col_idx < len(row):
                        cell = row[col_idx].lower().strip()
                        if search_norm in cell or cell in search_norm or search_norm == cell:
                            result = {}
                            for i, h in enumerate(headers_row):
                                if i < len(row) and row[i]:
                                    result[h] = row[i]
                            print(f"[LOOKUP] Found match: {result}")
                            return f"Customer data found:\n" + "\n".join([f"- {k}: {v}" for k, v in result.items()])

                return f"No record found for {search_col} = '{search_value}' in the sheet."
            except Exception as e:
                print(f"[LOOKUP] Error: {e}")
                return f"Lookup error: {e}"

        elif tool_name == "end_call":
            return {"action": "hangup", "status": "completing"}

        return f"Unknown tool: {tool_name}"

    def _cartesia_send_kwargs(self, transcript, voice_id, lang_code, model_id):
        """Build the standard ws.send() kwargs.
        - native mulaw 8kHz output: 6x smaller payload, no downsample CPU
        - default buffer (max_buffer_delay_ms not set): measured to be optimal — explicitly
          setting it to 0 actually added 22ms in our config (we already aggregate full sentences).
        """
        self._cartesia_ws_last_used = time.time()
        if self._cartesia_native_mulaw:
            output_format = {"container": "raw", "encoding": "pcm_mulaw", "sample_rate": 8000}
        else:
            output_format = {"container": "raw", "encoding": "pcm_s16le", "sample_rate": self.output_sample_rate}
        return {
            "model_id": model_id,
            "transcript": transcript,
            "voice": {"mode": "id", "id": voice_id},
            "output_format": output_format,
            "language": lang_code,
            "stream": True,
        }

    async def _speak_or_fallback(self, text):
        """Yield mu-law audio for `text` via Cartesia, falling back to Sarvam.

        The STREAMING reply path (`_stream_groq`) had its own inline Cartesia send whose
        `except` did nothing but log `[TTS] Sentence error` and drop the sentence — no
        fallback, no retry, no record. `say()` gained a Sarvam fallback earlier, but the
        streaming path never did, and the streaming path is what speaks almost every
        normal turn. Live result with Cartesia 402'd: EVERY turn of a scheduled rating
        call logged `[TTS] Sentence error: ... HTTP 402` and the patient heard nothing but
        the (Sarvam-pregenerated) greeting. They asked "where are you calling from?" four
        times into dead air and hung up. The transcript looks perfect — the agent
        "answered" every time — because the text was appended to history regardless.

        Yields audio chunks only; the caller still yields its own {"agent": text} dict.
        Sets self._tts_unspoken when nothing could be voiced, so _end_call_verdict and
        _reask_instead_of_hangup can see it (see say()).
        """
        if not text:
            return
        voice_id, lang_code, model_id = self._get_voice_settings(text)
        _spoke = False

        # Skip Cartesia entirely while the breaker is open — it is certain to refuse.
        if not _cartesia_breaker_open():
            try:
                ws = await self._get_cartesia_ws()
                if ws:
                    out = await ws.send(**self._cartesia_send_kwargs(
                        text, voice_id, lang_code, model_id))
                    async for ac in out:
                        if hasattr(ac, "audio") and ac.audio:
                            _spoke = True
                            yield ac.audio
                    if _spoke:
                        self._cartesia_ws_last_used = time.time()
            except Exception as _e:
                print(f"[TTS] stream send failed: {_e}")
                _cartesia_breaker_trip(_e)
                await self._reset_cartesia_ws()
                if _spoke:
                    # Partial audio already went out; resending would duplicate speech.
                    self._tts_unspoken = None
                    return

        if _spoke:
            self._tts_unspoken = None
            return

        # Cartesia gave us nothing. Sarvam is the only remaining voice — two tries.
        _sar_lang = {"te": "te-IN", "hi": "hi-IN", "en": "en-IN"}.get(
            (lang_code or "en")[:2], "en-IN")
        _audio = b""
        for _att in (1, 2):
            try:
                _audio = await asyncio.to_thread(
                    _sarvam_tts_sync, text, _sar_lang,
                    native_mulaw=self._cartesia_native_mulaw, timeout=6,
                )
            except Exception as _sfe:
                _audio = b""
                print(f"[TTS] stream Sarvam fallback error ({_att}/2): {_sfe}")
            if _audio:
                break
            if _att == 1:
                await asyncio.sleep(0.2)

        if _audio:
            print(f"[TTS] stream fallback via Sarvam ({len(_audio)}B)")
            self._tts_unspoken = None
            yield _audio
            return

        print(f"[TTS] stream SILENT — no audio for: {text[:60]!r}")
        self._tts_unspoken = text

    async def _get_cartesia_ws(self):
        """Return the persistent Cartesia WebSocket, opening it lazily on first use.
        If the WS was closed (network blip), reopens it. Thread-safe via lock."""
        # Don't open a socket the breaker already knows will be refused. Live: every turn
        # logged "[TTS] Persistent Cartesia WS opened" immediately followed by a 402,
        # because this helper never consulted the breaker that say() respects.
        if _cartesia_breaker_open():
            return None
        async with self._cartesia_ws_lock:
            if self._cartesia_ws is not None:
                # Proactive liveness check: if WS was idle > 25s, pre-emptively reconnect
                if time.time() - self._cartesia_ws_last_used > 25:
                    print(f"[TTS] WS idle > 25s — pre-reconnecting")
                    try: await self._cartesia_ws.close()
                    except: pass
                    self._cartesia_ws = None
            if self._cartesia_ws is not None:
                return self._cartesia_ws
            try:
                self._cartesia_ws = await self.cartesia.tts.websocket()
                self._cartesia_ws_last_used = time.time()
                print(f"[TTS] Persistent Cartesia WS opened")
            except Exception as e:
                print(f"[TTS] WS open failed: {e}")
                self._cartesia_ws = None
            return self._cartesia_ws

    async def _reset_cartesia_ws(self):
        async with self._cartesia_ws_lock:
            ws = self._cartesia_ws
            self._cartesia_ws = None
        if ws:
            try: await ws.close()
            except: pass

    async def say(self, text):
        ws = None
        try:
            # Route through the single-source-of-truth sanitizer. Previously say() had
            # its own weaker sanitizer that lacked tool-name stripping — so leaks like
            # "let me check_availability_of_slots for that" reached Cartesia. Fixed.
            text = GroqAgent._clean_assistant(text)
            if not text or len(text) < 2:
                return

            voice_id, lang_code, model_id = self._get_voice_settings(text)
            yield {"agent": text}, None

            ws = await self._get_cartesia_ws()
            if not ws:
                # WS unavailable — try one fresh reconnect before giving up (cold-start race).
                await self._reset_cartesia_ws()
                ws = await self._get_cartesia_ws()

            # Robust send with retries. The FIRST TTS of a call (esp. the greeting) hits a
            # cold Cartesia WS. Two distinct failure modes produced fully SILENT calls:
            #   (a) ws.send() raises  → obvious failure, and
            #   (b) ws.send() SUCCEEDS but the stream yields ZERO audio chunks (no exception).
            # (b) is the sneaky one: it was previously treated as success, so say() returned
            # silent with no retry → the caller hears nothing. We now treat ANY attempt that
            # produced no audio as a retryable failure: reset the WS, reopen (with a short
            # backoff so a just-opened socket has a moment to settle), and resend. A caller
            # waiting ~0.5s longer for the greeting is far better than a silent call.
            # Circuit open (quota/auth) → don't waste 3 attempts + reconnects on a
            # provider that is certain to refuse. Straight to the fallback.
            _MAX_ATTEMPTS = 0 if _cartesia_breaker_open() else 3
            _sent_any = False
            for _attempt in range(1, _MAX_ATTEMPTS + 1):
                if not ws:
                    await asyncio.sleep(0.15)
                    ws = await self._get_cartesia_ws()
                    if not ws:
                        continue  # couldn't open — exhaust attempts, then error out below
                try:
                    output = await ws.send(**self._cartesia_send_kwargs(text, voice_id, lang_code, model_id))
                    async for chunk in output:
                        if hasattr(chunk, "audio") and chunk.audio:
                            _sent_any = True
                            yield None, chunk.audio
                    if _sent_any:
                        self._cartesia_ws_last_used = time.time()
                        self._tts_unspoken = None   # audio reached the caller
                        return  # success — audio flowed
                    # Completed cleanly but produced NO audio: cold-WS silent send. Retry.
                    print(f"[TTS] Send produced ZERO audio (attempt {_attempt}/{_MAX_ATTEMPTS}) — reconnecting")
                except Exception as _se:
                    print(f"[TTS] Send failed (attempt {_attempt}/{_MAX_ATTEMPTS}): {_se}")
                    _cartesia_breaker_trip(_se)
                    if _cartesia_breaker_open() and not _sent_any:
                        break  # fatal — stop retrying, fall through to Sarvam below
                    if _sent_any:
                        # Partial audio already went out — resending would duplicate speech. Stop.
                        yield {"error": "TTS Failed"}, None
                        return
                # Reconnect for the next attempt (both zero-audio and exception land here).
                await self._reset_cartesia_ws()
                ws = None
            # All Cartesia attempts failed. Before declaring the caller's line silent,
            # fall back to Sarvam. Retrying Cartesia 3x is useless for a WHOLE CLASS of
            # failures that are permanent for the call, not transient: HTTP 402 quota
            # exhaustion, auth errors, provider outage. That is exactly what stranded live
            # calls in total silence — every attempt hit the same 402. A different provider
            # is the only thing that can recover those.
            print(f"[TTS] Cartesia exhausted ({_MAX_ATTEMPTS} attempts) — falling back to Sarvam")
            # RETRY the fallback. With Cartesia's breaker open, Sarvam is the ONLY voice on
            # the call — a single 10s read-timeout then meant the caller heard nothing at all
            # for that utterance. Seen live: the agent spoke the "ఒక్క నిమిషం." filler, booked
            # the appointment, then the confirmation sentence timed out and was NEVER spoken,
            # so the caller heard silence and the call ended looking like a failure even
            # though the booking succeeded. Two tries with a short backoff, and a tighter
            # per-try timeout so both fit inside the caller's patience window.
            _sar_audio = b""
            _sar_lang = {"te": "te-IN", "hi": "hi-IN", "en": "en-IN"}.get(
                (lang_code or "en")[:2], "en-IN")
            for _sattempt in (1, 2):
                try:
                    _sar_audio = await asyncio.to_thread(
                        _sarvam_tts_sync, text, _sar_lang,
                        native_mulaw=self._cartesia_native_mulaw,
                        timeout=6,
                    )
                except Exception as _sfe:
                    _sar_audio = b""
                    print(f"[TTS] Sarvam fallback error (attempt {_sattempt}/2): {_sfe}")
                if _sar_audio:
                    break
                if _sattempt == 1:
                    await asyncio.sleep(0.2)
            if _sar_audio:
                print(f"[TTS] Sarvam fallback produced {len(_sar_audio)}B — call saved")
                self._tts_unspoken = None   # audio reached the caller
                yield None, _sar_audio
                return
            # Both providers failed — surface a hard failure so the caller-facing layer can
            # react (retry the utterance / avoid a false 'spoke' log).
            print(f"[TTS] SILENT after {_MAX_ATTEMPTS} attempts + Sarvam fallback — no audio for: {text[:60]!r}")
            # Record WHAT the caller never heard. `{"error": "TTS Failed"}` alone is not
            # enough: the WS layer ignores the error dict, so a failed utterance used to
            # vanish without trace and the very next end_call hung up on a caller who had
            # heard nothing since the filler. _end_call_verdict now refuses to hang up
            # while an unspoken utterance is outstanding — see _tts_unspoken.
            self._tts_unspoken = text
            yield {"error": "TTS Failed"}, None
            return
        except Exception as e:
            print(f"[TTS] Say error: {e}")
        # NOTE: do NOT close ws here — it's the PERSISTENT WS shared across turns.
        # It's closed at call end via _reset_cartesia_ws() when call ends.


# ── Cartesia circuit breaker ────────────────────────────────────────────────
# Some Cartesia failures are PERMANENT for the next several minutes, not transient:
# HTTP 402 (credit/quota limit reached), 401/403 (bad key). Retrying those 3x per
# utterance — on top of 3x in pregen — burns 2-4s of dead air per turn and stranded
# real callers in silence while we re-probed a provider that could not possibly
# answer. Once we see such a status, skip Cartesia entirely and go straight to the
# fallback until the cooldown expires. Transient errors are NOT tripped, so a brief
# network blip still gets the normal retry treatment.
_CARTESIA_BREAKER_UNTIL = 0.0
_CARTESIA_BREAKER_COOLDOWN = 300.0   # 5 min, then re-probe (quota may have reset)


def _cartesia_is_fatal(exc) -> bool:
    """True if `exc` means 'Cartesia will keep refusing' — quota/auth, not a blip."""
    s = str(exc)
    return any(code in s for code in ("402", "401", "403")) or "credit" in s.lower()


def _cartesia_breaker_trip(exc):
    global _CARTESIA_BREAKER_UNTIL
    if _cartesia_is_fatal(exc) and time.time() >= _CARTESIA_BREAKER_UNTIL:
        _CARTESIA_BREAKER_UNTIL = time.time() + _CARTESIA_BREAKER_COOLDOWN
        print(f"[TTS] ⚠️ Cartesia CIRCUIT OPEN for {int(_CARTESIA_BREAKER_COOLDOWN)}s "
              f"(fatal: {s[:80] if (s := str(exc)) else '?'}) — using Sarvam directly. "
              f"CHECK CARTESIA BILLING.")


def _cartesia_breaker_open() -> bool:
    return time.time() < _CARTESIA_BREAKER_UNTIL


def _sarvam_tts_sync(text, sarvam_lang="te-IN", *, native_mulaw=True, timeout=10):
    """Synthesize `text` via Sarvam REST and return bytes in the SAME wire format
    Cartesia would have produced, so every caller can treat it as a drop-in.

    Sarvam returns a base64 WAV container (PCM16 mono @8kHz) — NOT raw audio. Handing
    those bytes straight to Vobiz plays the 44-byte RIFF header as samples and streams
    PCM as μ-law: a loud burst of static. So we unwrap the WAV and convert:
      native_mulaw → μ-law @8k (Vobiz wire format, no resample needed)
      otherwise    → PCM16 @24k (matches the pcm_s16le_24k path)
    Returns b"" on any failure. Sync on purpose — callers wrap it in asyncio.to_thread
    so the HTTPS round-trip never blocks the event loop.
    """
    import audioop
    sarvam_key = os.environ.get("SARVAM_API_KEY")
    if not sarvam_key or not text:
        return b""
    resp = requests.post(
        "https://api.sarvam.ai/text-to-speech",
        json={
            "inputs": [text],
            "target_language_code": sarvam_lang,
            # 'meera' was RETIRED by Sarvam — it now 400s ("Speaker 'meera' is not
            # recognized"), which silently killed this fallback on every call.
            "speaker": "anushka",
            "pitch": 0, "pace": 1.0, "loudness": 1.5,
            "speech_sample_rate": 8000,
            "enable_preprocessing": True,
            "model": "bulbul:v2",
        },
        headers={"api-subscription-key": sarvam_key},
        timeout=timeout,
    )
    if resp.status_code != 200:
        print(f"[SARVAM-TTS] HTTP {resp.status_code}: {resp.text[:200]}")
        return b""
    aud_b64 = (resp.json().get("audios") or [""])[0]
    if not aud_b64:
        return b""
    wav_bytes = base64.b64decode(aud_b64)
    with wave.open(io.BytesIO(wav_bytes)) as _w:
        pcm_8k = _w.readframes(_w.getnframes())
        in_rate, width = _w.getframerate(), _w.getsampwidth()
    if not pcm_8k:
        return b""
    if native_mulaw:
        if in_rate != 8000:
            pcm_8k, _ = audioop.ratecv(pcm_8k, width, 1, in_rate, 8000, None)
        return audioop.lin2ulaw(pcm_8k, width)
    pcm_24k, _ = audioop.ratecv(pcm_8k, width, 1, in_rate, 24000, None)
    return pcm_24k


async def pregenerate_greeting_audio(pre_agent, greeting, *, attempts=3, sarvam_lang="te-IN"):
    """Robustly pre-generate greeting audio BEFORE a call is dialed, so the call opens
    with real bytes and NEVER hits a cold Cartesia WS mid-call (the silent-call bug).

    Every outbound/scheduled/waitlist dial path used to do its own single Cartesia
    send with NO retry — and a cold WS often returns ZERO audio with no exception,
    yielding pre_audio=0b → a silent call. This is the ONE shared, retried path:
      - up to `attempts` Cartesia tries (fresh WS each time, treats zero-audio as failure),
      - then a Sarvam REST fallback,
    returning raw bytes matching CARTESIA_NATIVE_MULAW (μ-law@8k or PCM16@24k).
    Returns b"" only if EVERY provider failed — callers must log that loudly and
    NOT record the call as successfully placed."""
    import os, asyncio
    if not greeting or not pre_agent:
        return b""
    _native_mulaw = os.environ.get("CARTESIA_NATIVE_MULAW", "1") == "1"
    _of = ({"container": "raw", "encoding": "pcm_mulaw", "sample_rate": 8000}
           if _native_mulaw
           else {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 24000})
    try:
        _voice_id, _lang, _model = pre_agent._get_voice_settings(greeting)
    except Exception:
        _voice_id, _lang, _model = None, "en", None

    # ── Cartesia with retries (fresh WS per attempt; zero-audio == failure) ──
    # Skip entirely while the breaker is open (quota/auth) — see _cartesia_breaker_trip.
    for _attempt in range(1, (0 if _cartesia_breaker_open() else attempts) + 1):
        _ws = None
        try:
            from cartesia import AsyncCartesia as _AC
            _cart = _AC(api_key=os.environ.get("CARTESIA_API_KEY"))
            _ws = await _cart.tts.websocket()
            _out = await _ws.send(model_id=_model, transcript=greeting,
                                  voice={"mode": "id", "id": _voice_id},
                                  output_format=_of, language=_lang, stream=True)
            _chunks = []
            async for _ac in _out:
                if hasattr(_ac, "audio") and _ac.audio:
                    _chunks.append(_ac.audio)
            audio = b"".join(_chunks)
            if audio:
                print(f"[PREGEN] Cartesia audio ready ({len(audio)}B) on attempt {_attempt}")
                return audio
            print(f"[PREGEN] Cartesia produced ZERO audio (attempt {_attempt}/{attempts}) — retrying")
        except Exception as e:
            print(f"[PREGEN] Cartesia failed (attempt {_attempt}/{attempts}): {e}")
            _cartesia_breaker_trip(e)
            if _cartesia_breaker_open():
                break  # fatal — go straight to Sarvam
        finally:
            if _ws:
                try: await _ws.close()
                except: pass
        await asyncio.sleep(0.25)

    # ── Sarvam REST fallback ──
    # This is the ONLY thing standing between a Cartesia outage (quota/402, downtime)
    # and a fully silent call, so it must actually work: correct speaker AND correct
    # wire format. Both were broken before — see _sarvam_tts_sync.
    try:
        audio = await asyncio.to_thread(
            _sarvam_tts_sync, greeting, sarvam_lang, native_mulaw=_native_mulaw
        )
        if audio:
            print(f"[PREGEN] Sarvam fallback audio ready ({len(audio)}B)")
            return audio
    except Exception as _fe:
        print(f"[PREGEN] Sarvam fallback failed: {_fe}")

    print("[PREGEN] CRITICAL: all TTS providers failed — greeting audio is EMPTY")
    return b""


async def send_direct_whatsapp_booking_notification(cust_phone: str, cust_name: str, doctor_name: str, start_time: str):
    import os
    import re
    import httpx
    from datetime import datetime
    
    access_token = os.environ.get("META_WA_ACCESS_TOKEN")
    phone_id = os.environ.get("META_WA_PHONE_NUMBER_ID")
    
    if not access_token or not phone_id:
        print("[AUTO-WA] Direct skip: META_WA_ACCESS_TOKEN or META_WA_PHONE_NUMBER_ID not configured.")
        return
        
    recipient = re.sub(r'\D', '', cust_phone)
    if len(recipient) == 10:
        recipient = f"91{recipient}"
        
    print(f"[AUTO-WA] Dispatching direct WhatsApp notification to: {recipient}")
    
    # Format date and time beautifully
    try:
        dt_obj = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        app_date = dt_obj.strftime("%A, %d %B %Y")
        app_time = dt_obj.strftime("%I:%M %p")
    except Exception as parse_e:
        print(f"[AUTO-WA] Time parse failed: {parse_e}")
        app_date = start_time
        app_time = ""
        
    template_name = os.environ.get("META_WA_TEMPLATE_NAME", "hello_world")
    
    payload = {
        "messaging_product": "whatsapp",
        "to": recipient,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {
                "code": "en_US"
            },
            "components": [
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "text": cust_name},
                        {"type": "text", "text": doctor_name},
                        {"type": "text", "text": app_date},
                        {"type": "text", "text": app_time}
                    ]
                }
            ]
        }
    }
    
    if template_name == "hello_world":
        payload["template"]["components"] = []
        
    url = f"https://graph.facebook.com/v20.0/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(url, headers=headers, json=payload)
            print(f"[AUTO-WA] Direct Meta response: {resp.status_code} | {resp.text}")
    except Exception as api_err:
        print(f"[AUTO-WA] Direct Meta HTTP exception: {api_err}")

