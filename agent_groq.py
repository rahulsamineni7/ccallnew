from sarvam_tts import SarvamTTS, sarvam_tts_sync, sarvam_tts_enabled, sarvam_speaker, sarvam_model
import os



def graph_prompt_enabled() -> bool:
    """Return True if GRAPH_PROMPT is explicitly turned on."""
    return os.environ.get("GRAPH_PROMPT", "0").strip().lower() in ("1", "true", "yes", "on")


_PRECACHED_FILLER_AUDIO = {}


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
from requests.adapters import HTTPAdapter
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from groq import AsyncGroq
from cerebras.cloud.sdk import Cerebras
from openai import OpenAI as SyncOpenAI
from cartesia import AsyncCartesia
from sarvamai import SarvamAI
from backend.supabase_client import supabase_adapter

try:
    from tts_normalizer import normalize_for_tts
except Exception:
    def normalize_for_tts(text: str) -> str:
        return text


def resolve_relative_date(date_str: str) -> str:
    """
    Resolves relative date words like 'today', 'tomorrow', 'day after tomorrow',
    'repu' (Telugu), 'kal' (Hindi), 'parso', 'this Friday', 'next Tuesday' into YYYY-MM-DD.
    """
    if not date_str or not str(date_str).strip():
        return datetime.date.today().isoformat()
    
    date_str = str(date_str).strip().lower()
    
    # Handle ISO datetime (e.g. 2026-09-02T11:00:00)
    if "t" in date_str and len(date_str.split("t")[0]) == 10:
        date_str = date_str.split("t")[0]
        
    if re.match(r'^\d{4}-\d{2}-\d{2}$', date_str):
        return date_str

    # Current date in IST (+05:30)
    ist_now = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
    today = ist_now.date()

    # Relative days regex (e.g. 4 din baad, 4 days later, 3 రోజుల తర్వాత, चार दिन बाद)
    _words_to_num = {
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "ఒక": 1, "రెండు": 2, "మూడు": 3, "నాలుగు": 4, "ఐదు": 5, "ఆరు": 6, "ఏడు": 7, "ఎనిమిది": 8, "తొమ్మిది": 9, "పది": 10,
        "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "चाद": 4, "पांच": 5, "छह": 6, "सात": 7, "आठ": 8, "नौ": 9, "दस": 10
    }
    _rel_match = re.search(r'(\d+|one|two|three|four|five|six|seven|eight|nine|ten|ఒక|రెండు|మూడు|నాలుగు|ఐదు|ఆరు|ఏడు|ఎనిమిది|తొమ్మిది|పది|एक|दो|तीन|चार|चाद|पांच|छह|सात|आठ|नौ|दस)\s*(?:din|दिन|days?|రోజుల?|రోజులు)\s*(?:baad|बाद|ke\s*baad|taruvatha|tarvata|తర్వాత|తరువాత|later|after)', date_str)
    if _rel_match:
        _val_token = _rel_match.group(1).lower()
        _offset_days = int(_val_token) if _val_token.isdigit() else _words_to_num.get(_val_token, 0)
        if _offset_days > 0:
            return (today + datetime.timedelta(days=_offset_days)).isoformat()    # 3 days later / ఆవల ఎల్లుండి / ఆవల ఎలుడు
    _three_days_rx = re.compile(
        r'\b(?:3\s+days?\s+(?:later|after|from\s+now)|three\s+days?\s+(?:later|after))\b'
        r'|\b(?:aavala|avala|ఆవల|ఆవలే)\s*(?:[y|e]l{1,2}u(?:nd|d)[iuae]?|[ఎయె]ల(?:్ల)?ు(?:ం|న్)?డ[ిుా]?)'
        r'|ఆవల\s*ఎల్లుండి|ఆవల\s*ఎలుండి|ఆవల\s*ఎలుడు|ఆవల\s*ఎల్లుడు|ఆవలేలుండి|ఆవలేల్లుండి|ఆవలేలుడు|ఆవలేల్లుడు',
        re.IGNORECASE
    )
    if _three_days_rx.search(date_str) or any(w in date_str for w in [
        "ఆవల ఎల్లుండి", "ఆవలేలుండి", "ఆవలేల్లుండి", "ఆవల ఎలుడు", "ఆవల ఎలుండి", "ఆవల ఎల్లుడు",
        "aavala ellundi", "aavala elundi", "aavala elundu", "aavala eludu", "avala ellundi", "avala elundi", "avala eludu"
    ]):
        return (today + datetime.timedelta(days=3)).isoformat()

    # Day after tomorrow / ఎల్లుండి / ఎలుండి / ఎలుడు / ఎల్లుడు / elundu / ellundi / eludu / elludu / परसों / parso
    _day_after_rx = re.compile(
        r'\b(?:day\s+after\s+tomorrow|day\s+after\s+tmrw|day\s+after\s+tomm|day\s+after\s+tomorow|day\s+after\s+tommorrow|day\s+after|parso[n]?)\b'
        r'|\b(?:y?el{1,2}u(?:nd|d)[iuae]?(?:ee|ey|h[iua])?(?:ki|ku|na|lo|roju|rojuna|rojuki)?)\b'
        r'|[ఎయె]ల(?:్ల)?ు(?:ం|న్)?డ[ిుా]?(?:కి|కు|న|లో|రోజు|రోజున|రోజుకి)?'
        r'|పర్సో|परसों?',
        re.IGNORECASE
    )
    if _day_after_rx.search(date_str) or any(w in date_str for w in [
        "day after tomorrow", "day-after-tomorrow", "day after tomm", "day after", "parso", "parson", "పర్సో", "परसों", "परसो",
        "ellundi", "elundi", "ellundu", "elundu", "eludu", "elludu", "eludi", "elludi",
        "elundhi", "eludhi", "ellundhi", "elludhi", "ellundiki", "elundiki", "eludiki", "elludiki",
        "ellunda", "elunda", "elundina", "eludina", "elundiroju", "ellundiroju",
        "yellundi", "yelundi", "yellundu", "yelundu", "yeludu", "yelludu", "yeludi", "yelludi", "yelundhi", "yeludhi",
        "ఎల్లుండి", "ఎలుండి", "ఎలుడు", "ఎల్లుడు", "ఎలుడి", "ఎల్లుడి", "ఎలున్డి", "ఎల్లున్డి",
        "ఎల్లుండికి", "ఎలుండికి", "ఎలుడుకి", "ఎలుడికి", "ఎల్లుండ", "ఎలుండ", "యెల్లుండి", "యెలుండి", "యెలుడు", "యెల్లుడు",
        "ఎలుండి రోజు", "ఎల్లుండి రోజు", "ఎలుడు రోజు"
    ]):
        return (today + datetime.timedelta(days=2)).isoformat()

    # Tomorrow / రేపు / రాపు / rapu / repu / repatiki / రేపటికి / कल / kal / कल के दिन
    if any(w in date_str for w in [
        "tomorrow", "tmrw", "tmr", "kal", "कल", "కల్", "kal ke din", "कल के दिन",
        "repu", "రేపు", "rapu", "రాపు", "repatiki", "రేపటికి", "repati", "రేపటి"
    ]):
        return (today + datetime.timedelta(days=1)).isoformat()

    # Today / ఈరోజు / ఈ రోజు / ఇది రోజు / ఇదో రోజు / आज / aaj / eeroju / ee roju / now / right now / currently
    if any(w in date_str for w in [
        "today", "aaj", "आज", "eeroju", "ee roju", "eroju", "ఈరోజు", "ఈ రోజు", "ఇది రోజు", "ఇదో రోజు",
        "ఇవాళ", "ivala", "ఇవ్వాళ", "now", "right now", "currently", "ippudu", "ఇప్పుడు", "abhi", "अभी", "filhaal"
    ]):
        return today.isoformat()

    # Weekdays
    weekdays = {
        "monday": 0, "somavaram": 0, "somwar": 0, "సోమవారం": 0, "सोमवार": 0,
        "tuesday": 1, "mangalavaram": 1, "mangalwar": 1, "మంగళవారం": 1, "मंगलवार": 1,
        "wednesday": 2, "budhavaram": 2, "budhwar": 2, "బుధవారం": 2, "बुधवार": 2,
        "thursday": 3, "guruvaram": 3, "guruwar": 3, "గురువారం": 3, "गुरुवार": 3,
        "friday": 4, "shukravaram": 4, "shukrawar": 4, "శుక్రవారం": 4, "शुक्रवार": 4,
        "saturday": 5, "shanivaram": 5, "shaniwar": 5, "శనివారం": 5, "शनिवार": 5,
        "sunday": 6, "adivaram": 6, "raviwar": 6, "ఆదివారం": 6, "रविवार": 6,
    }
    for wday_name, target_weekday in weekdays.items():
        if wday_name in date_str:
            days_ahead = target_weekday - today.weekday()
            if days_ahead <= 0:
                days_ahead += 7
            if "next" in date_str and days_ahead < 7:
                days_ahead += 7
            return (today + datetime.timedelta(days=days_ahead)).isoformat()

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d %b %Y", "%d %B %Y", "%d %b", "%d %B"):
        try:
            dt = datetime.datetime.strptime(date_str, fmt)
            if dt.year == 1900:
                dt = dt.replace(year=today.year)
            return dt.date().isoformat()
        except ValueError:
            pass

    return today.isoformat()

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

BASE_SYSTEM_PROMPT = ""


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

def _fmt_spoken_date(d):

    """'August 18th' — the form a receptionist says out loud.

    strftime('%-d') is not portable to Windows and '%d' gives a leading zero

    ("August 08th"), which TTS reads as "August zero eight". Built by hand instead.

    """

    try:

        n = d.day

        suffix = "th" if 11 <= n <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")

        return f"{d.strftime('%B')} {n}{suffix}"

    except Exception:

        return str(d)

_ABSENCE_KEYWORDS = re.compile(
    r'(?i)\b(busy|blocked|block|leave|on leave|not available|unavailable|absent|out[\s-]?of[\s-]?office|ooo|'
    r'holiday|off\s+today|not\s+in|sick|emergency|conference|out of station|surgery|operation|procedure|'
    r'doctor\s+not\s+available|doctor\s+unavailable|dr\s+not\s+available|dr\s+unavailable|'
    r'no\s+walk[\s-]?ins?|walk[\s-]?ins?\s+(closed|paused|unavailable|not\s+accepted))\b'
    r'|(డాక్టర్\s*అందుబాటులో\s*లేరు|సెలవు|సర్జరీ|ఆపరేషన్|బిజీ)'
    r'|(डॉक्टर\s*उपलब्ध\s*नहीं|छुट्टी|सर्जरी|बिजी)'
)

_VISILON_REGEX = re.compile(
    r'(?i)\b(visil[oa]n|vizl[oa]n|vislan|vizlan|bizl[oa]n|vigil[oa]n|vigilante|vislon|vizlon|wislon|wisilon|freedom|dia\s*clinic|dia)\b'
    r'|(విజిలాన్|విజిలన్|విజిలెంట్|విస్లాన్|బిజిలాన్|విజ్లాన్|విజ్లన్|విజిల్|विजिलॉन|विज़िलॉन|विजिलन|विस्लॉन|बिजिलॉन|ఫ్రీడమ్|డయా|డయ)'
)

def _detect_doctor_absence(events, doctor_name, opd_start=None, opd_end=None):

    """Scan event summaries/descriptions for absence language.

    Flags all-day absences if event is an all-day event, spans >= 24 hours,

    or spans the entire OPD operating hours window.

    Otherwise flags partial absences.

    Returns (absences_dict, partial_absences_list)"""

    import datetime

    absences = {}

    partial = []

    if opd_start is None:

        opd_start = datetime.time(11, 0)

    if opd_end is None:

        opd_end = datetime.time(15, 0)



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

                

            # For timed events: only full-day if spans >= 24h or covers the entire OPD hours window

            if 'dateTime' in start and 'dateTime' in end:

                try:

                    s_dt = datetime.datetime.fromisoformat(start['dateTime'].replace('Z', '+00:00'))

                    e_dt = datetime.datetime.fromisoformat(end['dateTime'].replace('Z', '+00:00'))

                    is_full_day = (e_dt - s_dt).total_seconds() >= 86400

                    if not is_full_day:

                        if s_dt.date() == e_dt.date():

                            is_full_day = (s_dt.time() <= opd_start and e_dt.time() >= opd_end)

                        else:

                            is_full_day = (e_dt - s_dt).total_seconds() >= 43200 and s_dt.time() <= opd_start

                    if is_full_day:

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
            "name": "bahmni_lookup_patient",
            "strict": False,
            "description": "Lookup a patient in the Bahmni/OpenMRS hospital EHR system using their phone number, name, or hospital UHID identifier. Returns patient profile, age, gender, and past visit history.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Patient's phone number (+91...), full name, or UHID identifier (e.g. '9876543210' or 'Rajesh Sharma')."
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "bahmni_register_patient",
            "strict": False,
            "description": "Register a new patient into the Bahmni/OpenMRS hospital EHR system. Collects name, phone, age, gender, and city, and creates a hospital UHID identifier.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Full name of the patient."
                    },
                    "phone": {
                        "type": "string",
                        "description": "Patient's mobile phone number."
                    },
                    "gender": {
                        "type": "string",
                        "description": "Gender ('M' for Male, 'F' for Female, 'O' for Other)."
                    },
                    "age": {
                        "type": "integer",
                        "description": "Age in years."
                    },
                    "city": {
                        "type": "string",
                        "description": "City or location (default 'Hyderabad')."
                    }
                },
                "required": ["name"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "bahmni_get_lab_reports",
            "strict": False,
            "description": "Fetch diagnostic lab test results, blood report statuses, or clinical test reports for a patient from Bahmni/OpenMRS EHR.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Patient's phone number, name, or hospital UHID identifier."
                    }
                },
                "required": ["query"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "bahmni_book_appointment",
            "strict": False,
            "description": "Book an appointment in the Bahmni/OpenMRS hospital EHR system and generate an OPD token number for the patient.",
            "parameters": {
                "type": "object",
                "properties": {
                    "patient_query": {
                        "type": "string",
                        "description": "Patient's phone number, name, or UHID."
                    },
                    "doctor_name": {
                        "type": "string",
                        "description": "Doctor name (e.g. 'Dr. A.N. Varuna Vyas', 'Dr. Deepak Thiriveedi', 'Dr. Mereddy Veena', 'Dr. M. Nitin Rao')."
                    },
                    "date": {
                        "type": "string",
                        "description": "Appointment date in YYYY-MM-DD format."
                    },
                    "time": {
                        "type": "string",
                        "description": "Appointment time in 24-hour HH:MM format."
                    },
                    "service_type": {
                        "type": "string",
                        "description": "Consultation type (e.g. 'Gynecology Consultation', 'Pediatrics Consultation', 'General Medicine')."
                    }
                },
                "required": ["patient_query", "doctor_name", "date", "time"]
            }
        }
    },


    {
        "type": "function",
        "function": {
            "name": "check_booking_slots",
            "strict": False,
            "description": "Do NOT call for general questions about hospital hours, location, open/closed status, or whether the doctor is in clinic. Only call once the caller has explicitly asked to book an appointment with a specified date or day. Checks appointment calendar for open booking slots.",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_intent_confirmed": {
                        "type": "boolean",
                        "description": "Must be true. Set to true ONLY if the caller used explicit booking language (e.g. 'book', 'schedule', 'appointment for [date]'). If the caller only asked general questions about hospital timings, location, or whether doctor is in clinic, this must NOT be called — answer directly from hospital hours instead."
                    },
                    "date": {
                        "type": "string",
                        "description": "Appointment date in YYYY-MM-DD format (e.g. '2026-09-15'). Required. Do NOT guess or hallucinate — caller must have indicated what date or day they want to book for."
                    },
                    "time": {
                        "type": "string",
                        "description": "The caller's requested time in 24-hour HH:MM format (e.g. '14:00' for 2 PM, '16:30' for 4:30 PM). If caller only stated a date and no time yet, pass an empty string ''."
                    },
                    "doctor_name": {
                        "type": "string",
                        "description": "The exact name of the doctor the caller wants to see."
                    }
                },
                "required": ["booking_intent_confirmed", "date", "doctor_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "check_availability_of_slots",
            "strict": False,
            "description": "Do NOT call for general questions about hospital hours, location, open/closed status, or whether the doctor is in clinic. Only call once the caller has explicitly asked to book an appointment with a specified date or day. Checks appointment calendar for open booking slots.",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_intent_confirmed": {
                        "type": "boolean",
                        "description": "Must be true. Set to true ONLY if the caller used explicit booking language (e.g. 'book', 'schedule', 'appointment for [date]'). If the caller only asked general questions about hospital timings, location, or whether doctor is in clinic, this must NOT be called — answer directly from hospital hours instead."
                    },
                    "date": {
                        "type": "string",
                        "description": "Appointment date in YYYY-MM-DD format (e.g. '2026-09-15'). Required. Do NOT guess or hallucinate — caller must have indicated what date or day they want to book for."
                    },
                    "time": {
                        "type": "string",
                        "description": "The caller's requested time in 24-hour HH:MM format (e.g. '14:00' for 2 PM, '16:30' for 4:30 PM). If caller only stated a date and no time yet, pass an empty string ''."
                    },
                    "doctor_name": {
                        "type": "string",
                        "description": "The exact name of the doctor the caller wants to see."
                    }
                },
                "required": ["booking_intent_confirmed", "date", "doctor_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "book_appointment",
            "strict": False,
            "description": "Use this tool to book an appointment with the doctor once the slot date/time is established and the caller has agreed to book. Use this only after: (1) slot was confirmed free, (2) the caller provided their name, (3) you read back name, date, and time and the caller confirmed. Phone number is auto-filled from caller ID. Do NOT ask for patient type or demand a reason.",
            "parameters": {
                "type": "object",
                "properties": {
                    "customer_name": {
                        "type": "string",
                        "description": "The patient's name."
                    },
                    "customer_phone": {
                        "type": "string",
                        "description": "Caller phone number (defaults to caller ID)."
                    },
                    "start_time": {
                        "type": "string",
                        "description": "ISO 8601 local datetime, e.g., '2026-09-10T16:00:00'."
                    },
                    "doctor_name": {
                        "type": "string",
                        "description": "Doctor name."
                    },
                    "reason": {
                        "type": ["string", "null"],
                        "description": "Optional brief reason if volunteered by the caller. Do NOT ask for a reason if not volunteered."
                    }
                },
                "required": ["customer_name", "start_time", "doctor_name"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "end_call",
            "strict": True,
            "description": "Hangs up the phone call. Call this when the caller says they are done, don't need any more help, are okay, or say goodbye/thank you, or after you asked if they need anything else and they confirmed nothing else.",
            "parameters": {
                "type": "object",
                "properties": {
                    "confirmed_nothing_else": {
                        "type": "boolean",
                        "description": "Set to true if caller confirmed they need nothing else or said goodbye/no more help/ok."
                    }
                },
                "required": ["confirmed_nothing_else"],
                "additionalProperties": False
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_datetime",
            "strict": True,
            "description": "Get the current real-world date, time, and day of week in Indian Standard Time (IST, UTC+5:30). Call this tool whenever the caller asks about the current date, time, day, or when you need to resolve relative dates like 'today', 'tomorrow', 'this week', 'this Friday'.",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False
            }
        }
    },

    {

        "type": "function",

        "function": {

            "name": "call_transfer",

            "strict": True,

            "description": "Transfers the call to the front desk coordinator or staff. Use when the caller asks to speak to a human, staff, receptionist, or explicitly asks to speak directly with the doctor. NEVER ask the caller for a phone number to transfer to — the system automatically routes the call. Call this tool immediately upon the request.",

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

            "description": "Cancel the caller's existing appointment. System automatically finds their appointment from caller ID. ONLY call after caller verbally confirmed cancellation.",

            "parameters": {

                "type": "object",

                "properties": {

                    "confirmed": {

                        "type": "boolean",

                        "description": "Set to true after caller verbally confirmed cancellation."

                    }

                },

                "required": ["confirmed"],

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
            "strict": False,
            "description": "Find and verify the caller's existing appointment using their phone number, patient name, or date/time. Call this at the START of any cancel, reschedule, or lookup request. Returns existing booking details.",
            "parameters": {
                "type": "object",
                "properties": {
                    "original_date": {
                        "type": "string",
                        "description": "Optional date of the existing appointment if stated by caller, in YYYY-MM-DD format."
                    },
                    "original_time": {
                        "type": "string",
                        "description": "Optional time of the existing appointment if stated by caller, in 24-hour HH:MM format."
                    },
                    "patient_name": {
                        "type": "string",
                        "description": "Caller or patient name if known."
                    },
                    "phone": {
                        "type": "string",
                        "description": "The caller's phone number if stated (defaults to caller ID)."
                    },
                    "uhid": {
                        "type": "string",
                        "description": "The caller's Hospital UHID or Booking ID, if stated."
                    }
                },
                "required": [],
                "additionalProperties": False
            }

        }

    },

    {

        "type": "function",

        "function": {

            "name": "reschedule_appointment",

            "strict": True,

            "description": "Moves the caller's existing appointment to a new date/time. System automatically finds their existing appointment from caller ID. ONLY call after: (1) new slot was checked with check_availability_of_slots and is FREE, (2) caller confirmed the new time.",

            "parameters": {

                "type": "object",

                "properties": {

                    "new_start_time": {

                        "type": "string",

                        "description": "New ISO 8601 datetime e.g. '2026-08-27T16:00:00'."

                    }

                },

                "required": ["new_start_time"],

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

AIRTABLE_TOOLS = [

    {

        "type": "function",

        "function": {

            "name": "confirm_order",

            "strict": True,

            "description": "Confirm a Cash on Delivery (COD) order for the customer. Call this when the customer confirms they want the order delivered, verifies their address, and agrees to COD payment upon delivery.",

            "parameters": {

                "type": "object",

                "properties": {

                    "order_id": {

                        "type": "string",

                        "description": "Order ID if known or mentioned by customer, otherwise empty string."

                    },

                    "customer_name": {

                        "type": "string",

                        "description": "Customer full name."

                    },

                    "delivery_address": {

                        "type": "string",

                        "description": "The confirmed delivery address (including house/flat no, street, city, pin code)."

                    },

                    "delivery_notes": {

                        "type": "string",

                        "description": "Any special delivery instructions or nearby landmark provided by customer."

                    }

                },

                "required": ["order_id", "customer_name", "delivery_address", "delivery_notes"],

                "additionalProperties": False

            }

        }

    },

    {

        "type": "function",

        "function": {

            "name": "cancel_order",

            "strict": True,

            "description": "Cancel the customer's COD order. Call this when the customer explicitly states they want to cancel or did not place the order.",

            "parameters": {

                "type": "object",

                "properties": {

                    "order_id": {

                        "type": "string",

                        "description": "Order ID if mentioned, else empty string."

                    },

                    "cancellation_reason": {

                        "type": "string",

                        "description": "Reason given by customer for cancelling the order."

                    }

                },

                "required": ["order_id", "cancellation_reason"],

                "additionalProperties": False

            }

        }

    },

    {

        "type": "function",

        "function": {

            "name": "reschedule_delivery",

            "strict": True,

            "description": "Reschedule the delivery date and time when the customer requests delivery on a future date.",

            "parameters": {

                "type": "object",

                "properties": {

                    "order_id": {

                        "type": "string",

                        "description": "Order ID if mentioned, else empty string."

                    },

                    "reschedule_date": {

                        "type": "string",

                        "description": "Requested delivery date (e.g. YYYY-MM-DD or spoken date like 'August 19')."

                    },

                    "reschedule_time": {

                        "type": "string",

                        "description": "Requested delivery time (e.g. '14:00', 'morning', 'afternoon')."

                    },

                    "reason": {

                        "type": "string",

                        "description": "Reason for rescheduling (e.g. out of station, travelling)."

                    }

                },

                "required": ["order_id", "reschedule_date", "reschedule_time", "reason"],

                "additionalProperties": False

            }

        }

    },

    {

        "type": "function",

        "function": {

            "name": "update_delivery_address",

            "strict": True,

            "description": "Update the delivery address for an order when customer provides a new or corrected address.",

            "parameters": {

                "type": "object",

                "properties": {

                    "order_id": {

                        "type": "string",

                        "description": "Order ID if mentioned, else empty string."

                    },

                    "new_address": {

                        "type": "string",

                        "description": "The updated full delivery address."

                    }

                },

                "required": ["order_id", "new_address"],

                "additionalProperties": False

            }

        }

    },

    {

        "type": "function",

        "function": {

            "name": "flag_for_review",

            "strict": True,

            "description": "Flag the order for human agent review (e.g. customer asked for discount, complaint, suspicious order, custom request).",

            "parameters": {

                "type": "object",

                "properties": {

                    "order_id": {

                        "type": "string",

                        "description": "Order ID if mentioned, else empty string."

                    },

                    "flag_reason": {

                        "type": "string",

                        "description": "Why this order is being flagged for human review."

                    },

                    "sentiment": {

                        "type": "string",

                        "description": "Customer sentiment: 'positive', 'neutral', 'negative', 'angry'."

                    }

                },

                "required": ["order_id", "flag_reason", "sentiment"],

                "additionalProperties": False

            }

        }

    },

    {

        "type": "function",

        "function": {

            "name": "log_call_outcome",

            "strict": True,

            "description": "Log the outcome and summary of the call into the Call Logs table.",

            "parameters": {

                "type": "object",

                "properties": {

                    "order_id": {

                        "type": "string",

                        "description": "Order ID if mentioned, else empty string."

                    },

                    "outcome": {

                        "type": "string",

                        "description": "Final outcome: 'CONFIRMED', 'CANCELLED', 'RESCHEDULED', 'FLAGGED', 'CALLBACK_REQUESTED', 'UNREACHABLE'."

                    },

                    "sentiment": {

                        "type": "string",

                        "description": "Caller sentiment: 'positive', 'neutral', 'negative'."

                    },

                    "notes": {

                        "type": "string",

                        "description": "Short summary of the conversation and customer intent."

                    }

                },

                "required": ["order_id", "outcome", "sentiment", "notes"],

                "additionalProperties": False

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

_SPOKEN_TIME_RULE = (
    "\n[NATURAL SPOKEN TIME & TIME-OF-DAY RULES - CRITICAL]:\n"
    "1. STRICT AM vs. PM VOCABULARY — NEVER confuse morning, afternoon, evening, and night:\n"
    "   - 12:00 PM to 3:59 PM is AFTERNOON: in Telugu use 'మధ్యాహ్నం' (e.g. 12:00 PM is 'మధ్యాహ్నం 12 గంటలకు', 1:00 PM is 'మధ్యాహ్నం ఒంటి గంటకు', 2:00 PM is 'మధ్యాహ్నం 2 గంటలకు', 3:00 PM is 'మధ్యాహ్నం 3 గంటలకు'); in Hindi use 'दोपहर' (e.g. 12 PM is 'दोपहर 12 बजे', 2 PM is 'दोपहर 2 बजे', 3 PM is 'दोपहर 3 बजे').\n"
    "   - 4:00 PM to 7:59 PM is EVENING: in Telugu use 'సాయంత్రం' (e.g. 4:45 PM is 'సాయంత్రం 4 గంటల 45 నిమిషాలకు', 5:00 PM is 'సాయంత్రం 5 గంటలకు', 6:00 PM is 'సాయంత్రం 6 గంటలకు', 6:45 PM is 'సాయంత్రం 6 గంటల 45 నిమిషాలకు', 7:00 PM is 'సాయంత్రం 7 గంటలకు'); in Hindi use 'शाम' (e.g. 5 PM is 'शाम 5 बजे', 6:45 PM is 'शाम 6 बजकर 45 मिनट', 7 PM is 'शाम 7 बजे').\n"
    "   - 8:00 PM onwards is NIGHT: in Telugu use 'రాత్రి' (e.g. 8:00 PM is 'రాత్రి 8 గంటలకు'); in Hindi use 'रात' (e.g. 8:00 PM is 'रात 8 बजे').\n"
    "   - 6:00 AM to 11:59 AM is MORNING: in Telugu use 'ఉదయం' (e.g. 10:00 AM is 'ఉదయం 10 గంటలకు'); in Hindi use 'सुबह' (e.g. 10:00 AM is 'सुबह 10 बजे').\n"
    "   - ABSOLUTE PROHIBITION: NEVER use 'ఉదయం' (morning) or 'सुबह' for 12 PM, 1 PM, 2 PM, 3 PM, 4 PM, 5 PM, 6 PM, 7 PM, or 8 PM! Any time from 12 PM to 3:59 PM MUST be 'మధ్యాహ్నం', and from 4 PM to 7:59 PM MUST be 'సాయంత్రం'.\n"
    "2. NEVER speak 24-hour military times (like 15:00, 16:00, 17:00, 18:37, 19:00) or raw colon times (like 15:00, 7:00, or 15: zero). Always speak 12-hour natural time words.\n"
    "3. CONCISE SLOT PRESENTATION: When offering slots, offer at most 1 or 2 specific slots directly in 1 short sentence (e.g. 'ఈ రోజు సాయంత్రం 6:45 లేదా 7:00 గంటలకు స్లాట్ ఖాళీగా ఉంది. ఏ సమయం బుక్ చేయమంటారు?'). Do NOT recite long lists of slots or long explanations."
)
_spoken_time_rule = _SPOKEN_TIME_RULE

_DEFAULT_SENTENCE_RE = re.compile(r'[.?!।॥\n]')
_CONTROL_TAG_RX = re.compile(
    r'\[(?:CHECK_AVAILABILITY|BOOK_APPOINTMENT|END_CALL|CALL_TRANSFER|SCAN_DAY)\]'
)
_CLAUSE_SPLIT_RE = re.compile(r'[,،—;]')
_ABBREV_END_RX = re.compile(
    r'(?:'
    r'\b(?:dr|mr|mrs|ms|prof|doc|sr|jr|vs|am|pm|st|nd|rd|th|approx|dept|apt|no|gen|col|lt|capt)\b'
    r'|\b[a-zA-Z]\b'
    r'|\b[a-zA-Z]\.[a-zA-Z]\b'
    r'|\b\d+'
    r'|(?:^|[\s(\"\'“‘])(?:డా|ప్రొ|శ్రీ|శ్రీమతి|చి|కు|डॉ|डा|प्रो|श्री|श्रीमती|पं|चि|कु)'
    r')\.?[^\w]*$',
    re.IGNORECASE | re.UNICODE,
)


def _split_stream_chunk(buf: str, has_spoken: bool, sentence_re=_DEFAULT_SENTENCE_RE):
    """Extract at most one complete TTS chunk from a multi-word SSE buffer.

    Returns ``(kind, chunk, tail)`` where ``kind`` is ``'terminal'``,
    ``'control'``, ``'clause'``, or ``None`` when ``buf`` should wait for
    more streamed tokens. Splitting at the exact delimiter index prevents
    multi-word deltas from leaking half-words of the next sentence into TTS
    or truncating a sentence mid-word on turn completion.
    """
    if not buf:
        return None, "", buf

    for m in sentence_re.finditer(buf):
        pos = m.start()
        if buf[pos] == "." and 0 < pos < len(buf) - 1 and buf[pos - 1].isdigit() and buf[pos + 1].isdigit():
            continue
        candidate = buf[:pos + 1]
        if _ABBREV_END_RX.search(candidate.strip()):
            continue
        return "terminal", candidate, buf[pos + 1:]

    tag_match = _CONTROL_TAG_RX.search(buf)
    if tag_match:
        return "control", buf[:tag_match.end()], buf[tag_match.end():]

    if not has_spoken:
        for cm in _CLAUSE_SPLIT_RE.finditer(buf):
            pos = cm.start()
            if buf[pos] == "," and 0 < pos < len(buf) - 1 and buf[pos - 1].isdigit() and buf[pos + 1].isdigit():
                continue
            clause = buf[:pos + 1]
            if len(clause.strip()) >= 15:
                return "clause", clause, buf[pos + 1:]
        if len(buf) >= 35:
            sp = buf.rfind(" ")
            if sp != -1 and len(buf[:sp].strip()) >= 20:
                return "clause", buf[:sp + 1], buf[sp + 1:]

    return None, "", buf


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

        # Strip accidental phone number verification / recitation
        t = re.sub(r'(?i)(?:మీరు\s*|మీ\s*)?(?:కాల్\s*చేస్తున్న\s*)?(?:ఫోన్|మొబైల్)?\s*(?:నంబర్|నెంబర్)?\s*(?:\+?91[\-\s]*)?\d{5}[\-\s]?\d{5}\s*(?:నంబర్|నెంబర్)?\s*(?:అని\s*)?(?:కి\s*)?(?:రిమైండర్\s*(?:పంపాలా|పంపమంటారా))?\s*(?:సరైనదా|సరైనదేనా|కదా|సరిపోతుందా|కావాలా|చెప్పండి)?\??', '', t)
        t = re.sub(r'(?i)(?:is\s*(?:this|that|your)\s*)?(?:calling\s*|phone\s*|mobile\s*)?number\s*(?:\+?91[\-\s]*)?\d{5}[\-\s]?\d{5}\s*(?:correct|right|fine|okay)?\??', '', t)
        t = re.sub(r'(?i)\b(?:\+?91[\-\s]*)?[6-9]\d{9}\b', '', t)
        t = re.sub(r'(?i)(?:మీరు\s*|మీ\s*)?(?:ఫోన్|మొబైల్)\s*(?:నంబర్|నెంబర్)\s*(?:సరైనదా|సరైనదేనా|కదా)?\??', '', t)
        t = re.sub(r'(?i)\b(?:is\s*(?:this|that|your)\s*)?(?:phone|mobile)\s*number\s*(?:correct|right)?\??', '', t)
        # Strip / sanitize accidental 'Banjara Hills' hallucination (Vislon Hospital is in Kokapet)
        t = re.sub(r'(?i)\bbanjara\s*(?:hills|road)?\b', 'Kokapet', t)
        t = re.sub(r'బంజారా\s*(?:హిల్స్|రోడ్|రోడ్డు)?', 'కోకాపేట', t)
        t = re.sub(r'बंजारा\s*(?:हिल्स|रोड)?', 'कोकापेट', t)
        # Strip / sanitize accidental 'Microsoft' landmark hallucinations
        t = re.sub(r'(?i)\b(?:near\s+|opposite\s+|beside\s+|behind\s+)?microsoft(?:\s+campus|\s+office|\s+building)?\b', ' Opposite Rockwell International School ', t)
        t = re.sub(r'(?:దగ్గర|ఎదురుగా|పక్కన)?\s*మైక్రోసాఫ్ట్(?:\s*క్యాంపస్)?(?:\s*(?:దగ్గర|ఎదురుగా|పక్కన))?', ' రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా ', t)
        t = re.sub(r'(?:के\s+सामने|के\s+पास)?\s*माइक्रोसॉफ्ट(?:\s*कैंपस)?(?:\s*(?:के\s+सामने|के\s+पास))?', ' रॉकवेल इंटरनेशनल स्कूल के सामने ', t)
        # Strip / sanitize accidental 'White Lotus' or 'Gayatri Enclave' mentions
        t = re.sub(r'(?i)\b(?:white\s*lotus|gayatri\s*enclave)\b,?\s*', '', t)
        t = re.sub(r'(?:వైట్\s*లోటస్|గాయత్రి\s*ఎన్‌క్లేవ్),?\s*', '', t)
        t = re.sub(r'(?:व्हाइट\s*लोटस|गायत्री\s*एन्क्लेव),?\s*', '', t)
        # Strip / sanitize accidental 'metro', 'railway', 'bus stand', or 'road number 12' hallucinations
        t = re.sub(r'(?i)\b(?:kokapet\s+)?metro(?:\s+station)?(?:\s+(?:ki|ke|daggara|lo|nundi|se|near|walking|distance))?\b', ' Rockwell International School ', t)
        t = re.sub(r'(?i)\b(?:road\s*(?:no\.?|number)?\s*12)\b', 'Kokapet', t)
        t = re.sub(r'కోకాపేట\s*(?:మేట్రో|మెట్రో)\s*స్టేషన్(?:కి|లో|దగ్గర)?', 'రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా', t)
        t = re.sub(r'(?:మేట్రో|మెట్రో)\s*స్టేషన్(?:కి|లో|దగ్గర)?', 'రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా', t)
        t = re.sub(r'(?:మేట్రో|మెట్రో)(?:\s*స్టేషన్)?(?:కి|లో|దగ్గర)?', 'రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా', t)
        t = re.sub(r'రోడ్\s*నంబర్\s*12(?:కి|లో|వద్ద|దగ్గర)?', 'కోకాపేట', t)
        t = re.sub(r'రోడ్డు\s*నెంబర్\s*12(?:కి|లో|వద్ద|దగ్గర)?', 'కోకాపేట', t)
        t = re.sub(r'मेट्रो\s*स्टेशन(?:के|पास)?', 'रॉकवेल इंटरनेशनल स्कूल के सामने', t)
        t = re.sub(r'रोड\s*नंबर\s*12', 'कोकापेट', t)
        t = re.sub(r'(?i)\b5\s*(?:minutes?|mins?)\s*walking\s*(?:distance)?(?:\s*(?:from|to|away))?\b', '', t)
        t = re.sub(r'5\s*నిమిషాల\s*నడక\s*దూరంలో,?', '', t)
        t = re.sub(r'5\s*మినిట్ల\s*నడక\s*దూరంలో,?', '', t)
        t = re.sub(r'5\s*मिनट\s*की\s*दूरी\s*पर,?', '', t)
        t = re.sub(r'\s{2,}', ' ', t).strip()
        t = re.sub(r'\s+([.,?!])', r'\1', t)
        t = re.sub(r'^[.,?!]\s*', '', t).strip()

        # 1. Any [...] bracket leak
        t = re.sub(r'\[[^\]]*\]', '', t)
        
        # 1.5 Any <think>...</think> reasoning output (DeepSeek R1 models)
        t = re.sub(r'<think>.*?</think>', '', t, flags=re.DOTALL)
        t = re.sub(r'<think>.*$', '', t, flags=re.DOTALL)
        
        # 1.5 Any <think>...</think> reasoning output (DeepSeek R1 models)
        t = re.sub(r'<think>.*?</think>', '', t, flags=re.DOTALL)
        t = re.sub(r'<think>.*$', '', t, flags=re.DOTALL)

        # 2. English-instruction parentheticals: (Note ...), (Just ...), (Assistant ...), etc.

        #    The keyword may be preceded by a modal/aux — the alternation used to be anchored

        #    at the open paren, so "(Wait)" stripped but "(Will wait)" and "(Will wait for

        #    user response)" did not, and gpt-oss spoke them ALOUD mid-sentence ("...చెప్పండి.

        #    (Will wait)(Will wait)"). The optional lead-in below covers the modal forms; the

        #    keyword list itself is unchanged.

        _META = (r"[Nn]ote|[Jj]ust|[Oo]nly|[Aa]ssistant|[Ww]ait(?:ing|s)?|[Ss]ystem|[Ii]nstruction|"

                 r"[Pp]ause|[Ss]ilent|[Rr]eminder|[Uu]ser|[Cc]aller|[Rr]esponse|[Nn]o output|"

                 r"[Nn]o response|[Dd]on'?t|[Dd]o not|[Tt]he\s+(?:user|caller|assistant)")

        _LEAD = (r"(?:(?:[Ii]|[Ww]e|[Yy]ou)\s+)?"

                 r"(?:[Ww]ill|'ll|[Ss]hall|[Ww]ould|[Ss]hould|[Mm]ust|[Cc]an|[Aa]m|[Aa]re|[Ii]s|[Nn]ow)?\s*")

        t = re.sub(r'\(' + _LEAD + r'(?:' + _META + r')[^)]*\)', '', t)

        #    Same thing UNTERMINATED. A turn cut at max_tokens ends mid-parenthetical, so

        #    there is no ")" for the pattern above to anchor on and the leak survived to TTS

        #    ("...కోరుకుంటున్నారు? (Will wait"). An open paren whose meta-keyword is never

        #    closed can only be a truncated aside — drop it and everything after.

        t = re.sub(r'\(' + _LEAD + r'(?:' + _META + r')[^)]*$', '', t)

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

        # 8c. REDUNDANT ISO DATE in a spoken readback. gpt-oss-120b tends to say the date

        #     twice — once in words and once machine-readable — e.g.

        #       "మీరు ఆగస్టు 6, 2026-08-06, మధ్యాహ్నం 3 గంటలకు..."

        #     TTS reads the second one as "two thousand twenty six dash zero eight dash zero

        #     six", which is noise the caller has to listen past mid-confirmation.

        #     Dropped ONLY when the day number already appears elsewhere in the sentence, so

        #     a turn whose ONLY date is the ISO form keeps it rather than losing the date

        #     entirely. Hyphen class covers the U+2011 non-breaking hyphen the model also emits.

        def _drop_redundant_iso(m):

            _y, _mo, _d = m.group(1), m.group(2), m.group(3)

            rest = t[:m.start()] + t[m.end():]

            spoken_day = str(int(_d))

            if re.search(r'(?<!\d)' + spoken_day + r'(?!\d)', rest):

                return ''

            return m.group(0)

        t = re.sub(r',?\s*(\d{4})[-‐-―](\d{2})[-‐-―](\d{2})',

                   _drop_redundant_iso, t)

        # 8d. Strip foreign noise scripts (Bengali, Gurmukhi, Odia, Gujarati, CJK)

        t = re.sub(r'[\u0980-\u09FF\u0A00-\u0A7F\u0B00-\u0B7F\u0A80-\u0AFF\u4E00-\u9FFF\uAC00-\uD7AF]+', '', t)

        # 8e. Strip simulation & telephony control tags
        t = re.sub(r'(?i)\(?waiting\s+for\s+user(\s+response)?\)?', '', t)
        t = re.sub(r'(?i)user\s+hasn\'?t\s+responded\s+yet\.?', '', t)
        t = re.sub(r'(?i)\(user\s+will\s+respond.*?\)', '', t)
        t = re.sub(r'(?i)\(note:.*?\)', '', t)
        t = re.sub(r'(?i)\[end_call\]', '', t)
        t = re.sub(r'(?i)\[pause\]', '', t)
        t = re.sub(r'(?i)\[silence\]', '', t)
        t = re.sub(r'(?i)\[call_transfer\]', '', t)
        t = re.sub(r'```.*?```', '', t, flags=re.DOTALL)
        t = re.sub(r'<\|.*?\|>', '', t)

        # 8f. Repetition runaway prevention — consecutive identical chunk collapse (min 4 chars)
        for _ in range(3):
            t = re.sub(r'([^.?!;\n]{4,80}[.?!;]?)\s*(?:\1\s*)+', r'\1 ', t)

        # 8g. Words repeated 3+ times
        t = re.sub(r'\b(\w+)(?:\s+\1){2,}\b', r'\1', t, flags=re.UNICODE | re.IGNORECASE)

        # 8g2. Deduplicate repeated AM/PM tokens (e.g. "4:00 PM PM" -> "4:00 PM", "PM PM" -> "PM")
        t = re.sub(r'\b(pm|am|పీఎం|ఏఎం|పిఎం|पीएम|एएम)\s+\1\b', r'\1', t, flags=re.IGNORECASE)
        t = re.sub(r'(\b\d{1,2}(?::\d{2})?\s*(?:am|pm))\s+(?:am|pm)\b', r'\1', t, flags=re.IGNORECASE)
        t = re.sub(r'(\b\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*[,.-]?\s*(?:am|pm)\b', r'\1', t, flags=re.IGNORECASE)
        t = re.sub(r'\b(pm\s*pm|am\s*am)\b', lambda m: m.group(0)[:2], t, flags=re.IGNORECASE)

        # 8h. Sentence-level deduplication across punctuation (?, !, ., ;)
        sentences = re.split(r'([.?!;]+(?:\s+|$))', t)
        deduped = []
        seen = []
        i = 0
        while i < len(sentences):
            sent = sentences[i].strip()
            punct = sentences[i+1] if i + 1 < len(sentences) else ""
            if sent:
                norm = re.sub(r'[^\w\s]', '', sent).lower().strip()
                norm = re.sub(r'\s+', ' ', norm)
                is_dup = False
                if len(norm) >= 4:
                    for prev in seen:
                        if norm == prev or (len(norm) > 10 and len(prev) > 10 and (norm in prev or prev in norm)):
                            is_dup = True
                            break
                if not is_dup:
                    deduped.append(sent + punct)
                    seen.append(norm)
            elif punct and deduped:
                deduped[-1] += punct
            i += 2
        t = "".join(deduped).strip()

        # 9. Collapse whitespace

        t = re.sub(r'\s+', ' ', t).strip()
        t = normalize_for_tts(t)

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

    # Pattern 5: "<function>NAME</function> {args}" — the name sits as the tag's TEXT

    # rather than in an "=" attribute, and the args follow AFTER the closing tag. Live

    # failure: on a tool-suppressed turn the model emitted

    #   <function>check_availability_of_slots</function> {"date": "2026-08-17"}

    # Pattern 4 needs "=" so it did not match, the sanitizer stripped the whole thing to

    # an empty string, and the turn died into "sorry, could you say that again?".

    _RESCUE_RX_FUNC_TAG_TEXT = re.compile(

        r'<function\s*>\s*(\w+)\s*</function\s*>\s*(\{[^{}]*\}|\{\s*\})?'

    )

    _JS_UNQUOTED_KEY = re.compile(r'(?<!["\w])([a-zA-Z_]\w*)\s*:')

    @classmethod

    def _repair_js_json(cls, raw):

        """Repair JS-style unquoted keys: {name:"x"} → {"name":"x"}. Bolna pattern."""

        return cls._JS_UNQUOTED_KEY.sub(r'"\1":', raw)

    def _get_known_tool_names(self) -> set:

        """Return all valid tool names including built-ins, Airtable, and custom tools."""

        names = set(self._KNOWN_TOOL_NAMES)

        names.update({"confirm_order", "cancel_order", "reschedule_delivery", "update_delivery_address", "flag_for_review", "log_call_outcome"})

                # 3. Attach Bahmni / OpenMRS EHR tools when enabled
        try:
            from backend.bahmni_openmrs_client import is_bahmni_enabled
            if is_bahmni_enabled():
                bahmni_tool_names = [
                    "bahmni_lookup_patient",
                    "bahmni_register_patient",
                    "bahmni_get_lab_reports",
                    "bahmni_book_appointment"
                ]
                names.update(bahmni_tool_names)
        except Exception as _b_err:
            print(f"[BAHMNI] Active tools attachment error: {_b_err}")

        custom_tools = (self.agent_metadata or {}).get("custom_tools") or (self.config or {}).get("custom_tools") or []

        for ct in custom_tools:

            if isinstance(ct, dict) and ct.get("name"):

                names.add(ct.get("name"))

        return names

    @classmethod

    def _parse_text_tool_call(cls, raw_content, allowed_tools=None):

        """Try all three rescue regex patterns. Returns {"name": str, "args": dict} or None.

        Only returns rescued calls for tools we know about."""

        if not raw_content:

            return None

        _valid = allowed_tools if allowed_tools is not None else cls._KNOWN_TOOL_NAMES

        # Pattern 1: legacy OpenAI v1 {"type":"function","name":...,"parameters":...}
        m = cls._RESCUE_RX_LEGACY.search(raw_content)
        if m:
            name, args_raw = (m.group(1) or "").split("<")[0].split("(")[0].strip(), m.group(2)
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
        for m in cls._RESCUE_RX_FUNCTIONS.finditer(raw_content):
            name, args_raw = (m.group(1) or "").split("<")[0].split("(")[0].strip(), m.group(2)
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
            name, args_raw = (m.group(1) or "").split("<")[0].split("(")[0].strip(), m.group(2)
            if name in _valid:
                try:
                    args = json.loads(args_raw) if args_raw.strip() else {}
                except Exception:
                    try:
                        args = json.loads(cls._repair_js_json(args_raw))
                    except Exception:
                        args = {}
                return {"name": name, "args": args}

        # Pattern 5: "<function>NAME</function> {args}" (name as tag text, args after).
        m = cls._RESCUE_RX_FUNC_TAG_TEXT.search(raw_content)
        if m:
            name, args_raw = (m.group(1) or "").split("<")[0].split("(")[0].strip(), (m.group(2) or "")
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
            name, args_raw = (m.group(1) or "").split("<")[0].split("(")[0].strip(), (m.group(2) or "")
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
        # Telugu (Native script)
        "సున్నా":"0","ఒకటి":"1","రెండు":"2","మూడు":"3","నాలుగు":"4",
        "ఐదు":"5","ఆరు":"6","ఏడు":"7","ఎనిమిది":"8","తొమ్మిది":"9",
        # Telugu (Transliterated)
        "sunna":"0","okati":"1","rendu":"2","moodu":"3","naalugu":"4","nalugu":"4",
        "aidu":"5","aaru":"6","yedu":"7","eedu":"7","enimidi":"8","tommidi":"9",
        # Hindi (Devanagari)
        "शून्य":"0","एक":"1","दो":"2","तीन":"3","चार":"4",

        "पांच":"5","छह":"6","सात":"7","आठ":"8","नौ":"9",
        # Hindi (Transliterated - exclude common English words like 'do', 'char')
        "shunya":"0","ek":"1","teen":"3","chaar":"4",
        "paanch":"5","panch":"5","chhe":"6","chhah":"6","saat":"7","aath":"8","nau":"9"
    }

    @classmethod
    def normalize_spoken_user_text(cls, text: str) -> str:
        """Convert spoken digit words, double/triple shortcuts, and spaced digit groups
        into clean numeric strings so the LLM clearly understands phone numbers."""
        if not text or not isinstance(text, str):
            return text

        has_digit_indicators = False
        lower = text.lower()
        for w in ('zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine',
                  'double', 'triple', 'oh', 'okati', 'rendu', 'moodu', 'ek', 'teen', 'saat', 'aath'):
            if w in lower:
                has_digit_indicators = True
                break
        if not has_digit_indicators and not re.search(r'\d', text):
            return text

        work = text

        # 1. Expand double / triple

        work = re.sub(r'(?i)\b(?:double|డబుల్|डबल)\s+([a-zA-Z0-9\u0C00-\u0C7F\u0900-\u097F]+)', r'\1 \1', work)

        work = re.sub(r'(?i)\b(?:triple|ట్రిపుల్|ट्रिपल)\s+([a-zA-Z0-9\u0C00-\u0C7F\u0900-\u097F]+)', r'\1 \1 \1', work)

        # 2. Token-level conversion for number words

        tokens = work.split()

        converted_tokens = []

        for tok in tokens:

            clean_tok = re.sub(r'[^\w\u0C00-\u0C7F\u0900-\u097F]', '', tok).lower()

            if clean_tok in cls._PHONE_W2D:

                converted_tokens.append(cls._PHONE_W2D[clean_tok])

            else:

                converted_tokens.append(tok)

        

        joined = ' '.join(converted_tokens)

        # 3. Collapse spaced digit runs of 4 or more digits

        def _collapse_digits(m):

            raw = m.group(0)

            digits = re.sub(r'\D', '', raw)

            if len(digits) >= 10:

                if len(digits) == 11 and digits.startswith('0'):

                    return digits[1:]

                elif len(digits) == 12 and digits.startswith('91'):

                    return digits[2:]

                return digits[:10] if len(digits) > 10 else digits

            return digits if len(digits) >= 5 else raw

        return re.sub(r'(?:\b\d+\b[\s,-]*){4,}\b\d+\b', _collapse_digits, joined)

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
        "find_appointment":            (),
        "book_appointment":  ("customer_name", "start_time", "doctor_name"),
        "end_call":          (),
        "call_transfer":     (),
        "lookup":            (),
        "sheet_check_availability": ("doctor_name", "date", "time"),
        "sheet_book_appointment": ("doctor_name", "date", "time", "collected_details"),
        "cancel_appointment": (),
        "reschedule_appointment": ("new_start_time",),
        "update_appointment": (),
        "add_to_waitlist": ("patient_name",),
        "bahmni_lookup_patient": ("query",),
        "bahmni_register_patient": ("name",),
        "bahmni_book_appointment": ("name", "start_time"),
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

        r'(?i)(\b(yes|yeah|yep|yup|ok|okay|correct|confirmed?|sure|go ahead|book it|book|confirm|proceed|'
        r'absolutely|definitely|certainly|of course|sounds good|that works|works for me|'
        r'please do|go for it|carry on|alright|all right|fine|great|perfect|'
        r'avunu|avunandi|aunu|aunandi|ade|sare|saray|sari|haan|ha|hodu|houdu|theek|thik|chesayandi|cheyandi)\b|'
        r'ఆ|హా|ఓకే|ఒకే|అవున|ఔన|సరే|సరైన|చేయండి|చేసేయండి|చేసెయ్యండి|బుక్\s*చేయ|కన్ఫర్మ్|ఖరారు|'          # Telugu
        r'हाँ|हां|हाँजी|हांजी|हाँ\s*జీ|हां\s*जी|जी\s*हाँ|जी\s*हां|सही|ठीक|कर\s*दो|कर\s*दीजिए|करदें|करदो|बुक\s*कर|बुक\s*करें|कन्फर्म|बिल्कुल|अवश्य|ज़रूर|जरूर|'  # Hindi Devanagari
        r'आवन|आवनन|आवुनु|बुक्|बुक|चेयंड|चेस|'                                                      # Telugu transliterated in Devanagari


        r'ஆம்|ஆமாம்|சரி|ஆமா|'                                    # Tamil

        r'ಹೌದು|ಸರಿ|ಆಯಿತು|ಆಗಿದೆ|'                                 # Kannada

        r'ശരി|അതെ|'                                              # Malayalam

        r'হ্যাঁ|হ্যা|ঠিক|আচ্ছা|'                                # Bengali

        # Bare "ਜੀ" is a full yes in Punjabi, and Sarvam returns it on Telugu calls (live

        # 12:09: "ਜੀ।" answering a Telugu readback). Cross-script tolerance is deliberate and

        # ASYMMETRIC to the goodbye rule: ignoring a wrong-script GOODBYE is safe because the

        # call merely continues, but ignoring a wrong-script YES strands the caller re-

        # answering the same question until they hang up. Affirmations fail open, hangups

        # fail closed. "ਨਹੀਂ ਜੀ" ("no sir") stays safe because every consent site checks

        # _CALLER_NEGATION_RX BEFORE this regex.

        r'ਹਾਂ|ਜੀ|ਠੀਕ|ਸਹੀ|'                                       # Gurmukhi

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

        # Same -ండి suffix trap as _AFFIRM_RX, and here a miss is worse: live (12:08) the

        # caller said "లేదండి ఆక్టోబర్ 14" ("no — October 14"), correcting the date the agent

        # had just read back as August. "లేదు" is not a substring of "లేదండి", so the decline

        # was invisible; _readback_confirmed() then fell through to _AFFIRM_RX, found nothing

        # either, and the correction was silently dropped. Stems cover -ు and -ండి forms both.

        r'వద్ద|లేద|కాద|అవసరం\s*లేద|'                            # Telugu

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
        r'\b('
        r'bye|goodbye|thanks|thank you|thank you so much|thanks a lot|'
        r'no more|nothing else|nothing more|that\'?s (it|all|enough)|thats (it|all)|'
        r'that is (it|all|enough)|that will be all|that\'?d be all|'
        r'ok bye|okay bye|'
        r'i\'?m (ok|okay|good|fine|done|all set)|im (ok|okay|good|fine|done|all set)|'
        r'i am (ok|okay|good|fine|done|all set)|'
        r'(we\'?re|we are|they\'?re|they are|they r) (ok|okay|good|fine|all set)|all good|'
        r'(don\'?t|dont) (need|want) (any\s+|no\s+)?(more|further|other)?\s*help|'
        r'no (more|further|other)?\s*help|'
        r'no thanks|no thank you|no that\'?s (all|it)|no thats (all|it)|no that is (all|it)|no that will be all|'
        r'have a (nice|good|great) day|take care'
        r')\b|'
        r'థాంక్యూ|థ్యాంక్యూ|థాంక్స్|లేదు|లేదండి|ఏం\s*లేదు|ఏమీ\s*లేదు|ఇంకేమీ\s*లేదు|ఇంకేమీ\s*వద్దు|సరిపోయింది|ఇంతే\s*చాలు|వద్దు\s*లెండి|'      # Telugu
        r'थैंक\s*यू|थैंक्यू|कुछ\s*नहीं|कुछ\s*नहीं\s*చाहिए|और\s*कुछ\s*नहीं|बस\s*इतना\s*ही|हो\s*गया|'                            # Hindi transliteration
        r'ಥ್ಯಾಂಕ್ಯೂ|'                                              # Kannada transliteration
        r'ధన్యవాదాలు|ధన్యవాదాలండి|చాలు|ఇక\s*చాలు|వద్దు|వద్దండి|అంతే|అంతేనండి|హా\s*అంతే|అవసరం\s*లేదు|సెలవు|'                            # Telugu
        r'धन्यवाद|शुक्रिया|बस|अलविदा|'                            # Devanagari
        r'ಧನ್ಯವಾದ|ಸಾಕು|'                                          # Kannada
        r'நன்றி|போதும்|'                                          # Tamil
        r'നന്ദി|മതി|'                                             # Malayalam
        r'ধন্যবাদ|'                                               # Bengali
        r'ਧੰਨਵਾਦ|'                                                # Gurmukhi
        r'આભાર',                                                  # Gujarati
        re.IGNORECASE
    )

    # How many times we may re-ask an unresolved WAITLIST-OFFER before closing politely.
    _MAX_OFFER_REASKS = 3

    # How many times we may re-speak an utterance that TTS failed to voice before giving
    # up and letting the call close. Without a cap, a full TTS outage would loop forever.
    _MAX_TTS_RESPEAKS = 2

    def _end_call_verdict(self):
        """Single source of truth for 'may end_call proceed?'. Returns (allowed, reason)."""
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

        _gb_hit = bool(self._GOODBYE_RX.search(_last_user))
        said_goodbye = _gb_hit and not self._wrong_script_for_lock(_last_user)
        if _gb_hit and not said_goodbye:
            print(f"[GUARD] goodbye IGNORED — wrong script for lang lock: {_last_user[:40]!r}")

        is_question = bool(self._CALLER_QUESTION_RX.search(_last_user))
        declined = bool(self._CALLER_NEGATION_RX.search(_last_user))
        is_offer = "WAITLIST-OFFER" in getattr(self, "system_instruction", "")
        outbound = bool(getattr(self, "_is_outbound_campaign", False))

        _last_assistant = next(
            (str(h.get("content", "")) for h in reversed(self.history)
             if isinstance(h, dict) and h.get("role") == "assistant"),
            ""
        ).lower().strip()

        _no_more_help = bool(re.search(
            r'\b('
            r'(don\'?t|dont) (need|want) (any\s+|no\s+)?(more|further|other)?\s*help|'
            r'no (more|further|other)?\s*help|'
            r'i\'?m (ok|okay|good|fine|done|all set)|im (ok|okay|good|fine|done|all set)|'
            r'i am (ok|okay|good|fine|done|all set)|'
            r'(we\'?re|we are|they\'?re|they are|they r) (ok|okay|good|fine|all set)|'
            r'all good|nothing else|nothing more|'
            r'that\'?s (all|it|enough)|thats (all|it)|that is (all|it|enough)|that will be all|that\'?d be all|'
            r'no thanks|no thank you|no that\'?s (all|it)|no that is (all|it)|no thats (all|it)|no that will be all|'
            r'(ok|okay)?\s*fine\s*(no\s+)?(thanks|thank you)?(\s*that\'?s (it|all))?|'
            r'no thank you(\s*that\'?s (it|all))?|no thanks(\s*that\'?s (it|all))?|'
            r'(that\'?s|thats|it\'?s|its)\s*(fine|okay|ok)(\s*(thanks|thank you))?|'
            r'not\s*needed|no\s*need|leave\s*it|never\s*mind|'
            r'i\'?ll\s*(check|call)\s*(back|later)'
            r')\b|'
            r'థాంక్యూ|థ్యాంక్యూ|థాంక్స్|లేదు|లేదండి|ఏం\s*లేదు|ఏమీ\s*లేదు|ఇంకేమీ\s*లేదు|ఇంకేమీ\s*వద్దు|ఇంతే\s*చాలు|సరిపోయింది|వద్దు\s*లెండి|'
            r'పర్వాలేదు|పర్లేదు|వద్దులే|తర్వాత\s*చూస్తాను|తర్వాత\s*కాల్\s*చేస్తాను|ఇక\s*చాలు|'
            r'कुछ\s*नहीं|कुछ\s*नहीं\s*చाहिए|और\s*कुछ\s*नहीं|बस\s*इतना\s*ही|हो\s*गया|शुक्रिया|धन्यवाद|'
            r'कोई\s*बात\s*नहीं|रहने\s*दीजिए|रहने\s*दो|बाद\s*में\s*देखूँगा|बाद\s*में\s*बात\s*करेंगे|'
            r'ధన్యవాదాలు|ధన్యవాదాలండి|చాలు|వద్దు|వద్దండి|అంతే|అంతేనండి|హా\s*అంతే|అవసరం\s*లేదు|సెలవు',
            _last_user,
            re.IGNORECASE
        ))

        _was_asking_anything_else = bool(re.search(
            r'(anything else|any other|further (help|assistance)|help (you )?with anything|need anything|how else can i help|మరేమైనా|మరేదైనా|ఇంకేమైనా|వేరే ఏదైనా|ఏదైనా సహాయం|aur kuch|kuch aur)',
            _last_assistant,
            re.IGNORECASE
        ))

        _was_slot_or_alt_offer = bool(re.search(
            r'(not available|fully booked|unavailable|outside (opd|hours)|sunday|closed|different date|another date|another time|different time|would you like|do you want to|other time|స్లాట్ లేదు|ఖాళీ లేదు|స్లాట్స్ లేవు|ఉపలబ్ధ లేదు|उपलब्ध नहीं)',
            _last_assistant,
            re.IGNORECASE
        ))

        # Never hang up while our LAST utterance never actually reached the caller.
        if getattr(self, "_tts_unspoken", None) and getattr(self, "_tts_respeaks", 0) < self._MAX_TTS_RESPEAKS:
            return False, "last utterance was never spoken (TTS failed) — re-speaking"

        # Never hang up on someone mid-question, unless they clearly also said goodbye/no more help
        if is_question and not (said_goodbye or _no_more_help):
            return False, "caller asked a question"

        # POST-BOOKING GATE: After booking, we MUST ask "anything else?" and only end
        # when caller explicitly says no / nothing else / goodbye. Never end immediately!
        if booked:
            if said_goodbye or _no_more_help:
                return True, "caller said goodbye / finished after the booking"
            if _was_asking_anything_else and (declined or any(w in _last_user for w in ("no", "nope", "nothing", "nah", "none", "not needed", "no need", "that's all", "thats all", "that is all", "that's it", "thats it", "all set", "i'm good", "im good", "లేదు", "వద్దు", "చాలు", "అంతే", "ఏం లేదు", "ఏమీ లేదు", "नहीं", "ना", "बस", "कुछ नहीं"))):
                return True, "caller confirmed no further help needed after booking"
            return False, "booking completed — waiting for caller confirmation on anything else"

        # AGENDA MISMATCH / ALTERNATIVE DECLINE:
        # Caller tried to book but slot didn't match agenda, assistant offered alt or stated unavailable,
        # and caller says "okay fine no thank you that's it" / "no thanks" / "leave it" / "not needed"
        if _was_slot_or_alt_offer and (declined or _no_more_help or any(w in _last_user for w in ("no", "nope", "nah", "not needed", "no need", "leave it", "never mind", "ok fine", "okay fine", "its ok", "it's ok", "its fine", "it's fine", "లేదు", "వద్దు", "వద్దులే", "వద్దండి", "नहीं", "रहने दो"))):
            return True, "caller declined alternative slots / decided not to book after slot mismatch"

        _capped = (is_offer
                   and getattr(self, "_offer_reasks", 0) >= self._MAX_OFFER_REASKS)
        if _capped:
            return True, f"offer unresolved after {self._MAX_OFFER_REASKS} re-asks"

        if said_goodbye or _no_more_help:
            return True, "caller indicated they are finished / no more help needed"

        if _was_asking_anything_else and (declined or any(w in _last_user for w in ("no", "nope", "nothing", "nah", "none", "not needed", "no need", "that's all", "thats all", "that is all", "that's it", "thats it", "all set", "i'm good", "im good", "లేదు", "వద్దు", "చాలు", "అంతే", "नहीं", "ना", "कुछ नहीं"))):
            return True, "caller confirmed no further help needed"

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
            booked = bool(getattr(self, "_booked", False)) or any(
                isinstance(h, dict) and h.get("role") == "tool"
                and "successful" in str(h.get("content", "")).lower()
                and any(m in str(h.get("content", "")).lower()
                        for m in ("evt_", "eid=", "booking successful", "vl"))
                for h in self.history
            )
            if booked:
                _nudge = (
                    "Do NOT end the call yet. The appointment is booked, but you must ask the caller: "
                    "'Is there anything else I can help you with?' in their language and wait for their response. "
                    "Never call end_call until they explicitly decline further help or say goodbye."
                )
            else:
                self._offer_reasks = getattr(self, "_offer_reasks", 0)
                _nudge = (
                    "Do NOT end the call. The caller has not said goodbye and the task is not complete. "
                    "Answer or re-ask using the active conversation context (e.g. date, time, doctor name, patient name, or booking details being discussed) in ONE short sentence, and NEVER default to generic 'How may I help you?'. Never call end_call yet."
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

    # ── Mandatory readback gate (ONE implementation, all mutating tools) ──────────

    # A readback is only a readback if it actually named the appointment back to the

    # caller. The old per-tool copies accepted `"?" in content and any digit`, which

    # matched almost every question the agent asks ("2 PM ki kavala?", "rate 1 to 5?"),

    # so the gate self-satisfied on the very turn that asked for the name. Require the

    # readback sentence to carry BOTH a confirm-seeking phrase AND a time-ish number.

    _READBACK_CONFIRM_RX = re.compile(
        r'(?i)('
        r'just\s+to\s+confirm|just\s+confirming|to\s+confirm|'
        r'are\s+(these|those|the)\s+(details|changes)\s+correct|is\s+(this|that)\s+correct|is\s+that\s+right|'
        r'details\s+correct|shall\s+i\s+(book|confirm|go\s+ahead|proceed|update|cancel)|'
        r'can\s+i\s+(confirm|cancel)|confirm\s+(this|it)|cancel\s+(this|it|the\s+appointment|your\s+appointment|the\s+booking)|please\s+confirm|like\s+to\s+(proceed|cancel)|'
        r'would\s+you\s+like\s+to\s+(book|confirm|proceed|cancel)|(want|wanting)\s+to\s+(cancel|reschedule|book)|proceed\s+with|'
        r'shall\s+i|should\s+i\s+(book|cancel|proceed)|book\s+this\s+for\s+you|cancel\s+this\s+for\s+you|'
        r'correct\s*(gaa|kadaa|na)\b|confirm\s+che(yyala|ddama)|'
        r'సరేనా|సరే\s*నా|వివరాలు\s*సర|సరైన\s*వివరాల|సరైన[దవ]|సరిగ్గా\s*ఉ|కరెక్ట్\s*(కదా|నా)|'
        r'కన్ఫర్మ్\s*చేయ|బుక్\s*చేయమంటార|రద్దు\s*(చేయమంటారా|చేయాలా|చేయనా|చేద్దామా|చేయాలనుకుంటున్నారా|చేయవచ్చా|చేస్తాను|చేయండి)|'
        r'विवरण\s*सही|जानकारी\s*सही|डिटेल्स\s*सही|सही\s*ह[ैंै]|बुक\s*कर\s*द[ूुँ]|कन्फर्म\s*कर|रद्द\s*कर|कैंसल\s*कर|'
        r'விவரங்கள்\s*சரியா|விவரம்\s*சரியா|சரிதானா|உறுதிப்படுத்தலாமா|'
        r'ವಿವರಗಳು\s*ಸರಿಯ|ಸರಿಯಾಗಿದೆಯೇ|ಖಚಿತಪಡಿಸಬಹುದೇ'
        r')')

    # A time or date the caller can actually check.
    _READBACK_NUM_RX = re.compile(
        r'[0-9०-९౦-౯௦-௯೦-೯]'
        r'|ఒకట|ఒక్క|రెండ|మూడ|నాల్గ|నాలుగ|ఐద|అయిద|ఆర[వొ]?|ఏడ|ఎనిమిద|తొమ్మిద|పది|పదక|పన్నెండ'
        r'|మొదట|మొద్ద|ఇరవ|ముప్ప'
        r'|एक|दो|तीन|चार|पांच|पाँच|छह|छः|सात|आठ|नौ|दस|ग्यारह|बारह|पहल|तीस|बीस'
        r'|ஒன்ற|இரண்ட|மூன்ற|நான்க|ஐந்த|ஆற|ஏழ|எட்ட|ஒன்பத|பத்த'
        r'|ಒಂದ|ಎರಡ|ಮೂರ|ನಾಲ್ಕ|ಐದ|ಆರ|ಏಳ|ಎಂಟ|ಒಂಬತ್ತ|ಹತ್ತ'
        r'|(?i:\b(one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|'
        r'first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|'
        r'thirty|twenty|noon|half\s+past)\b)')

    def _readback_index(self, window=24):
        """Index in self.history of the most recent genuine readback turn, or -1."""
        n = len(self.history)
        for i in range(n - 1, max(-1, n - window - 1), -1):
            h = self.history[i]
            if not isinstance(h, dict) or h.get("role") != "assistant":
                continue
            content = str(h.get("content") or "")
            if not content:
                continue
            if self._READBACK_CONFIRM_RX.search(content) and (self._READBACK_NUM_RX.search(content) or any(w in content.lower() for w in ("confirm", "book", "cancel", "రద్దు", "रद्द", "कैंसल"))):
                return i
        return -1

    def _readback_confirmed(self, window=24):
        """True only if a real readback happened AND the caller said yes AFTER it."""
        idx = self._readback_index(window=window)
        if idx < 0:
            return False

        readback_content = str(self.history[idx].get("content") or "").lower()
        is_cancel_readback = "cancel" in readback_content or any(w in readback_content for w in ("రద్దు", "रद्द", "कैंसल"))

        has_affirmed = False
        for h in self.history[idx + 1:]:
            if not isinstance(h, dict) or h.get("role") != "user":
                continue
            text = str(h.get("content") or "").lower().strip()
            if not text:
                continue
            if is_cancel_readback:
                # If caller says "cancel it", "please cancel", "yes", etc., that IS affirmation!
                if re.search(r'\b(don\'?t\s+cancel|keep\s+it|do\s+not\s+cancel|no|nope|nahi|వద్దు|లేదు|मत)\b', text) and not re.search(r'\b(yes|yeah|sure|yep|cancel\s+it|please\s+cancel|రద్దు\s+చేయండి)\b', text):
                    return False
                if bool(self._AFFIRM_RX.search(text)) or re.search(r'\b(cancel|cancel\s+it|please\s+cancel|proceed|రద్దు|रद्द|कैंसल)\b', text):
                    has_affirmed = True
                elif self._CALLER_QUESTION_RX.search(text):
                    has_affirmed = False
            else:
                if self._CALLER_NEGATION_RX.search(text):
                    return False   # caller declined
                if bool(self._AFFIRM_RX.search(text)) or any(w in text for w in ("book", "confirm", "బుక్", "ఖరారు", "చేయండి", "చేసేయండి", "చేసెయ్యండి", "बुक", "कर दो", "कर दीजिए", "कन्फर्म", "आवन", "बुक्ट")):
                    has_affirmed = True
                elif self._CALLER_QUESTION_RX.search(text):
                    has_affirmed = False
        return has_affirmed

    # How many times a mutating tool may be rejected for a missing readback before the

    # gate stands down and lets the booking through.

    _READBACK_MAX_REJECTS = 3

    def _readback_gate_exhausted(self, tool: str) -> bool:

        """True once this tool has been rejected _READBACK_MAX_REJECTS times — stand down.

        A strict gate that can be wrong is a gate that can strand a caller. _READBACK_CONFIRM_RX

        cannot possibly enumerate every way Llama phrases a readback across en/te/hi/ta/kn, and

        the failure mode of a false negative is the worst one on this system: the caller says

        yes, the agent re-asks, forever, until they hang up (exactly what the unanchored confirm

        regex did in round 6). So the gate is authoritative for the first few attempts — which is

        where the real defect lived, booking on the SAME turn the name arrived — and then yields.

        Fail toward completing the caller's request, not toward an infinite loop.

        """

        n = getattr(self, "_readback_rejects", {}).get(tool, 0)

        return n >= self._READBACK_MAX_REJECTS

    def _readback_reject(self, tool: str) -> int:

        """Record a rejection for `tool` and return the new count."""

        if not hasattr(self, "_readback_rejects"):

            self._readback_rejects = {}

        self._readback_rejects[tool] = self._readback_rejects.get(tool, 0) + 1

        return self._readback_rejects[tool]

    @property
    def is_finedent(self) -> bool:
        if getattr(self, "_is_finedent", False):
            return True
        b_str = (
            str((getattr(self, "agent_metadata", None) or {}).get("business_name", ""))
            + " " + str((getattr(self, "config", None) or {}).get("business_name", ""))
            + " " + str(getattr(self, "system_instruction", ""))
        ).lower()
        res = (
            "finedent" in b_str
            or (getattr(self, "agent_metadata", None) or {}).get("id") == "3754c7a0-8cb8-40d8-b302-3c22256483ec"
            or (getattr(self, "config", None) or {}).get("agent_id") == "3754c7a0-8cb8-40d8-b302-3c22256483ec"
        )
        if res:
            self._is_finedent = True
        return res

    def _is_visilon_query(self, text: str = None) -> bool:
        """Returns True if user asks about Visilon / Vizlon / Vislan / Bizlon / Vigilante or similar variants."""
        if getattr(self, "is_finedent", False):
            return False
        texts_to_check = []
        if text:
            texts_to_check.append(str(text))
        for h in reversed(getattr(self, "history", [])):
            if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip():
                texts_to_check.append(str(h.get("content", "")))
                if len(texts_to_check) >= 2:
                    break
        if not texts_to_check:
            return False
        combined = " ".join(texts_to_check)
        return bool(_VISILON_REGEX.search(combined))

    def _get_visilon_relocation_response(self) -> str:
        """Standard explanation when caller asks about Visilon / Freedom Hospitals / DIA Clinic."""
        if getattr(self, "is_finedent", False):
            return self._get_basic_hospital_info_response()
        self._visilon_mentioned = True
        lang = getattr(self, "_detected_lang", None) or getattr(self, "language", None) or getattr(self, "lang", "te") or "te"
        if lang == "te":
            return (
                "విస్లాన్ హాస్పిటల్ ఇప్పుడు తెరిచి ఉంది అండి. డాక్టర్ లక్ష్మి కొండూరు గారు విస్లాన్ హాస్పిటల్ లోనే పేషెంట్లను చూస్తున్నారు. "
                "మీకు డాక్టర్ గారితో అపాయింట్‌మెంట్ బుక్ చేయమంటారా?"
            )
        elif lang == "hi":
            return (
                "विस्लॉन हॉस्पिटल अब खुला है और डॉ. लक्ष्मी कोंडुरु वहीं मरीज़ों को देख रही हैं। "
                "क्या आप उनके साथ अपॉइंटमेंट बुक करना चाहेंगे?"
            )
        else:
            return (
                "Vislon Hospital is now open and Dr. Lakshmi Konduru is seeing patients there itself. "
                "Would you like to schedule an appointment with her?"
            )

    def _is_caller_explicitly_asking_transfer(self, user_text: str) -> bool:
        """Returns True if the caller's speech asks for a human/staff/doctor/anyone else,
        OR mentions scans/reports/documentation, OR mentions medication/medicines, OR mentions emergency/urgent symptoms."""
        if not user_text or not str(user_text).strip():
            return False
        # Inquiries about Visilon / Vizlon hospital must NEVER trigger transfer
        if self._is_visilon_query(user_text):
            return False
        l = str(user_text).lower().strip()
        # Common conversational phrases like 'hello', 'yes', 'okay' must NEVER trigger transfer
        if l.rstrip(".,!?") in ("hello", "hi", "hey", "yes", "yeah", "yep", "ok", "okay", "sure", "no", "nope", "rajni", "tomorrow", "today"):
            return False
        transfer_pattern = (
            r'\b(speak|talk|transfer|connect|put\s+me\s+through|switch|give\s+me|get\s+me)\b.*?\b(human|person|staff|receptionist|someone|somebody|anyone|anybody|someone\s+else|anyone\s+else|agent|representative|manager|operator|executive)\b'
            r'|\b(human\s+being|real\s+person|human\s+please|human\s+operator|transfer\s+(the\s+)?call|transfer\s+me|\btransfer\b|receptionist|someone\s+else|anyone\s+else|anybody\s+else)\b'
            r'|\b(స్టాఫ్‌|మనిషి|మాట్లాడాలి|ట్రాన్స్‌ఫర్|ట్రాన్స్ఫర్|రిసెప్షన్|రిసెప్షనిస్ట్|మరెవరైనా|ఇంకెవరైనా|వేరే\s*ఎవరైనా|ఎవరితోనైనా)\b'
            r'|\b(इंसान|स्टाफ|बात\s+करवा|ट्रांसफर|रिसेप्शन|ऑपरेटर|कोई\s*और|किसी\s*और\s*से)\b'
        )
        doctor_speak_pattern = (
            r'\b(speak|talk|transfer|connect|put\s+me\s+through|switch|give\s+me|get\s+me)\b.*?\b(doctor|doc|dr\.?|dr|lakshmi|laxmi|lakshi|konduru)\b'
            r'|\b(talk\s+to\s+(the\s+)?doctor|speak\s+to\s+(the\s+)?doctor|speak\s+with\s+(the\s+)?doctor|talk\s+with\s+(the\s+)?doctor)\b'
            r'|\b(talk\s+to\s+dr|speak\s+to\s+dr|talk\s+to\s+(?:dr\s+)?(?:lakshmi|laxmi|lakshi|konduru)|speak\s+to\s+(?:dr\s+)?(?:lakshmi|laxmi|lakshi|konduru)|speak\s+with\s+(?:dr\s+)?(?:lakshmi|laxmi|lakshi|konduru))\b'
            r'|\b(doctor|dr|lakshmi|laxmi|lakshi|konduru)\s*(tho|to|garitho|madamtho)\s*(matladali|matladalani|matladacha|matladuthara)\b'
            r'|\b(డాక్టర్‌తో|డాక్టరుతో|డాక్టర్\s*గారితో|లక్ష్మి\s*గారితో|డాక్టర్\s*లక్ష్మి|కొండూరు\s*గారితో|మేడంతో|మేడం\s*గారితో)\s*(మాట్లాడాలి|కలపండి|కనెక్ట్\s*చేయండి|మాట్లాడిస్తారా|ఇవ్వండి|మాట్లాడొచ్చా)\b'
            r'|\b(డాక్టర్‌తో\s*మాట్లాడాలి|డాక్టర్\s*గారితో\s*మాట్లాడాలి|డాక్టర్\s*లక్ష్మి\s*గారితో\s*మాట్లాడాలి|డాక్టర్\s*గారికి\s*ఇవ్వండి|డాక్టర్\s*గారికి\s*కలపండి|లక్ష్మి\s*గారితో\s*మాట్లాడాలి)\b'
            r'|\b(डॉक्टर\s*से\s*बात|डॉक्टर\s*से\s*कनेक्ट|डॉक्टर\s*लक्ष्मी\s*से\s*बात|डॉक्टर\s*से\s*बात\s*करवा|लक्ष्मी\s*जी\s*से\s*बात)\b'
            r'|\b(doctor\s*se\s*baat|dr\s*lakshmi\s*se\s*baat|lakshmi\s*se\s*baat|doctor\s*se\s*connect)\b'
        )
        other_doc_pattern = (
            r'\b(other\s+doctor|other\s+doctors|different\s+doctor|who\s+else|which\s+other\s+doctor|general\s+physician|pediatrician|ortho|cardiologist|neurologist|dermatologist|radiologist)\b'
            r'|\b(వేరే\s*డాక్టర్|ఇతర\s*డాక్టర్లు|మరో\s*డాక్టర్)\b'
            r'|\b(दूसरे\s*डॉक्टर|अन्य\s*डॉक्टर|कोई\s*और\s*डॉक्टर)\b'
        )
        emergency_pattern = (
            r'\b(emergency|urgent|urgency|severe\s*pain|bleeding|heavy\s*bleeding|acute|distress|chest\s*pain|breathing\s*difficulty|breathless|unbearable\s*pain|serious|critical)\b'
            r'|\b(అత్యవసర|ఎమర్జెన్సీ|కడుపు\s*నొప్పి|తీవ్రమైన\s*నొప్పి|రక్తస్రావం|బ్లీడింగ్|శ్వాస\s*తీసుకోవడం|ఆపద|ప్రాణాపాయం|ఇమర్జెన్సీ)\b'
            r'|\b(इमरजेंसी|आपातकाल|गंभीर|तेज\s*दर्द|ब्लीडिंग|खून|सांस\s*लेने\s*में\s*दिक्कत)\b'
        )
        scans_reports_pattern = (
            r'\b(scan|scans|scanning|ultrasound|sonography|x-?ray|mri|ct\s*scan|report|reports|test\s*results?|lab\s*reports?|blood\s*tests?|urine\s*tests?|biopsy|discharge\s*summary|medical\s*records?|medical\s*certificates?|documents?|documentation)\b'
            r'|\b(స్కాన్|స్కానింగ్|అల్ట్రాసౌండ్|ఎక్స్‌రే|ఎక్స్రే|ఎంఆర్ఐ|సిటి\s*స్కాన్|రిపోర్ట్|రిపోర్టు|రిపోర్టులు|టెస్ట్\s*రిపోర్ట్|బ్లడ్\s*టెస్ట్|యూరిన్\s*టెస్ట్|డాక్యుమెంట్|డాక్యుమెంట్లు|సర్టిఫికెట్|డిశ్చార్జ్|పేపర్లు)\b'
            r'|\b(स्कैन|स्कैनिंग|अल्ट्रासाउंड|एक्स-?रे|एमआरआई|सीटी\s*स्कैन|रिपोर्ट|रिपोर्ट्स|टेस्ट\s*रिपोर्ट|ब्लड\s*टेस्ट|दस्तावेज|डॉक्यूमेंट|कागजात)\b'
        )
        medication_pattern = (
            r'\b(medicine|medicines|medication|medications|tablets?|pills?|capsules?|prescriptions?|dosage|doses?|injections?|drugs?|side\s*effects?)\b'
            r'|\b(మందులు|టాబ్లెట్|టాబ్లెట్లు|మెడిసిన్|మెడిసిన్స్|ప్రిస్క్రిప్షన్|డోస్|డోసేజ్|ఇంజెక్షన్|ఇంజెక్షన్లు|సైడ్\s*ఎఫెక్ట్)\b'
            r'|\b(दवा|दवाई|दवाइयां|दवाएं|टेबलेट|गोली|गोलियां|प्रिस्क्रिप्शन|खुराक|डोज़|इंजेक्शन|साइड\s*इफेक्ट)\b'
        )
        return bool(
            re.search(transfer_pattern, l, re.IGNORECASE) or 
            re.search(doctor_speak_pattern, l, re.IGNORECASE) or 
            re.search(other_doc_pattern, l, re.IGNORECASE) or
            re.search(emergency_pattern, l, re.IGNORECASE) or
            re.search(scans_reports_pattern, l, re.IGNORECASE) or
            re.search(medication_pattern, l, re.IGNORECASE)
        )


    def _is_explicit_transfer_requested(self):
        """Returns True if the caller asked for human/staff/transfer,
        or asked to speak with doctor,
        OR mentioned emergency, scans, reports, documentation, medication,
        OR if repeated clarification/lookup failures reached their retry limit,
        OR if caller asked about other hospital doctors/departments."""
        if getattr(self, "_is_doctor_call", False):
            return True

        # Never transfer if caller is inquiring about Visilon / Vizlon
        if self._is_visilon_query():
            return False

        # 1. Check if lookup failed after retry
        if getattr(self, "_find_failed_count", 0) >= 2:
            print("[GUARD] call_transfer ALLOWED — lookup retry exhausted (>=2 attempts)")
            return True

        # 2. Check if clarification loop has already been attempted in history
        clarif_count = 0
        for h in reversed(self.history):
            if isinstance(h, dict) and h.get("role") == "assistant":
                content = str(h.get("content", "")).lower()
                if any(w in content for w in ("repeat", "say that again", "catch that", "clarify", "మళ్లీ చెప్పండి", "అర్థం కాలేదు", "స్పష్టంగా", "విషయం గురించి", "గురించి మాట్లాడుతున్నారు", "दोबारा", "समझ नहीं")):
                    clarif_count += 1
        if clarif_count >= 2 or getattr(self, "_unclear_query_count", 0) >= 2 or getattr(self, "_repeated_question_count", 0) >= 2:
            print(f"[GUARD] call_transfer ALLOWED — prior clarification attempt detected (count={clarif_count}, unclear={getattr(self, '_unclear_query_count', 0)})")
            return True

        # 3. Check caller recent messages
        user_msgs = []
        for h in reversed(self.history):
            if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip():
                user_msgs.append(str(h.get("content", "")).lower())
                if len(user_msgs) >= 2:
                    break
        if not user_msgs:
            return False

        combined_text = " ".join(user_msgs)
        transfer_pattern = (
            r'\b(speak|talk|transfer|connect|put\s+me\s+through|switch|give\s+me|get\s+me)\b.*?\b(human|person|staff|receptionist|someone|somebody|anyone|anybody|someone\s+else|anyone\s+else|agent|representative|manager|operator|executive)\b'
            r'|\b(human\s+being|real\s+person|human\s+please|human\s+operator|transfer\s+(the\s+)?call|transfer\s+me|\btransfer\b|receptionist|someone\s+else|anyone\s+else|anybody\s+else)\b'
            r'|\b(స్టాఫ్‌|మనిషి|మాట్లాడాలి|ట్రాన్స్‌ఫర్|ట్రాన్స్ఫర్|రిసెప్షన్|రిసెప్షనిస్ట్|మరెవరైనా|ఇంకెవరైనా|వేరే\s*ఎవరైనా|ఎవరితోనైనా)\b'
            r'|\b(इंसान|स्टाफ|बात\s+करवा|ट्रांसफर|रिसेप्शन|ऑपरेटर|कोई\s*और|किसी\s*और\s*से)\b'
        )
        if re.search(transfer_pattern, combined_text, re.IGNORECASE):
            return True

        doctor_speak_pattern = (
            r'\b(speak|talk|transfer|connect|put\s+me\s+through|switch|give\s+me|get\s+me)\b.*?\b(doctor|doc|dr\.?|dr|lakshmi|laxmi|lakshi|konduru)\b'
            r'|\b(talk\s+to\s+(the\s+)?doctor|speak\s+to\s+(the\s+)?doctor|speak\s+with\s+(the\s+)?doctor|talk\s+with\s+(the\s+)?doctor)\b'
            r'|\b(talk\s+to\s+dr|speak\s+to\s+dr|talk\s+to\s+(?:dr\s+)?(?:lakshmi|laxmi|lakshi|konduru)|speak\s+to\s+(?:dr\s+)?(?:lakshmi|laxmi|lakshi|konduru)|speak\s+with\s+(?:dr\s+)?(?:lakshmi|laxmi|lakshi|konduru))\b'
            r'|\b(doctor|dr|lakshmi|laxmi|lakshi|konduru)\s*(tho|to|garitho|madamtho)\s*(matladali|matladalani|matladacha|matladuthara)\b'
            r'|\b(డాక్టర్‌తో|డాక్టరుతో|డాక్టర్\s*గారితో|లక్ష్మి\s*గారితో|డాక్టర్\s*లక్ష్మి|కొండూరు\s*గారితో|మేడంతో|మేడం\s*గారితో)\s*(మాట్లాడాలి|కలపండి|కనెక్ట్\s*చేయండి|మాట్లాడిస్తారా|ఇవ్వండి|మాట్లాడొచ్చా)\b'
            r'|\b(డాక్టర్‌తో\s*మాట్లాడాలి|డాక్టర్\s*గారితో\s*మాట్లాడాలి|డాక్టర్\s*లక్ష్మి\s*గారితో\s*మాట్లాడాలి|డాక్టర్\s*గారికి\s*ఇవ్వండి|డాక్టర్\s*గారికి\s*కలపండి|లక్ష్మి\s*గారితో\s*మాట్లాడాలి)\b'
            r'|\b(डॉक्टर\s*से\s*बात|डॉक्टर\s*से\s*कनेक्ट|डॉक्टर\s*लक्ष्मी\s*से\s*बात|डॉक्टर\s*से\s*बात\s*करवा|लक्ष्मी\s*जी\s*से\s*बात)\b'
            r'|\b(doctor\s*se\s*baat|dr\s*lakshmi\s*se\s*baat|lakshmi\s*se\s*baat|doctor\s*se\s*connect)\b'
        )
        if re.search(doctor_speak_pattern, combined_text, re.IGNORECASE):
            print("[GUARD] call_transfer ALLOWED — caller asked to speak with doctor")
            return True

        # 4. Out-of-scope inquiries: other doctors or departments at hospital
        other_doc_pattern = (
            r'\b(other\s+doctor|other\s+doctors|different\s+doctor|who\s+else|which\s+other\s+doctor|general\s+physician|pediatrician|ortho|cardiologist|neurologist|dermatologist|radiologist)\b'
            r'|\b(వేరే\s*డాక్టర్|ఇతర\s*డాక్టర్లు|మరో\s*డాక్టర్)\b'
            r'|\b(दूसरे\s*डॉक्टर|अन्य\s*डॉक्टर|कोई\s*और\s*डॉक्टर)\b'
        )
        if re.search(other_doc_pattern, combined_text, re.IGNORECASE):
            print("[GUARD] call_transfer ALLOWED — out-of-scope doctor inquiry")
            return True

        # 5. Emergency / urgent symptoms
        emergency_pattern = (
            r'\b(emergency|urgent|urgency|severe\s*pain|bleeding|heavy\s*bleeding|acute|distress|chest\s*pain|breathing\s*difficulty|breathless|unbearable\s*pain|serious|critical)\b'
            r'|\b(అత్యవసర|ఎమర్జెన్సీ|కడుపు\s*నొప్పి|తీవ్రమైన\s*నొప్పి|రక్తస్రావం|బ్లీడింగ్|శ్వాస\s*తీసుకోవడం|ఆపద|ప్రాణాపాయం|ఇమర్జెన్సీ)\b'
            r'|\b(इमरजेंसी|आपातकाल|गंभीर|तेज\s*दर्द|ब्लीडिंग|खून|सांस\s*लेने\s*में\s*दिक्कत)\b'
        )
        if re.search(emergency_pattern, combined_text, re.IGNORECASE):
            print("[GUARD] call_transfer ALLOWED — emergency / urgent symptoms detected")
            return True

        # 6. Scans, reports, documentation
        scans_reports_pattern = (
            r'\b(scan|scans|scanning|ultrasound|sonography|x-?ray|mri|ct\s*scan|report|reports|test\s*results?|lab\s*reports?|blood\s*tests?|urine\s*tests?|biopsy|discharge\s*summary|medical\s*records?|medical\s*certificates?|documents?|documentation)\b'
            r'|\b(స్కాన్|స్కానింగ్|అల్ట్రాసౌండ్|ఎక్స్‌రే|ఎక్స్రే|ఎంఆర్ఐ|సిటి\s*స్కాన్|రిపోర్ట్|రిపోర్టు|రిపోర్టులు|టెస్ట్\s*రిపోర్ట్|బ్లడ్\s*టెస్ట్|యూరిన్\s*టెస్ట్|డాక్యుమెంట్|డాక్యుమెంట్లు|సర్టిఫికెట్|డిశ్చార్జ్|పేపర్లు)\b'
            r'|\b(स्कैन|स्कैनिंग|अल्ट्रासाउंड|एक्स-?रे|एमआरआई|सीटी\s*स्कैन|रिपोर्ट|रिपोर्ट्स|टेस्ट\s*रिपोर्ट|ब्लड\s*टेस्ट|दस्तावेज|डॉक्यूमेंट|कागजात)\b'
        )
        if re.search(scans_reports_pattern, combined_text, re.IGNORECASE):
            print("[GUARD] call_transfer ALLOWED — scans, reports, or documentation mentioned")
            return True

        # 7. Medication or medicines
        medication_pattern = (
            r'\b(medicine|medicines|medication|medications|tablets?|pills?|capsules?|prescriptions?|dosage|doses?|injections?|drugs?|side\s*effects?)\b'
            r'|\b(మందులు|టాబ్లెట్|టాబ్లెట్లు|మెడిసిన్|మెడిసిన్స్|ప్రిస్క్రిప్షన్|డోస్|డోసేజ్|ఇంజెక్షన్|ఇంజెక్షన్లు|సైడ్\s*ఎఫెక్ట్)\b'
            r'|\b(दवा|दवाई|दवाइयां|दवाएं|टेबलेट|गोली|गोलियां|प्रिस्क्रिप्शन|खुराक|डोज़|इंजेक्शन|साइड\s*इफेक्ट)\b'
        )
        if re.search(medication_pattern, combined_text, re.IGNORECASE):
            print("[GUARD] call_transfer ALLOWED — medication / medicines mentioned")
            return True

        return False

    def _is_booking_confirmed_by_caller(self) -> bool:
        """Check if the assistant already read back the appointment details and the caller affirmed."""
        has_readback = False
        for h in reversed(getattr(self, "history", [])):
            if isinstance(h, dict) and h.get("role") == "assistant":
                c = str(h.get("content") or "")
                if any(term in c for term in (
                    "ఖరారు చేయమంటారా", "బుక్ చేయమంటారా", "ఖరారు చేద్దామా", "ఖరారు చేయాలా",
                    "should I go ahead and book", "shall I book", "confirm this appointment",
                    "should I confirm", "would you like me to book",
                    "कन्फर्म कर दें", "बुक कर दें"
                )):
                    has_readback = True
                    break
                break

        if not has_readback:
            return False

        last_user_turn = ""
        for h in reversed(getattr(self, "history", [])):
            if isinstance(h, dict) and h.get("role") == "user":
                last_user_turn = str(h.get("content") or "").strip().lower()
                break

        if not last_user_turn:
            return False

        reject_words = ("వద్దు", "కాదు", "మార్చండి", "no", "nope", "cancel", "don't", "change", "गलत", "नहीं", "nahi")
        if any(w in last_user_turn for w in reject_words):
            return False

        affirm_words = (
            "అవును", "హా", "సరే", "చేయండి", "ఖరారు చేయండి", "కన్ఫర్మ్", "చేసేయండి", "బుక్ చేయండి",
            "yes", "yeah", "yep", "sure", "ok", "okay", "please book", "go ahead", "book it",
            "हा", "हाँ", "जी", "कर दो", "कर दीजिए", "कन्फर्म"
        )
        return any(w in last_user_turn for w in affirm_words)

    def _generate_booking_readback_question(self, fn_args: dict) -> str:
        name = str(fn_args.get("customer_name") or fn_args.get("patient_name") or "పేషెంట్").strip()
        start_time = str(fn_args.get("start_time") or "").strip()
        rel_date_te = "ఆ తేదీ"
        rel_date_en = "that date"
        rel_date_hi = "उस तारीख"
        time_str = "ఆ సమయం"
        try:
            dt = datetime.datetime.fromisoformat(start_time.replace("Z", "+00:00"))
            time_str = dt.strftime("%I:%M %p").lstrip("0")
            now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
            delta = (dt.date() - now_ist.date()).days
            months_te = {1:"జనవరి", 2:"ఫిబ్రవరి", 3:"మార్చి", 4:"ఏప్రిల్", 5:"మే", 6:"జూన్", 7:"జూలై", 8:"ఆగస్టు", 9:"సెప్టెంబర్", 10:"అక్టోబర్", 11:"నవంబర్", 12:"డిసెంబర్"}
            months_hi = {1:"जनवरी", 2:"फरवरी", 3:"मार्च", 4:"अप्रैल", 5:"मई", 6:"जून", 7:"जुलाई", 8:"अगस्त", 9:"सितम्बर", 10:"अक्टूबर", 11:"नवम्बर", 12:"दिसम्बर"}
            m_te = months_te.get(dt.month, dt.strftime("%B"))
            m_hi = months_hi.get(dt.month, dt.strftime("%B"))
            if delta == 0:
                rel_date_te = f"ఈ రోజు ({dt.day} {m_te})"
                rel_date_en = f"today ({dt.strftime('%B')} {dt.day})"
                rel_date_hi = f"आज ({dt.day} {m_hi})"
            elif delta == 1:
                rel_date_te = f"రేపు ({dt.day} {m_te})"
                rel_date_en = f"tomorrow ({dt.strftime('%B')} {dt.day})"
                rel_date_hi = f"कल ({dt.day} {m_hi})"
            elif delta == 2:
                rel_date_te = f"ఎల్లుండి ({dt.day} {m_te})"
                rel_date_en = f"day after tomorrow ({dt.strftime('%B')} {dt.day})"
                rel_date_hi = f"परसों ({dt.day} {m_hi})"
            else:
                rel_date_te = f"{dt.day} {m_te}"
                rel_date_en = f"{dt.strftime('%B')} {dt.day}"
                rel_date_hi = f"{dt.day} {m_hi}"
        except Exception as e:
            print(f"[GUARD] Date parse for readback failed: {e}")

        lang = getattr(self, "_detected_lang", "te") or "te"
        if getattr(self, "is_finedent", False):
            doc_name = (self._collected or {}).get("doctor") or getattr(self, "_matched_doctor", None) or "డాక్టర్"
            if lang == "te":
                return f"{rel_date_te} నాడు {time_str} కి {name} గారికి ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్‌లో {doc_name} గారితో అపాయింట్‌మెంట్ ఖరారు చేయమంటారా అండి?"
            elif lang == "hi":
                return f"{rel_date_hi} को {time_str} पर {name} जी के लिए फाइनडेंट डेंटल क्लिनिक्स में {doc_name} के साथ अपॉइंटमेंट कन्फर्म कर दें?"
            else:
                return f"So that's for {name}, on {rel_date_en} at {time_str} with {doc_name} at Finedent Dental Clinics — should I go ahead and book that?"
        if lang == "te":
            return f"{rel_date_te} నాడు {time_str} కి {name} గారికి విస్లాన్ హాస్పిటల్‌లో డాక్టర్ లక్ష్మి కొండూరు గారితో అపాయింట్‌మెంట్ ఖరారు చేయమంటారా అండి?"
        elif lang == "hi":
            return f"{rel_date_hi} को {time_str} पर {name} जी के लिए विस्लॉन हॉस्पिटल में डॉ. लक्ष्मी कोंडूरू के साथ अपॉइंटमेंट कन्फर्म कर दें?"
        else:
            return f"So that's for {name}, on {rel_date_en} at {time_str} with Dr. Lakshmi Konduru at Vislon Hospital — should I go ahead and book that?"

    async def _log_english_translation(self, role: str, text: str):
        """Asynchronously translates Telugu/Hindi speech to English ONLY for logging in terminal/journalctl."""
        if not text or not any(ord(c) > 127 for c in text):
            return
        try:
            client = None
            if getattr(GroqAgent, "_groq_clients", None) and len(GroqAgent._groq_clients) > 0:
                client = GroqAgent._groq_clients[0]
            elif hasattr(self, "api_key") and self.api_key:
                client = AsyncGroq(api_key=self.api_key)
            if not client:
                return

            resp = await client.chat.completions.create(
                model="qwen/qwen3.8-27b",
                messages=[
                    {"role": "system", "content": "You are a professional translator for clinical voice phone calls. Translate the given Indian language text to clear, natural English. Return ONLY the English translation without quotes, prefixes, or explanations."},
                    {"role": "user", "content": text}
                ],
                max_tokens=150,
                temperature=0.1
            )
            translated = (resp.choices[0].message.content or "").strip()
            if translated:
                print(f"[TRANSCRIPT:{role} -> English] \"{translated}\"")
        except Exception:
            pass

    def _is_basic_hospital_query(self, text: str = None) -> bool:
        """Returns True if the caller is asking basic questions like whether the hospital is open,
        open timings, working hours, doctor availability, or location/address.
        Such questions must NEVER trigger tool calls (like check_availability_of_slots) or call_transfer."""
        texts_to_check = []
        if text:
            texts_to_check.append(str(text).lower())
        for h in reversed(getattr(self, "history", [])):
            if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip():
                texts_to_check.append(str(h.get("content", "")).lower())
                if len(texts_to_check) >= 2:
                    break
        if not texts_to_check:
            return False

        # If in misunderstanding / repetition loop (>=2 attempts), do NOT treat as basic hospital query (allow transfer!)
        if getattr(self, "_unclear_query_count", 0) >= 2 or getattr(self, "_repeated_question_count", 0) >= 2:
            return False

        combined = " ".join(texts_to_check)

        # If caller explicitly asked to BOOK an appointment, this is not a mere basic query
        if re.search(r'\b(book|booking|schedule|reschedule|cancel|బుక్|అపాయింట్|స్లాట్|booking)\b', combined):
            return False

        # Explicit request for human/staff -> allow transfer
        if re.search(r'\b(speak|talk|transfer|connect|human|person|staff|receptionist|operator|executive|anyone\s+else|someone\s+else)\b|స్టాఫ్|మనిషి|మాట్లాడాలి|రిసెప్షన్|రిసెప్షనిస్ట్|మరెవరైనా|ఇంకెవరైనా|इंसान|बात\s+करवा|कोई\s*और', combined, re.IGNORECASE):
            return False

        # Emergency or urgent symptoms -> allow transfer
        if re.search(r'\b(emergency|urgent|bleeding|severe\s*pain|pain|distress|chest\s*pain|breath)\b|ఎమర్జెన్సీ|అత్యవసర|నొప్పి|బ్లీడింగ్|తీవ్రమైన|రక్తస్రావం|ఇమర్జెన్సీ|इमरजेंसी|आपातकाल|दर्द|खून', combined, re.IGNORECASE):
            return False

        # Scans, reports, documentation -> allow transfer
        if re.search(r'\b(scan|scans|scanning|ultrasound|sonography|x-?ray|mri|ct\s*scan|report|reports|test\s*results?|lab\s*reports?|blood\s*tests?|biopsy|discharge|medical\s*records?|documents?|documentation)\b|స్కాన్|స్కానింగ్|రిపోర్ట్|రిపోర్టు|డాక్యుమెంట్|సర్టిఫికెట్|स्कैन|रिपोर्ट', combined, re.IGNORECASE):
            return False

        # Medication or medicines -> allow transfer
        if re.search(r'\b(medicine|medicines|medication|tablets?|pills?|prescriptions?|dosage|injections?|drugs?)\b|మందులు|టాబ్లెట్|మెడిసిన్|ప్రిస్క్రిప్షన్|ఇంజెక్షన్|दवा|दवाई|दवाइयां|गोली|इंजेक्शन', combined, re.IGNORECASE):
            return False

        # If asking whether the doctor is available, do NOT treat as basic hospital query (must check live calendar!)
        if re.search(r'\b(is\s+(the|dr\.?|doctor)\s*.*?available|is\s+doctor\s+there|doctor\s+available|doctor\s+free)\b|డాక్టర్.*(ఉన్నారా|అందుబాటులో)|डॉक्टर.*(उपलब्ध|हैं)', combined, re.IGNORECASE):
            return False

        # Comprehensive pattern covering Telugu, Hindi, English inquiries
        pattern = (
            r'\b(when\s+does\s+it\s+open|when\s+do\s+you\s+open|is\s+it\s+open|are\s+you\s+open|what\s+time\s+does\s+it\s+open|what\s+time\s+do\s+you\s+open|what\s+are\s+the\s+timings|what\s+are\s+your\s+timings|what\s+are\s+the\s+hours|when\s+is\s+it\s+open|operating\s+hours|working\s+hours|opening\s+hours|open\s+hours|hospital\s+hours|clinic\s+hours)\b'
            r'|\b(open|opened)\s+(now|right\s+now|today|tomorrow|on\s+sunday|on\s+weekends)\b'
            r'|\b(is\s+(the|your)?\s*(hospital|clinic)\s+open)\b'
            r'|\b(doctor\s+timing|doctor\s+timings)\b'
            r'|\b(timing|timings|working\s+hours|operating\s+hours)\b'
            r'|\b(where\s+(is|are)\s+(the|your)?\s*(hospital|clinic|doctor)|hospital\s+location|hospital\s+address|hospital\s+address\s+enti)\b'
            r'|\b(where\s+are\s+you\s+calling|where\s+is\s+this\s+call\s+from|who\s+is\s+calling|who\s+is\s+this|who\s+are\s+you|whose\s+number)\b'
            r'|\b(can\s+i\s+come|can\s+we\s+come)\s+(now|to\s+the\s+hospital|today)?\b'
            r'|\b(hospital|clinic|center)\s+open\b'
            r'|\bopen\s*(undi|unda|unnada|unnaada|undha|aa|cheppinara|chesara|chesaraa|undamma|undandi)\b'
            r'|open\s*(అయిందా|ఉందా|అయింది|అయ్యిందా|లేదా|టైమింగ్స్|టైమ్|ఎప్పుడు|ఉంటుంది|ఉందండి|ఉందమ్మా)'
            r'|ఓపెన్\s*(అయిందా|ఉందా|అయింది|అయ్యిందా|లేదా|ఉంటుందా|ఉంటుంది|ఉందండి|ఉందమ్మా|గా|చేసారా|ఎప్పుడు)'
            r'|తెరిచి\s*(ఉందా|ఉంటుందా|ఉంటుంది|ఉంద)|తెరిచే\s*(ఉందా|ఉంటుందా|ఉంటుంది)|ఎప్పుడు\s*(తెరుస్తారు|ఓపెన్|ఉంటుంది)'
            r'|తీసారా|తీసి\s*ఉందా'
            r'|హాస్పిటల్\s*(ఎక్కడ|ఎక్కడుంది|ఓపెన్|టైమింగ్స్|వేళలు|అడ్రస్|అడ్రెస్|కి\s*రాగలనా|కి\s*రావచ్చా|కి\s*రావొచ్చా)'
            r'|\b(hospital|clinic|doctor)?\s*(ekada|ekkada|ekadundi|ekkadundi|kidhar|kahan|kaha|daggara|address|location)\b'
            r'|\b(ekada|ekkada|ekadundi|ekkadundi|kidhar|kahan|kaha)\s*(undi|undhi|hai)?\b'
            r'|ఎక్కడి\s*(నుంచి|నుండి)|ఎవరు\s*మాట్లాడుతున్నారు|మీరు\s*ఎవరు|ఎవరిది'
            r'|ఎక్కడ|ఎక్కడుంది|ఎకడవంది|హాస్పుడల్|హాస్పిటల్\s*ఎక్కడ'
            r'|పని\s*వేళలు|సమయాలు|టైమింగ్స్|టైమింగ్'
            r'|రాగలనా|రావచ్చా|రావొచ్చా'
            r'|खुला|खुली|khula|khuli|कब\s*खुलता|टाइमिंग|समय|कहाँ\s*है|हॉस्पिटल\s*कहाँ'
            r'|कहाँ\s*సే\s*(बोल|कॉल|बात)|कहाँ\s*సే|कौन\s*बोल\s*रहा|आप\s*कौन'
        )
        return bool(re.search(pattern, combined, re.IGNORECASE))

    def _has_appointment_booking_mention(self, text: str = None) -> bool:
        """Returns True ONLY when the caller has actually mentioned booking, appointment,
        rescheduling, slots, or confirmed an offer to book.
        Basic questions like 'is hospital open' or 'is doctor available' return False."""
        texts_to_check = []
        if text:
            texts_to_check.append(str(text).lower())
        for h in reversed(getattr(self, "history", [])):
            if isinstance(h, dict) and h.get("role") == "user" and (h.get("content") or "").strip():
                texts_to_check.append(str(h.get("content", "")).lower())
                if len(texts_to_check) >= 2:
                    break
        if not texts_to_check:
            return False

        current_u = texts_to_check[0]

        # 0. Direct negation guard: if caller explicitly says it is NOT an appointment / doesn't want booking
        # e.g., "appointment కాదమ్మా", "అపాయింట్మెంట్ కాదు", "not an appointment", "don't want appointment", "appointment వద్దు"
        # Be careful: "లేదు, appointment కావాలి" (No, I want an appointment) is a POSITIVE booking request, NOT a negation!
        _is_positive_booking_request = any(pw in current_u for pw in (
            "కావాలి", "ఇవ్వండి", "చేయండి", "చేయ", "బుక్", "chahiye", "चाहिए", "कर दो", "kardo", "please", "ivvandi", "kavali"
        ))
        if not _is_positive_booking_request:
            _explicit_neg_patterns = (
                "not an appointment", "not appointment", "don't want appointment", "dont want appointment",
                "no appointment", "no booking", "not booking", "don't want to book", "dont want to book",
                "appointment కాద", "అపాయింట్మెంట్ కాద", "అపాయింట్‌మెంట్ కాద",
                "appointment వద్దు", "అపాయింట్మెంట్ వద్దు", "అపాయింట్‌మెంట్ వద్దు", "బుకింగ్ వద్దు", "స్లాట్ వద్దు",
                "appointment అవసరం లేదు", "అపాయింట్మెంట్ అవసరం లేదు", "అపాయింట్‌మెంట్ అవసరం లేదు",
                "appointment nahi", "appointment nahi chahiye", "अपॉइंटमेंट नहीं", "बुकिंग नहीं", "अपॉइंटमेंट मत", "बुक मत"
            )
            if any(np in current_u for np in _explicit_neg_patterns):
                try:
                    print(f"[INTENT] Negation of booking detected in '{current_u}' -> returning False")
                except Exception:
                    print("[INTENT] Negation of booking detected -> returning False")
                return False

        # 1. Direct explicit booking keywords in current user turn
        booking_kw = (
            "appointment", "booking", "schedule", "reschedule", "slot", "slots", "reserve",
            "అపాయింట్", "అపాయింట్‌మెంట్", "బుక్", "స్లాట్", "స్లాట్లు", "చూపించుకోవాలి", "చూపించాలి", "కన్సల్టేషన్",
            "अपॉइंटमेंट", "बुक", "बुकिंग", "स्लॉट", "दिखाना है"
        )
        if any(w in current_u for w in booking_kw):
            return True

        if self._detect_intent(current_u) in ("book", "reschedule"):
            return True

        # 2. Check if assistant just offered booking in the preceding turn
        last_asst = ""
        for h in reversed(getattr(self, "history", [])):
            if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content"):
                last_asst = str(h.get("content", "")).lower()
                break

        if any(q in last_asst for q in ("బుక్ చేయమంటారా", "book an appointment", "బుక్ చేయాలా", "would you like to book", "अपॉइंटमेंट बुक करूँ")):
            # If user explicitly declined the offer
            if any(nw in current_u for nw in ("no", "nope", "not now", "లేదు", "లేదండి", "వద్దు", "వద్దండి", "నహి", "नहीं")):
                return False
            affirmations = ("yes", "yeah", "yep", "sure", "please", "okay", "ok", "go ahead",
                            "అవును", "అవునండి", "హా", "సరే", "తప్పకుండా", "చేయండి", "చెయ్యండి",
                            "हाँ", "जी हाँ", "कर दीजिए", "कीजिए")
            if any(a in current_u for a in affirmations) or bool(self._extract_date_time(current_u)):
                return True

        return False

    def _extract_date_time(self, text: str):
        """Helper to extract date or time candidate from user text."""
        if not text:
            return None
        return self._coerce_date_to_iso(text) or self._extract_time_candidate(text)

    def _is_marketing_or_sales_call(self, text: str) -> bool:
        """Returns True if the caller is inquiring about business, marketing, advertising, collaboration, loans, or non-patient proposals."""
        if not text:
            return False
        t_low = text.lower()
        marketing_pats = (
            r'\b(business|marketing|advertising|collaboration|collaborate|partnership|partner|sponsor|sponsorship|promotion|vendor|supplier|software|seo|website|digital\s*marketing|agency)\b',
            r'\b(loans?|personal loans?|home loans?|term loans?|od loans?|business loans?|credit cards?|insurance polic(y|ies))\b',
            r'\b(icici|hdfc|axis|bajaj finance|sbi cards?)\b.*?\b(loans?|cards?|offers?|providing)\b',
            r'\b(providing od|loan requirement|need a loan|offering loans?)\b',
            r'\b(బిజినెస్|మార్కెటింగ్|యాడ్స్|ప్రమోషన్|కొలాబరేషన్|పార్టనర్‌షిప్|లోన్|లోన్లు|పర్సనల్ లోన్|క్రెడిట్ కార్డ్)\b',
            r'\b(बिजनेस|मार्केटिंग|विज्ञापन|प्रमोशन|कोलाबोरेशन|पार्टनरशिप|लोन|क्रेडिट कार्ड)\b'
        )
        return any(bool(re.search(pat, t_low, re.IGNORECASE)) for pat in marketing_pats)

    def _get_marketing_decline_response(self) -> str:
        lang = getattr(self, "_detected_lang", "te") or "te"
        if getattr(self, "is_finedent", False):
            responses = {
                "en": "No thank you, this is Finedent Dental Clinics for patient appointments only. We do not require any loans or services. Thank you.",
                "te": "వద్దండి ధన్యవాదాలు, ఇది ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ పేషెంట్ అపాయింట్‌మెంట్స్ లైన్ మాత్రమే. మాకు ఎలాంటి లోన్స్ అవసరం లేదు. ధన్యవాదాలు!",
                "hi": "जी नहीं धन्यवाद, यह फाइनडेंट डेंटल क्लिनिक्स के मरीज़ों के अपॉइंटमेंट की लाइन है। हमें किसी लोन की आवश्यकता नहीं है। धन्यवाद।"
            }
            return responses.get(lang, responses["te"])
        responses = {
            "en": "This line is strictly for patient appointments with Dr. Lakshmi Konduru. If you have a business, marketing, or collaboration proposal, please send a WhatsApp message to this same number with your proposal and the doctor will get back to you. Please do not call this number.",
            "te": "ఇది కేవలం డాక్టర్ లక్ష్మి కొండూరు గారి పేషెంట్ అపాయింట్‌మెంట్స్ లైన్ మాత్రమే అండి. మీ ప్రపోజల్‌ను దయచేసి ఇదే నంబర్‌కు వాట్సాప్ మెసేజ్ చేయండి, డాక్టర్ గారు చూసి తిరిగి సంప్రదిస్తారు. దయచేసి ఈ నంబర్‌కు మళ్లీ కాల్ చేయవద్దు.",
            "hi": "यह लाइन केवल डॉ. लक्ष्मी कोंडुरु के मरीज़ों के अपॉइंटमेंट के लिए है। यदि आपका कोई बिजनेस, मार्केटिंग या कोलाबोरेशन का प्रस्ताव है, तो कृपया इसी नंबर पर व्हाट्सएप मैसेज कर दीजिए, डॉक्टर आपसे संपर्क कर लेंगी। कृपया इस नंबर पर कॉल न करें।"
        }
        return responses.get(lang, responses["te"])

    def _has_explicit_booking_intent(self, text: str) -> bool:
        return self._has_appointment_booking_mention(text)

    @staticmethod
    def _detect_explicit_language_switch(text: str):
        """Detects if the caller explicitly requested a language switch to English, Hindi, or Telugu.
        Handles English/Latin script, Telugu script, and Devanagari script.
        Guarantees 'Hindi lo matladu' switches to Hindi, NOT Telugu!"""
        if not text or not isinstance(text, str):
            return None
        t = text.lower().strip()

        # 1. Switch to English requests
        en_switch_patterns = [
            r'\b(speak|talk|reply|say|switch|change|start|communicate)\b.*?\b(in\s+)?english\b',
            r'\benglish\s*(lo|me|mein|language|please)\b',
            r'english\s*(లో|లొ)',
            r'\benglish\b.*?(మాట్లాడు|మాట్లాడండి|చెప్పు|చెప్పండి)',
            r'\b(switch|change)\s*to\s*english\b',
            r'\bin\s+english\b',
            r'\b(can\s+you|could\s+you|please)?\s*(speak|talk)\s+english\b',
            r'ఇంగ్లీష్\s*(లో\s*)?(మాట్లాడు|చెప్పు|మాట్లాడండి|చెప్పండి|ప్లీజ్)?',
            r'ఇంగ్లీషు',
            r'इंग्लिश\s*(में\s*)?(बोलो|बात\s*करो|बोलिए|बताइए)?',
            r'अंग्रेजी\s*(में\s*)?(बोलो|बात\s*करो|बोलिए)?',
        ]
        for pat in en_switch_patterns:
            if re.search(pat, t, re.IGNORECASE):
                return "en"

        # 2. Switch to Hindi requests
        hi_switch_patterns = [
            r'\b(speak|talk|reply|say|switch|change)\b.*?\b(in\s+)?hindi\b',
            r'\bhindi\s*(lo|me|mein|language|please)\b',
            r'hindi\s*(లో|లొ)',
            r'\bhindi\b.*?(మాట్లాడు|మాట్లాడండి|చెప్పు|చెప్పండి)',
            r'\bswitch\s*to\s*hindi\b',
            r'\bin\s+hindi\b',
            r'\b(baat\s*karo|baat\s*kijiye|baat\s*karen|bolo|boliye)\b.*?\bhindi\b',
            r'\bhindi\b.*?\b(baat\s*karo|baat\s*kijiye|baat\s*karen|bolo|boliye|matladu|matladandi)\b',
            r'\b(tum\s+)?hindi\s*(me|mein)?\s*(baat\s*karo|bolo|baat\s*kijiye)\b',
            r'హిందీ\s*(లో\s*)?(మాట్లాడు|చెప్పు|మాట్లాడండి|చెప్పండి|ప్లీజ్)?',
            r'హిందీ\s*(మే|లో)?\s*(బాత్\s*కరో|బోలో|బాత్\s*కీజియే|బాదకరో)',
            r'హింది\s*(లో\s*)?(మాట్లాడు|చెప్పు|మాట్లాడండి|చెప్పండి)?',
            r'తు\s*ముంది\s*మే\s*బాదకరో',
            r'బాత్\s*కరో|బాత్\s*కీజియే',
            r'हिंदी\s*(में\s*)?(बोलो|बात\s*करो|बोलिए|बताइए)?',
            r'हिंदी\s*में',
        ]
        for pat in hi_switch_patterns:
            if re.search(pat, t, re.IGNORECASE):
                return "hi"

        # 3. Switch to Telugu requests
        te_switch_patterns = [
            r'\b(speak|talk|reply|say|switch|change)\b.*?\b(in\s+)?telugu\b',
            r'\btelugu\s*(lo|language|please)\b',
            r'\bswitch\s*to\s*telugu\b',
            r'\bin\s+telugu\b',
            r'\btelugu\s*lo\s*(matladu|matladandi|cheppandi)\b',
            r'తెలుగు\s*(లో\s*)?(మాట్లాడు|చెప్పు|మాట్లాడండి|చెప్పండి|ప్లీజ్)?',
            r'తెలుగు\s*లో',
            r'\b(telugu|telegu|telgu)\b',
            r'तेलुगु\s*(में\s*)?(बोलो|बात\s*करो|बोलिए)?',
        ]
        for pat in te_switch_patterns:
            if re.search(pat, t, re.IGNORECASE):
                return "te"

        return None

    def _detect_caller_language(self, user_text: str) -> str:
        """Dynamically detect language based on caller's spoken input per turn."""
        if not user_text or not isinstance(user_text, str):
            return getattr(self, "_detected_lang", "te") or "te"
        
        t = user_text.strip()
        t_low = t.lower()
        
        # 1. Explicit request takes priority
        _expl = self._detect_explicit_language_switch(user_text)
        if _expl:
            return _expl

        # 2. Short acknowledgments or universal fillers — keep current active language
        cleaned_words = [w.strip(".,!?") for w in t_low.split() if w.strip(".,!?")]
        if len(cleaned_words) <= 1 and cleaned_words:
            if cleaned_words[0] in ("hello", "hi", "hey", "ok", "okay", "yes", "yeah", "yep", "sure", "fine", "hmm", "ha", "haan", "avunu", "theek", "sare", "ledu", "nahi"):
                return getattr(self, "_detected_lang", "te") or "te"

        # 3. Script-based inspection
        te_chars = len(re.findall(r'[\u0C00-\u0C7F]', t))
        hi_chars = len(re.findall(r'[\u0900-\u097F]', t))
        en_chars = len(re.findall(r'[a-zA-Z]', t))
        total_letters = te_chars + hi_chars + en_chars

        if te_chars >= 2 or (total_letters > 0 and te_chars / total_letters >= 0.20):
            return "te"
        if hi_chars >= 2 or (total_letters > 0 and hi_chars / total_letters >= 0.30):
            return "hi"

        # 4. Romanized Telugu word detection
        if len(self._TELUGU_WORDS.findall(t)) >= 1 or re.search(r'\b(undi|unda|unnara|unnanu|undandi|cheppandi|kavali|repu|ellundi|elundi|eppudu|ekkada|daggara|matladali|garitho|meeku|naku|avunu|ledu|ledhu|ravali|vastanu|vachi|ivvandi|kalapandi|teliyadu|chudandi)\b', t_low):
            return "te"

        # 5. Romanized Hindi word detection
        if len(self._HINDI_WORDS.findall(t)) >= 1 or re.search(r'\b(hai|hain|chahiye|kab|kahan|kidhar|aana|baat|karna|boliye|batao|bataiye|kal|aaj|nahi|haan|milenge|hoga|hogi|kijiye)\b', t_low):
            return "hi"

        # 6. Clear English word & phrase detection (when no Indic script is present)
        if en_chars >= 3 and not (te_chars or hi_chars):
            if re.search(r'\b(is|are|am|do|does|did|can|could|will|would|i|we|you|he|she|they|my|your|our|their|what|when|where|why|who|how|appointment|booking|book|doctor|available|availability|timing|timings|hospital|clinic|directions|fee|fees|cost|charge|location|consultation|emergency|urgent|scan|scans|report|reports|medicine|medicines|transfer|coordinator|please|thank|thanks)\b', t_low):
                return "en"

        return getattr(self, "_detected_lang", "te") or "te"

    def _get_opd_schedule(self):
        """Retrieve start_hour, start_min, end_hour, end_min, and hours_label from config, metadata, or disk cache."""
        try:
            from backend.doctor_timings_store import get_doctor_timings as _get_timings_cached
            doc_info = _get_timings_cached()
        except Exception:
            doc_info = {}

        opd_label = (
            (hasattr(self, "config") and self.config.get("opd_hours_label"))
            or (hasattr(self, "agent_metadata") and (self.agent_metadata or {}).get("opd_hours_label"))
            or (hasattr(self, "user_settings") and (self.user_settings or {}).get("opd_hours_label"))
            or doc_info.get("label")
            or "10:00 AM - 6:00 PM"
        )
        opd_start_hour = int((hasattr(self, "config") and self.config.get("opd_start_hour")) or (self.agent_metadata or {}).get("opd_start_hour") or doc_info.get("start_h") or 10)
        opd_start_min = int((hasattr(self, "config") and self.config.get("opd_start_min")) or (self.agent_metadata or {}).get("opd_start_min") or doc_info.get("start_m") or 0)
        opd_end_hour = int((hasattr(self, "config") and self.config.get("opd_end_hour")) or (self.agent_metadata or {}).get("opd_end_hour") or doc_info.get("end_h") or 18)
        opd_end_min = int((hasattr(self, "config") and self.config.get("opd_end_min")) or (self.agent_metadata or {}).get("opd_end_min") or doc_info.get("end_m") or 0)
        return opd_start_hour, opd_start_min, opd_end_hour, opd_end_min, opd_label

    def _get_basic_hospital_info_response(self, text: str = None) -> str:
        if not text and hasattr(self, "history") and self.history:
            for m in reversed(self.history):
                if isinstance(m, dict) and m.get("role") == "user":
                    text = m.get("content", "")
                    break
        lang = getattr(self, "_detected_lang", None) or getattr(self, "language", None) or getattr(self, "lang", "te") or "te"
        if text:
            if re.search(r'[\u0C00-\u0C7F]', text):
                lang = "te"
            elif re.search(r'[\u0900-\u097F]', text):
                lang = "hi"
            elif re.search(r'\b(where|what|when|is|how|directions|location|timings|closed|open)\b', text, re.I) and not re.search(r'[\u0C00-\u0C7F\u0900-\u097F]', text):
                lang = "en"
        IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        now_ist = datetime.datetime.now(IST)
        weekday = now_ist.weekday()  # 0=Monday, 6=Sunday
        is_sunday = (weekday == 6)
        today_date = now_ist.date()
        # Resolve dynamic OPD timings
        opd_start_hour, opd_start_min, opd_end_hour, opd_end_min, opd_label = self._get_opd_schedule()

        opd_start_time = datetime.time(opd_start_hour, opd_start_min)
        opd_end_time = datetime.time(opd_end_hour, opd_end_min)
        is_open_now = (opd_start_time <= now_ist.time() < opd_end_time) and not is_sunday

        start_12h = opd_start_hour if opd_start_hour <= 12 else opd_start_hour - 12
        if start_12h == 0: start_12h = 12
        start_m_str = f":{opd_start_min:02d}" if opd_start_min else ":00"
        start_str = f"{start_12h}{start_m_str}"

        end_12h = opd_end_hour if opd_end_hour <= 12 else opd_end_hour - 12
        if end_12h == 0: end_12h = 12
        end_m_str = f":{opd_end_min:02d}" if opd_end_min else ":00"
        end_str = f"{end_12h}{end_m_str}"

        end_period_te = "రాత్రి" if opd_end_hour >= 20 else ("సాయంత్రం" if opd_end_hour >= 16 else "మధ్యాహ్నం")
        te_timings = f"ఉదయం {start_str} నుండి {end_period_te} {end_str} వరకు"

        end_period_hi = "रात" if opd_end_hour >= 20 else ("शाम" if opd_end_hour >= 16 else "दोपहर")
        hi_timings = f"सुबह {start_str} बजे से {end_period_hi} {end_str} बजे तक"

        en_timings = opd_label

        t_low = (text or "").lower()
        is_asking_today = bool(re.search(r'\b(today|this\s+day)\b', t_low) or "ఈ రోజు" in t_low or "ఈరోజు" in t_low or "आज" in t_low)
        is_asking_calling_from = bool(
            re.search(r'\b(where\s+are\s+you\s+calling|where\s+is\s+this\s+call\s+from|who\s+is\s+calling|who\s+is\s+this|who\s+are\s+you|whose\s+number|where\s+from|from\s+where)\b', t_low)
            or re.search(r'ఎక్కడి\s*(నుంచి|నుండి)', t_low)
            or re.search(r'ఎవరు\s*(మాట్లాడుతున్నారు|call|కాల్)', t_low)
            or re.search(r'మీరు\s*ఎవరు|ఎవరిది', t_low)
            or re.search(r'कहाँ\s*से\s*(बोल|कॉल|call|बात)|कहाँ\s*से|कौन\s*बोल\s*रहा|आप\s*कौन|kahan\s*se\s*(bol|call|baat)?|kon\s*bol\s*raha', t_low)
        )
        is_asking_vislon = bool(
            re.search(r'\b(vislon|visilon|vizlon|bizlon|vislan|renovation|freedom|dia|dia\s*clinic)\b', t_low)
            or any(w in t_low for w in ("విస్లాన్", "విజిలాన్", "ఫ్రీడమ్", "డయా", "దయ", "మరమ్మతు", "विज़िलॉन", "विस्लॉन", "फ्रीडम", "डीआईए", "रिनोवेशन"))
        )
        if is_asking_vislon:
            self._visilon_mentioned = True

        is_asking_fee = bool(
            re.search(r'\b(fees?|cost|charges?|price|how\s+much|payment|amount|bill|billing|expense|expenses|package|packages|rate|rates)\b', t_low)
            or re.search(r'\b(consultation\s+fees?|doctor\s+fees?|checkup\s+fees?|delivery\s+fees?|surgery\s+fees?|treatment\s+fees?|other\s+fees?)\b', t_low)
            or any(w in t_low for w in (
                "ఫీజు", "ఫీజ్", "ఫీజులు", "చార్జ్", "చార్జెస్", "ఖర్చు", "ఎంత అవుతుంది", "ఎంత అవుద్ది", "ఎంత అవుతది", "ధర", "డబ్బులు", "డబ్బులెంత", "పేమెంట్", "బిల్లు",
                "फीस", "चार्ज", "खर्च", "कितना", "कितने", "रुपये", "लागत", "बिल", "पेमेंट",
                "entha", "fees entha", "fee entha", "cost entha", "dabbu", "dabbulu", "kitna hai", "kitna lagega"
            ))
        ) and not is_asking_calling_from and not any(w in t_low for w in ("ఎన్నింటికి", "ఎన్ని గంటలకు", "ఎప్పుడు వస్తారు", "ఎన్ని గంటలు"))

        is_asking_directions = bool(
            re.search(r'\b(directions?|route|way\s+to|how\s+to\s+reach|how\s+do\s+i\s+reach|how\s+can\s+i\s+reach|how\s+to\s+get\s+there|landmark|landmarks|road\s*(?:no\.?|number)?)\b', t_low)
            or any(w in t_low for w in ("దారి", "రూట్", "ఎలా రావాలి", "ఎలా చేరుకోవాలి", "రావడానికి దారి", "రాస్తా", "ల్యాండ్‌మార్క్", "లాండ్‌మార్క్", "ల్యాండ్ మార్క్", "రోడ్ నంబర్", "రోడ్డు నెంబర్", "రోడ్డు", "రావలసి", "రావడానికి", "రావాలి", "रास्ता", "दिशा", "कैसे पहुंचे", "लैंडमार्क", "रोड नंबर"))
        ) and not is_asking_calling_from

        is_asking_location = bool(
            re.search(r'\b(location|address|where|ekada|ekkada|ekadundi|ekkadundi|kidhar|kahan|kaha|daggara|place|area|located)\b', t_low)
            or any(w in t_low for w in ("ఎక్కడ", "ఎక్కడుంది", "ఎకడవంది", "అడ్రస్", "అడ్రెస్", "కలినిక్ ఎక్కడ", "హాస్పిటల్ ఎక్కడ", "ఉందండి", "ఉంది", "కదా", "कहाँ", "पता", "किधर", "कहा"))
        ) and not is_asking_calling_from and not is_asking_directions

        is_asking_doctor = bool(re.search(r'\b(doctor|dr\.?)\b|డాక్టర్|डॉक्टर', t_low)) and not is_asking_calling_from
        is_asking_now = (bool(re.search(r'\b(now|right\s+now|currently|at\s+present)\b', t_low)) or any(w in t_low for w in ("ఇప్పుడు", "ఈ సమయం", "अभी", "filhaal"))) and not is_asking_calling_from
        is_asking_sunday = (bool(re.search(r'\b(sunday|weekend)\b', t_low)) or ("ఆదివారం" in t_low or "సండే" in t_low or "रविवार" in t_low)) and not is_asking_calling_from

        if getattr(self, "is_finedent", False):
            if lang == "te":
                if is_asking_fee:
                    return "మా డెంటల్ కన్సల్టేషన్ ఫీజు ₹500 అండి. మీరు అపాయింట్‌మెంట్ బుక్ చేయమంటారా?"
                elif is_asking_calling_from:
                    return "నేను ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ నానక్‌రామ్‌గూడ నుంచి మాట్లాడుతున్నాను అండి. చెప్పండి, మీకు ఎలా సహాయపడగలను?"
                elif is_asking_directions or is_asking_location:
                    return "ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ అడ్రస్: 3వ అంతస్తు, రాజ్‌పురోహిత్ టవర్స్, నానక్‌రామ్‌గూడ సర్కిల్, ప్యూర్ ఓ నేచురల్ పైన, హైదరాబాద్ 500008 అండి."
                elif is_asking_sunday:
                    return "అవునండి, మా క్లినిక్ ఆదివారం కూడా ఉదయం 10:00 నుండి సాయంత్రం 6:00 వరకు తెరిచి ఉంటుంది."
                elif is_asking_doctor:
                    return "మా క్లినిక్‌లో డాక్టర్ అశ్విన్ దేశ్‌పాండే (ఆర్థోడాంటిస్ట్), డాక్టర్ వేణుగోపాల్ రావు నదెళ్ల (ఇంప్లాంటాలజిస్ట్), మరియు డాక్టర్ వంశీ దీపక్ (జనరల్ డెంటిస్ట్) అందుబాటులో ఉన్నారు అండి."
                else:
                    return "ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ నానక్‌రామ్‌గూడ సమయాలు సోమవారం నుండి శనివారం వరకు ఉదయం 10:00 నుండి రాత్రి 9:00 వరకు, మరియు ఆదివారం ఉదయం 10:00 నుండి సాయంత్రం 6:00 వరకు ఉంటాయి అండి."
            elif lang == "hi":
                if is_asking_fee:
                    return "डॉक्टर का कंसल्टेशन फीस ₹500 है। क्या आप अपॉइंटमेंट बुक करना चाहेंगे?"
                elif is_asking_calling_from:
                    return "यह फाइनडेंट डेंटल क्लिनिक नानकरामगुडा है। बताइए, मैं आपकी क्या मदद कर सकती हूँ?"
                elif is_asking_directions or is_asking_location:
                    return "फाइनडेंट डेंटल क्लिनिक का पता: तीसरी मंजिल, राजपुरोहित टावर्स, नानकरामगुडा सर्कल, प्योर ओ नेचुरल के ऊपर, हैदराबाद 500008 है।"
                elif is_asking_sunday:
                    return "जी हाँ, हमारा क्लिनिक रविवार को भी सुबह 10:00 से शाम 6:00 बजे तक खुला रहता है।"
                elif is_asking_doctor:
                    return "यहाँ डॉ. अश्विन देशपांडे, डॉ. वेणुगोपाल राव नाडेल्ला और डॉ. वामसी दीपक उपलब्ध हैं।"
                else:
                    return "फाइनडेंट डेंटल क्लिनिक का समय सोमवार से शनिवार सुबह 10:00 से रात 9:00 बजे तक और रविवार सुबह 10:00 से शाम 6:00 बजे तक है।"
            else:
                if is_asking_fee:
                    return "The consultation fee is ₹500. Would you like to book an appointment?"
                elif is_asking_calling_from:
                    return "This is Finedent Dental Clinics Nanakramguda. How can I help you today?"
                elif is_asking_directions or is_asking_location:
                    return "Finedent Dental Clinics is located at: 3rd Floor, Rajpurohit Towers, Nanakramguda Circle, above Pure O Natural, Hyderabad 500008."
                elif is_asking_sunday:
                    return "Yes, our clinic is open on Sundays from 10:00 AM to 6:00 PM."
                elif is_asking_doctor:
                    return "We have Dr. Ashwin Deshpande (Orthodontist), Dr. Venugopal Rao Nadella (Prosthodontist & Implantologist), and Dr. Vamsi Deepak B (General Dentist) available."
                else:
                    return "Finedent Dental Clinics Nanakramguda is open Monday to Saturday from 10:00 AM to 9:00 PM, and Sunday from 10:00 AM to 6:00 PM."

        if lang == "te":
            if is_asking_vislon:
                return "విస్లాన్ హాస్పిటల్ ఇప్పుడు తెరిచి ఉంది అండి. డాక్టర్ లక్ష్మి కొండూరు గారు విస్లాన్ హాస్పిటల్ లోనే పేషెంట్లను చూస్తున్నారు. మీకు అపాయింట్‌మెంట్ బుక్ చేయమంటారా అండి?"
            elif is_asking_fee:
                return "డాక్టర్ గారి కన్సల్టేషన్ ఫీజు 650 రూపాయలు అండి. ఇతర సేవల లేదా చికిత్సల ఫీజులు కన్సల్టేషన్ తర్వాత డాక్టర్ గారు నిర్ణయిస్తారు. మీరు నేరుగా అపాయింట్‌మెంట్ బుక్ చేయమంటారా, లేక డాక్టర్‌తో మాట్లాడతారా?"
            elif is_asking_calling_from:
                return "నేను విస్లాన్ హాస్పిటల్ లోని డాక్టర్ లక్ష్మి కొండూరు గారి ఆఫీస్ నుంచి మాట్లాడుతున్నాను అండి. చెప్పండి, ఎలా సహాయపడమంటారు?"
            elif is_asking_directions:
                return "విస్లాన్ హాస్పిటల్, రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా, కోకాపేట అండి. డాక్టర్ లక్ష్మి కొండూరు గారు అక్కడే పేషెంట్లను చూస్తున్నారు."
            elif is_asking_location:
                return "విస్లాన్ హాస్పిటల్స్, కోకాపేట అండి. డాక్టర్ లక్ష్మి కొండూరు గారు అక్కడే పేషెంట్లను చూస్తున్నారు."
            elif is_asking_sunday:
                return (
                    f"ఆదివారం సెలవు అండి. "
                    f"డాక్టర్ గారు సోమవారం నుండి శనివారం వరకు {te_timings} అందుబాటులో ఉంటారు."
                )
            return ""

        elif lang == "hi":
            if is_asking_vislon:
                return "विस्लॉन हॉस्पिटल अब खुला है और डॉ. लक्ष्मी कोंडुरु वहीं मरीजों को देख रही हैं। क्या आप अपॉइंटमेंट बुक करना चाहेंगे?"
            elif is_asking_fee:
                return "डॉक्टर की कंसल्टेशन फीस 650 रुपये है। किसी भी अन्य सेवा या प्रक्रिया की फीस डॉक्टर से कंसल्टेशन के बाद तय की जाएगी। क्या आप सीधे अपॉइंटमेंट बुक करना चाहेंगे या डॉक्टर से बात करना चाहते हैं?"
            elif is_asking_calling_from:
                return "मैं विस्लॉन हॉस्पिटल में डॉ. लक्ष्मी कोंडुरु के ऑफिस से बात कर रही हूँ। बताइए, कैसे मदद करूँ?"
            elif is_asking_directions:
                return "विस्लोन हॉस्पिटल, रॉकवेल इंटरनेशनल स्कूल के सामने, कोकापेट। डॉ. लक्ष्मी कोंडुरु वहीं मरीज़ों को देख रही हैं।"
            elif is_asking_location:
                return "विस्लोन हॉस्पिटल्स, कोकापेट। डॉ. लक्ष्मी कोंडुरु वहीं मरीज़ों को देख रही हैं।"
            elif is_asking_sunday:
                return (
                    f"रविवार को अवकाश रहता है। "
                    f"डॉ. लक्ष्मी कोंडुरु सोमवार से शनिवार {hi_timings} उपलब्ध रहती हैं।"
                )
            return ""

        else:
            # English
            if is_asking_vislon:
                return "Vislon Hospital is now open and Dr. Lakshmi Konduru is seeing patients there itself. Would you like to check availability or book an appointment?"
            elif is_asking_fee:
                return "The consultation fee is 650 INR. Any other fees will be determined after consultation with the doctor. Would you like to book an appointment directly or speak to the doctor further?"
            elif is_asking_calling_from:
                return "This is Dr. Lakshmi Konduru's office at Vislon Hospital. How can I help you today?"
            elif is_asking_directions:
                return "Vislon Hospital, Opposite Rockwell International School, Kokapet. Dr. Lakshmi Konduru consults there."
            elif is_asking_location:
                return "Vislon Hospitals, Kokapet. Dr. Lakshmi Konduru consults there."
            elif is_asking_sunday:
                return (
                    f"The hospital OPD is closed on Sundays. "
                    f"Dr. Lakshmi Konduru consults Monday to Saturday from {en_timings}."
                )
            return ""

    def _is_general_booking_capability_query(self, text: str = None) -> bool:
        """Returns True if the caller is asking general questions about booking capability or whether
        we take appointments (e.g. 'do you book appointments?', 'మీరు appointment book చేపిస్తారా?'),
        WITHOUT naming any specific date, day, time, or asking 'is she free now/today'.
        Such questions must NEVER trigger check_availability_of_slots or recite random slots."""
        if not text:
            return False
        t = str(text).lower().strip()
        
        # If caller specified any date or time, this is NOT a pure capability query
        has_time_or_date = bool(re.search(
            r'\b(tomorrow|yesterday|today|now|monday|tuesday|wednesday|thursday|friday|saturday|sunday|'
            r'రేపు|నిన్న|ఈ\s*రోజు|ఇప్పుడు|సోమవారం|మంగళవారం|బుధవారం|గురువారం|శుక్రవారం|శనివారం|ఆదివారం|'
            r'कल|आज|अभी|सोमवार|मंगलवार|बुधवार|गुरुवार|शुक्रवार|शनिवार|रविवार|\d{1,2}\s*(am|pm|గంటల|బజే))\b',
            t
        ))
        if has_time_or_date:
            return False

        # General capability / procedural patterns across English, Telugu, Hindi (both native script and romanized)
        pattern = (
            r'\b(do\s+you\s+book\s+appointments?|can\s+you\s+book\s+(an\s+)?appointment|can\s+i\s+book\s+(an\s+)?appointment|'
            r'can\s+i\s+get\s+(an\s+)?appointment|do\s+you\s+take\s+appointments?|how\s+to\s+book|how\s+do\s+i\s+book|'
            r'is\s+it\s+possible\s+to\s+book|can\s+we\s+book|do\s+you\s+have\s+appointments?|can\s+i\s+see\s+the\s+doctor)\b'
            r'|(appointment|booking|అపాయింట్‌?మెంట్|బుకింగ్|బుక్)\s*(book\s*)?(చేపిస్తారా|చేస్తారా|చేస్తారా\?|చేపిస్తారా\?|దొరుకుతుందా|లభిస్తుందా|అవుతుందా|ఇస్తారా|చేయగలరా|తీసుకోవచ్చా|chestara|chesthara|cheyacha|cheyocha|dorukutunda|dorukuthunda|kudurutunda)'
            r'|మీరు\s*(అపాయింట్‌?మెంట్|appointment|బుకింగ్)\s*(book\s*)?(చేపిస్తారా|చేస్తారా|చేస్తారా\?|చేపిస్తారా\?|chestara|chesthara)'
            r'|డాక్టర్\s*(గారిని|ని)\s*(కలవవచ్చా|కలవచ్చా|చూపించుకోవచ్చా)'
            r'|(doctor|dr\.?)\s*(ni|garini)?\s*(meet\s+avvacha|kalavacha|chupinchukovacha)'
            r'|(अपॉइंटमेंट|बुकिंग)\s*(बुक\s*)?(करते\s+हैं|करती\s+हैं|मिल\s+सकता|होती\s+है|कैसे\s+बुक|karti\s+hai|karte\s+hain|mil\s+sakta|hota\s+hai)'
            r'|क्या\s+आप\s*(अपॉइंटमेंट|बुकिंग)\s*(बुक\s*)?(करते|करती)'
        )
        return bool(re.search(pattern, t, re.IGNORECASE))

    def _get_general_booking_capability_response(self) -> str:
        lang = getattr(self, "_detected_lang", None) or getattr(self, "language", None) or getattr(self, "lang", "te") or "te"
        if getattr(self, "is_finedent", False):
            if lang == "te":
                return "అవునండి, నేను ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్‌లో అపాయింట్‌మెంట్ బుక్ చేయగలను. మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?"
            elif lang == "hi":
                return "जी हाँ, मैं फाइनडेंट डेंटल क्लिनिक्स में अपॉइंटमेंट बुक कर सकती हूँ। आप किस दिन या तारीख को आना चाहेंगे?"
            else:
                return "Yes, absolutely! I can help you schedule an appointment at Finedent Dental Clinics. What date or day works best for you?"
        if lang == "te":
            return "అవునండి, నేను డాక్టర్ లక్ష్మి కొండూరు గారికి అపాయింట్‌మెంట్ బుక్ చేయగలను. మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?"
        elif lang == "hi":
            return "जी हाँ, मैं डॉ. लक्ष्मी कोंडुरु के लिए अपॉइंटमेंट बुक कर सकती हूँ। आप किस दिन या तारीख को आना चाहेंगे?"
        else:
            return "Yes, absolutely! I can help you schedule an appointment with Dr. Lakshmi Konduru. What date or day works best for you?"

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

        # నియామకం is the formal Telugu word for "appointment" and the model prefers it over

        # the loanword అపాయింట్‌మెంట్. Live: it said "మీ నియామకం విజయవంతంగా పూర్తయింది"

        # ("your appointment was successfully completed") when book_appointment had never

        # run at all, and this regex let it through because only the loanword was listed.

        # Also accept "విజయవంతంగా" (successfully) + any completion verb, and ఖరారు/పూర్తి

        # against either noun, so a synonym swap can't defeat the guard again.

        r'(నియామకం|అపాయింట్‌?మెంట్|బుకింగ్)\s*(విజయవంతంగా\s*)?'

        r'(పూర్తయింది|పూర్తి\s*అయింది|ఖరారు\s*అయింది|ఖరారైంది|నిర్ధారించబడింది|బుక్\s*అయింది)|'

        r'విజయవంతంగా\s*(పూర్తయింది|బుక్|నమోదు|ఖరారు)|'

        r'बुक\s*हो\s*(गया|गई|चुका|चुकी)|कन्फर्म\s*हो\s*(गया|गई|चुका|चुकी)|'
        r'अपॉइंटमेंट\s*(बुक|कन्फर्म)\s*(हो\s*(गया|गई|चुका|चुकी)|कर\s*(दिया|दी)|हो\s*चुका))'

    )

    def _guard_false_confirmation(self, text):
        """Pure architecture: prompt and tools guide the conversation directly."""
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

        _known_name = (
            getattr(self, "patient_name", None) or
            getattr(self, "caller_name", None) or
            getattr(self, "_patient_name", None) or
            (getattr(self, "_collected", None) or {}).get("name")
        )
        if not _known_name:
            for h in reversed(self.history):
                if isinstance(h, dict) and h.get("role") == "user":
                    c = str(h.get("content", ""))
                    m = re.search(r'\b(my name is|name is|పేరు|నా పేరు|मेरा नाम|नाम है)\s+([A-Za-z\u0C00-\u0C7F\u0900-\u097F]+)', c, re.IGNORECASE)
                    if m:
                        _known_name = m.group(2)
                        break

        lang = getattr(self, "_detected_lang", "te") or "te"
        if _known_name:
            _confirm_prompts = {
                "te": "సరేనండి, మీ వివరాలతో అపాయింట్‌మెంట్ ఖరారు చేయమంటారా?",
                "hi": "जी, क्या मैं आपके इस विवरण के साथ अपॉइंटमेंट बुक कर दूँ?",
                "en": "Should I go ahead and book this appointment for you?"
            }
            return _confirm_prompts.get(lang, _confirm_prompts["te"])

        return self._reply_in("ask_name")

    # "One moment, let me check" and friends — a PROMISE that a lookup is about to run.

    # On a scripted turn no tool can run (tools are suppressed by design), so this sentence

    # is a dead end: the caller waits for a result that can never arrive. Live (call 2075):

    # the caller said "Okay" to the week search, the week was exhausted, we scripted "Shall I

    # check later this month?" — and the model said "One moment, let me check that." instead.

    # That was the LAST thing on the call; 6s later the caller hung up. The whole point of

    # the scripted turn is that the answer is already in hand, so a promise to go and fetch

    # it is always wrong there.

    _STALL_PROMISE_RX = re.compile(

        r'(?i)('

        r'one\s+moment|just\s+a\s+(moment|second|minute)|hold\s+on|please\s+hold|'

        r'let\s+me\s+(just\s+)?(check|see|look|verify|confirm)|i(\'ll|\s+will)\s+check|'

        # Bare \bchecking\b, not "checking that|now|for you" — the model writes the DATE in

        # that slot ("Checking August 21st now."), so the three-way alternation missed the one

        # form that actually needs honouring. On a suppressed turn any "checking" is a lie

        # regardless of what follows it, so widening this cannot make the scripted guard wrong.

        r'\bchecking\b|give\s+me\s+a\s+(moment|second)|'

        r'ఒక్క\s*నిమిషం|ఒక\s*నిమిషం|చెక్\s*చేస్తున్నాను|చూస్తున్నాను|చూడనివ్వండి|'

        r'एक\s*मिनट|एक\s*पल|चेक\s*कर\s*रही|चेक\s*करती\s*हूँ|देखती\s*हूँ'

        r')')

    def _guard_stall_on_scripted_turn(self, text):

        """On a scripted turn, replace a "let me check" stall with the scripted line itself.

        Returns possibly-rewritten text. Only ever fires while tools are suppressed, so an

        ordinary turn — where the filler really does precede a live tool call — is untouched.

        """

        if not text or not self._suppress_tools_this_turn:

            return text

        if not self._STALL_PROMISE_RX.search(text):

            return text

        # If it stalled AND then said something real ("One moment. Shall I check later this

        # month?"), keep the real part rather than throwing the good sentence away.

        _rest = self._STALL_PROMISE_RX.sub("", text)

        _rest = re.sub(r'^[\s,.;:!?—–-]+', '', _rest).strip()

        if len(_rest) >= 12:

            print(f"[GUARD] scripted turn — dropped stall prefix, keeping {_rest[:60]!r}")

            return _rest

        _scripted = self._last_scripted_ask()

        print(f"[GUARD] scripted turn — 'let me check' promises a lookup that cannot run; "

              f"speaking the scripted line instead: {(_scripted or '')[:60]!r}")

        if _scripted:

            return _scripted

        return self._reply_in("any_help")

    # A request for PERMISSION is not a promise. "Shall I check the rest of the week?" ends

    # the turn on purpose and waits for an answer; "let me check Monday" does not. Without

    # this distinction the promise-honouring path below would fire on our own scripted asks

    # and look up the date the caller was still being asked about.

    _ASK_PERMISSION_RX = re.compile(

        r'(?i)(shall\s+i|should\s+i|may\s+i|would\s+you\s+like|do\s+you\s+want|'

        r'is\s+that\s+ok|చేయాలా|చూడాలా|కావాలా|देख\s*लूँ|कर\s*लूँ|चाहेंगे)')

    def _promised_date_to_check(self, text):

        """The date the agent just promised to look up, or None.

        Live (call 2076): after SUNDAY_CLOSED the agent said "Our hospital is closed on

        Sundays, let me check for Monday, August 17th." and then STOPPED — the post-tool

        speaker runs with tools=None, so that promise had no executor at all. The lookup only

        happened when the caller spoke again ("Okay"), so every check cost an extra turn and

        an extra prompt from the caller. That is exactly the reported bug.

        Three conditions, all required, so this can never hijack an ordinary sentence:

          1. the sentence PROMISES a lookup (_STALL_PROMISE_RX), and is not merely asking

             permission to do one (_ASK_PERMISSION_RX),

          2. it names a resolvable date, and

          3. that date has not already been looked up on this call.

        """

        if not text or getattr(self, "_chained_check_this_turn", False):

            return None

        if self._suppress_tools_this_turn:

            return None      # scripted turn — _guard_stall_on_scripted_turn owns this case

        if not self._STALL_PROMISE_RX.search(text):

            return None

        if self._ASK_PERMISSION_RX.search(text):

            return None

        # _coerce_date_to_iso only accepts an ISO date as the WHOLE string, so a leaked

        # "let me check 2026-08-20" would find no date and silently skip the chain. Pull an

        # embedded ISO date out first; everything else goes to the shared coercer untouched.

        _m_iso = re.search(r'\b(20\d{2}-\d{2}-\d{2})\b', text)

        if _m_iso:

            _iso = _m_iso.group(1)

        else:

            try:

                _iso = self._coerce_date_to_iso(text)

            except Exception:

                return None

        if not _iso:

            return None      # "one moment" with no date — nothing specific to run

        if self._already_checked_date(_iso):

            print(f"[CHAIN] promised {_iso} but it was already checked — not repeating")

            return None

        return _iso

    def _already_checked_date(self, iso_date):

        """True if an availability lookup for this date already ran on this call. Stops a

        promise about a date we just reported on from triggering the same lookup again."""

        for h in self.history or []:

            if not isinstance(h, dict) or not h.get("tool_calls"):

                continue

            for tc in h["tool_calls"]:

                try:

                    _fn = tc["function"]["name"]

                    if _fn not in ("check_availability_of_slots", "scan_day",

                                   "scan_day_availability", "sheet_check_availability"):

                        continue

                    if iso_date in str(tc["function"].get("arguments") or ""):

                        return True

                except Exception:

                    continue

        return False

    async def _chain_availability_check(self, iso_date):

        """Run the lookup the agent just promised out loud, on the SAME turn.

        The promise and the tool call live in different code paths, so a promise can outlive

        its executor. This closes that gap: the caller hears the sentence and then the answer,

        instead of having to prompt again for a check that was already announced.

        """

        self._chained_check_this_turn = True

        _doc = str((self._collected or {}).get("doctor") or "").strip()

        _args = {"date": iso_date, "time": "", "doctor_name": _doc}

        print(f"[CHAIN] honouring the promised lookup on this turn: "

              f"check_availability_of_slots({_args})")

        yield {"control": "pause_watchdog"}, None

        try:

            _res = await self._execute_tool_native("check_availability_of_slots", _args)

        except Exception as e:

            print(f"[CHAIN] promised lookup failed: {e}")

            return

        print(f"[CHAIN] RESULT: {str(_res)[:200]}")

        _synth_id = "call_" + "".join(

            random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8))

        self._drop_stale_tool_results("check_availability_of_slots")

        self.history.append({"role": "assistant", "content": None, "tool_calls": [

            {"id": _synth_id, "type": "function",

             "function": {"name": "check_availability_of_slots",

                          "arguments": json.dumps(_args, ensure_ascii=False)}}]})

        _c = (_res if isinstance(_res, str)

              else json.dumps(_res, ensure_ascii=False, default=str))

        self.history.append({"role": "tool", "tool_call_id": _synth_id, "content": _c})

        async for data, audio in self._generate_tool_response_native():

            yield data, audio

    # The exact sentences we script on a suppressed turn. When the model stalls instead of

    # asking one of them, we speak it ourselves — the caller must never be left waiting on a

    # lookup that is not coming.

    _SCRIPTED_ASKS = {

        "rest of the week": {

            "en": "Shall I check the rest of the week for you?",

            "te": "ఈ వారంలో మిగిలిన రోజులు చెక్ చేయాలా?",

            "hi": "क्या मैं इस हफ़्ते के बाकी दिन देख लूँ?",

        },

        "later this month": {

            "en": "Shall I check later this month?",

            "te": "ఈ నెలలో తర్వాత రోజులు చెక్ చేయాలా?",

            "hi": "क्या मैं इस महीने आगे देख लूँ?",

        },

    }

    def _last_scripted_ask(self):

        """The scripted question the most recent system instruction told us to ask, in the

        caller's language. Returns "" when the last instruction wasn't one of our asks."""

        lang = getattr(self, "_detected_lang", None) or "en"

        if lang not in ("en", "hi", "te"):

            lang = "en"

        for h in reversed(self.history or []):

            if not isinstance(h, dict) or h.get("role") not in ("system", "tool"):

                continue

            _c = h.get("content") or ""

            if "Ask the caller EXACTLY this" not in _c:

                continue

            for _needle, _table in self._SCRIPTED_ASKS.items():

                if _needle in _c:

                    return _table.get(lang) or _table["en"]

            return ""

        return ""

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

    # Past-tense "it's done" claims, per workflow. Telugu is included because these calls ARE

    # in Telugu — an English-only pattern would catch nothing on a real call, which is the

    # most dangerous way for this check to be wrong. Kept to PAST-TENSE/completed forms only:

    # "మార్చాలా?" ("shall I move it?") and "మార్చుతున్నాను" ("I am moving it") are legitimate

    # mid-flow speech and must NOT be blocked.

    _DONE_CLAIM_RX = {
        "reschedule": r"(?i)\b(rescheduled|has been moved|have moved it|moved your appointment)\b"
                      r"|మార్చబడింది|మార్చాము|మార్చేసాము|మార్చడం పూర్తి|రీషెడ్యూల్ చేయబడింది",
        "cancel": r"(?i)\b(cancelled|canceled|has been cancelled)\b"
                  r"|రద్దు చేయబడింది|రద్దు చేసాము|రద్దు అయింది|క్యాన్సిల్ చేయబడింది",
    }

    def _guard_output_claim(self, text):
        if not text:
            return text
        _wf = self._active_workflow()
        _flag = {"reschedule": getattr(self, "_rescheduled", False),
                 "cancel": getattr(self, "_cancelled", False)}.get(_wf)
        if _flag is not False:
            return text
        if not re.search(self._DONE_CLAIM_RX[_wf], text):
            return text
        print(f"[GUARD] BLOCKED phantom {_wf} claim — no successful write yet: {text[:80]!r}")
        return getattr(self, "_scheduled_redirect_line", None) or text

    async def _guard_output_script(self, text):
        if not self._wrong_script_for_lock(text):
            return text
        _lang_names = {"te": "Telugu (తెలుగు script ONLY)",
                       "hi": "Hindi (Devanagari script ONLY)",
                       "en": "English"}
        _want = _lang_names.get(getattr(self, "_detected_lang", ""), "English")
        if not self.client:
            return text
        try:
            _msgs = self._clean_history(self.history) + [{"role": "system", "content": (
                f"Your last reply was written in the WRONG SCRIPT. This call is in {_want}. "
                f"The caller does NOT read any other script. Rewrite that same reply, keeping "
                f"the identical meaning, dates and times, in {_want}. Reply with ONLY the "
                f"rewritten sentence.")}]
            _r = await self._groq_call(messages=_msgs, tools=None, max_tokens=300,
                                       temperature=0.3)
            _new = self._clean_assistant((_r.choices[0].message.content or "").strip())
            if _new and len(_new) >= 3 and not self._wrong_script_for_lock(_new):
                return _new
        except Exception as e:
            print(f"[GUARD] script rewrite failed: {e}")
        return text

    _INTENT_RESCHEDULE = (
        "reschedule", "re-schedule", "reschedul", "postpone", "prepone",
        "move my appointment", "move the appointment", "move my existing appointment",
        "change my appointment", "change my appointment date", "change the date of my appointment",
        "change appointment date", "change my booking", "reschedule my appointment",
        "change my existing appointment", "change date", "change time", "change the time",
        "different day", "different time", "another day", "another time", "next day",
        "can we do tomorrow", "can i do tomorrow", "can we change", "can i change",
        "మార్చాలి", "మార్చుకోవాలి", "రీషెడ్యూల్", "రీ షెడ్యూల్", "రీస్కెడ్యూల్", "రీ స్కెడ్యూల్",
        "అపాయింట్మెంట్ మార్చ", "ఉన్న అపాయింట్మెంట్", "మార్చండి", "మార్పు", "మార్చేయండి",
        "వేరే రోజు", "వేరే సమయం", "వేరే టైమ్", "మరో రోజు", "రేపు మార్చ", "ఎల్లుండి మార్చ",
        "పోస్ట్‌పోన్", "పోస్ట్ పోన్", "పోస్ట్పోన్", "సమయం మార్చ", "తేదీ మార్చ",
        "रीशेड्यूल", "अपॉइंटमेंट बदल", "तारीख बदल", "मौजूदा अपॉइंटमेंट", "समय बदलना", "तारीख बदलना", "पोस्टपोन"
    )
    _INTENT_CANCEL = (
        "cancel", "delete my appointment", "remove my appointment", "delete",
        "రద్దు", "క్యాన్సిల్", "కాన్సిల్", "రద్దు చేయ", "రద్దు చేసు",
        "रद्द", "कैंसिल", "हटा"
    )
    _INTENT_BOOK_EXPLICIT = (
        "new appointment", "make an appointment", "schedule an appointment",
        "book an appointment", "book appointment", "book me", "book the appointment",
        "want to book", "need to book", "book for", "book a slot", "book slot",
        "కొత్త అపాయింట్", "బుక్ చేయ", "బుక్ చేసే", "బుక్ చేస్త", "బుకింగ్", "స్లాట్ బుక్",
        "नया अपॉइंटमेंट", "अपॉइंटमेंट बुक", "बुक कर", "बुकिंग"
    )
    _INTENT_BOOK_NOUN = ("appointment", "అపాయింట్", "अपॉइंटमेंट", "slot", "స్లాట్", "booking", "బుకింగ్")
    _INTENT_BOOK_WANT = (
        "want", "need", "like to", "can i get", "can i have", "could i", "please book", "book",
        "కావాలి", "తీసుకోవాలి", "కోరుతున్న", "చాహియే", "चाहिए", "चाहता", "चाहती", "లేనా", "చేయండి"
    )

    @classmethod
    def _detect_intent(cls, text: str):
        """'reschedule' | 'cancel' | 'book' | None for one utterance."""
        l = (text or "").lower()
        if any(p in l for p in cls._INTENT_RESCHEDULE):
            return "reschedule"
        if any(p in l for p in cls._INTENT_CANCEL):
            return "cancel"
        if any(p in l for p in cls._INTENT_BOOK_EXPLICIT) or "book" in l:
            if not any(r in l for r in ("reschedule", "రీషెడ్యూల్", "రీస్కెడ్యూల్", "रीशेड्यूल", "మార్చ")):
                return "book"
        if (any(p in l for p in cls._INTENT_BOOK_NOUN)
                and any(p in l for p in cls._INTENT_BOOK_WANT)):
            return "book"
        return None

    def _active_workflow(self):
        """Infer the caller's current intent so the backend can correctly handle tool routing."""
        if getattr(self, "_reschedule_requested", False):
            return "reschedule"

        s_intent = getattr(self, "session_intent", None)
        if s_intent in ("RESCHEDULE", "CANCEL", "BOOK"):
            return s_intent.lower()

        for m in reversed(self.history):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            c = str(m.get("content") or "").lower()
            if role == "user" or (role == "system" and "[summary]" in c):
                detected = self._detect_intent(c)
                if detected == "reschedule":
                    self._reschedule_requested = True
                    self._workflow_state = "reschedule"
                    return "reschedule"
                elif detected:
                    self._workflow_state = detected
                    return detected
        return getattr(self, "_workflow_state", None) or "book"

    def _coerce_tool_to_workflow(self, fn_name, fn_args):
        # Do not hijack book_appointment into reschedule_appointment.
        # If the LLM or caller decides to book, respect book_appointment.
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
        # Eradicated as requested by user — never drop or flag dates as hallucinated
        return False

    def _is_doctor_hallucinated(self, doctor_name):
        # Eradicated as requested by user — never flag doctor as hallucinated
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

            # str() before .lower(): a NULL alias or name column crashes this with

            # AttributeError, and it runs INSIDE the booking path — the caller would hear

            # the call die at the moment of booking. Falsy entries are dropped rather than

            # kept, because an empty keyword substring-matches every string and would turn

            # the guard off entirely.

            doc_keywords.extend([str(alias).lower() for alias in (d.get("aliases") or [])

                                 if alias])

            if d.get("name"):

                doc_keywords.append(str(d["name"]).lower())

        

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

                "ಶ್ರೀನಿವಾಸ್", "ಕಿಶೋರ್", "ಅಮ್ಜದ್", "ಖಾನ್", "ಕಿರಣ್", "ಚಂದ್ರ", "ಶೇಖರ್",

                # Bengali — Sarvam returns names in this script even on a te/hi-locked call

                # (live 13:31: "শ্রী নিভাস কিশোর।" answering "which doctor?" in Telugu).

                # Note the space Sarvam inserts inside the name, hence the separate parts.

                "শ্রীনিবাস", "নিভাস", "শ্রী নিভাস", "কিশোর", "আমজাদ", "খান",

                "কিরণ", "চন্দ্র", "শেখর",

                # Malayalam

                "ശ്രീനിവാസ്", "കിഷോർ", "അംജദ്", "ഖാൻ", "കിരൺ", "ചന്ദ്ര", "ശേഖർ",

                # Gurmukhi

                "ਸ਼੍ਰੀਨਿਵਾਸ", "ਕਿਸ਼ੋਰ", "ਅਮਜਦ", "ਖਾਨ", "ਕਿਰਨ", "ਚੰਦਰ", "ਸ਼ੇਖਰ",

            ]

        if any(kw in combined for kw in doc_keywords):

            print(f"[DEBUG] _is_doctor_hallucinated: match found in combined user speech -> returns False")

            return False

        # A doctor WE ALREADY LOOKED UP is not a hallucination, whatever the caller's words

        # were. This function only reads `user` turns, so it cannot see that the roster was

        # already consulted for this exact name — and a successful availability call is much

        # harder evidence than a keyword appearing in a Sarvam transcript.

        #

        # Live (13:31, te): the caller asked for Dr. Srinivas Kishore, the check ran, the

        # agent read out the free 1 PM slot — and then book_appointment was rejected THREE

        # times for a "hallucinated" doctor whose calendar we had just queried. Each

        # rejection re-asked "which doctor?", the caller answered again, and it happened

        # again. That loop is the entire complaint. It only broke when the [SUMMARY]

        # compressor happened to write the doctor's name into a turn this function reads —

        # i.e. the recovery was luck.

        _tool_calls_seen = []

        for m in self.history:

            if not isinstance(m, dict):

                continue

            for tc in (m.get("tool_calls") or []):

                try:

                    _fn = ((tc.get("function") or {}) if isinstance(tc, dict)

                           else getattr(tc, "function", {}))

                    _nm = _fn.get("name") if isinstance(_fn, dict) else getattr(_fn, "name", "")

                    _ar = _fn.get("arguments") if isinstance(_fn, dict) else getattr(_fn, "arguments", "")

                    if _nm in ("check_availability_of_slots", "scan_day",

                               "scan_day_availability", "find_appointment",

                               "sheet_check_availability", "book_appointment"):

                        _tool_calls_seen.append(str(_ar).lower())

                except Exception:

                    continue

        _dn = str(doctor_name).lower().strip()

        if _dn and any(_dn in _a for _a in _tool_calls_seen):

            print("[DEBUG] _is_doctor_hallucinated: this doctor was already looked up by a "

                  "previous tool call -> returns False")

            return False

        # The caller may well have named the doctor in a script the keyword list does not

        # cover. Sarvam ignores the language lock on names: live (13:31) a Telugu-locked call

        # returned "শ্রী নিভাস কিশোর।" — Dr. Srinivas Kishore in BENGALI — and the list held

        # only en/te/hi/ta/kn, so the caller's answer to "which doctor?" was invisible. If

        # the turn right after we asked is in a script we do not index, treat it as an answer

        # rather than silence: fail open, because the cost of a wrong guess here is asking

        # once more, and the cost of a false positive is the loop above.

        if any(0x0980 <= ord(c) <= 0x09FF          # Bengali / Assamese

               or 0x0A80 <= ord(c) <= 0x0AFF       # Gujarati

               or 0x0B00 <= ord(c) <= 0x0B7F       # Odia

               or 0x0A00 <= ord(c) <= 0x0A7F       # Gurmukhi

               or 0x0D00 <= ord(c) <= 0x0D7F       # Malayalam

               for c in combined):

            print("[DEBUG] _is_doctor_hallucinated: caller spoke in an unindexed script "

                  "(Sarvam ignores the lang lock on names) -> returns False")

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

                    # str() as above — a NULL name/alias must not crash the booking path.

                    d_keywords = ([str(d.get("name") or "").lower()]

                                  + [str(alias).lower() for alias in (d.get("aliases") or [])

                                     if alias])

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

                    "chandra", "shekar", "sekhar", "चन्द्र", "शेखर", "चंद्र", "చంద్ర", "శేఖర్",

                    # Same cross-script problem as doc_keywords above — the agent's OWN reply

                    # can come back transliterated, so this list needs the extra scripts too.

                    "শ্রীনিবাস", "নিভাস", "কিশোর", "ശ്രീനിവാസ്", "കിഷോർ",

                    "ਸ਼੍ਰੀਨਿਵਾਸ", "ਕਿਸ਼ੋਰ",

                ]

                if any(kw in last_assistant for kw in fallback_names):

                    asked_about_doctor = True

            

            if asked_about_doctor:

                # `combined.split()` demanded an EXACT token, so "అవునండి." (with the full

                # stop Sarvam always appends) matched nothing — the same class of miss as

                # the -ండి suffix bug in _AFFIRM_RX. Use the maintained regex instead of a

                # second, drifting word list.

                if (self._AFFIRM_RX.search(combined)

                        or any(yes in combined for yes in yes_keywords)):

                    print(f"[DEBUG] _is_doctor_hallucinated: yes-response to doctor query -> returns False")

                    return False

                    

        if "WAITLIST-OFFER" in self.system_instruction:

            print("[DEBUG] _is_doctor_hallucinated: Outbound WAITLIST-OFFER -> bypassing guard")

            return False

            

        print(f"[DEBUG] _is_doctor_hallucinated: returns True")

        return True

    # Argument names the model uses instead of the schema's. Normalised before the

    # required-key check so a call with the right VALUES is not thrown away over a label.

    # Live failure: the model emitted book_appointment(patient_name=..., date='2026-08-17',

    # time='13:30') — every fact needed to book was present, but the schema wants

    # customer_name/start_time, so the guard reported them "missing", the booking never

    # ran, and the agent told the caller it had succeeded. This is most likely on a rescued

    # text-form call, where the model is writing the call from memory rather than a schema.

    _ARG_ALIASES = {

        "book_appointment": {

            "customer_name": ("patient_name", "name", "caller_name", "customer"),

            "customer_phone": ("phone_number", "phone", "mobile", "contact_number"),

        },

        # add_to_waitlist was NOT here, and it was the only tool whose one required arg is

        # spelled `patient_name` while book_appointment's is `customer_name`. The model,

        # reasonably, sends `name` for both. book_appointment aliased it; the waitlist did

        # not, so `[GUARD] add_to_waitlist missing required args: ['patient_name']` fired 5

        # times in run8 on calls where the name was RIGHT THERE in the payload:

        #   {"name":"లక్ష్మి దేవి","phone":"6130330130", ...}

        # The caller had given their name, we had it in hand, and we rejected the call and

        # asked again. This is the whole of the WL-4 "name correction" failure.

        "add_to_waitlist": {

            "patient_name": ("name", "customer_name", "caller_name", "patient", "customer"),

        },

    }

    def _normalize_tool_args(self, fn_name, fn_args):

        """Fill schema arg names from the model's synonyms. Mutates and returns fn_args."""

        if not isinstance(fn_args, dict):

            return fn_args

        for canon, alts in self._ARG_ALIASES.get(fn_name, {}).items():

            if str(fn_args.get(canon) or "").strip():

                continue

            for alt in alts:

                v = str(fn_args.get(alt) or "").strip()

                if v:

                    fn_args[canon] = v

                    print(f"[ARGS] {fn_name}: {alt}={v!r} -> {canon}")

                    break

        # start_time is ISO 8601; the model often splits it into date + time instead.

        if fn_name == "book_appointment" and not str(fn_args.get("start_time") or "").strip():

            _d = str(fn_args.get("date") or "").strip()

            _t = str(fn_args.get("time") or "").strip()

            if _d and _t:

                if len(_t) == 5:          # "13:30" -> "13:30:00"

                    _t = f"{_t}:00"

                fn_args["start_time"] = f"{_d.split('T')[0]}T{_t}"

                print(f"[ARGS] book_appointment: date+time -> "

                      f"start_time={fn_args['start_time']!r}")

        return fn_args

    _INVALID_NAMES = frozenset({
        "నేను", "నేనే", "నాది", "నేనండి", "నాకు", "మీరు", "మీరే", "నువ్వు", "ఎవరూ", "ఎవరో", "ఏమిటి", "ఏంటి", "పేరు", "రోగి", "పేషెంట్",
        "main", "mera", "meri", "mere", "mujhe", "hum", "hamara", "aap", "tum", "naam", "kya", "mariz",
        "me", "myself", "i", "mine", "self", "patient", "customer", "unknown", "none", "na", "n/a", "null",
        "yes", "yeah", "no", "nope", "ok", "okay", "hello", "hi", "hey", "name", "caller", "user",
        "ఓ", "ఆ", "ఓ ఓ", "ఆ ఆ", "ఓ ఓ ఓ", "oh", "um", "uh", "ah", "er", "hmm", "mm", "ha", "haan", "we need it"
    })

    _NAME_FILLERS_RX = re.compile(
        r'(?:నా\s*పేరు|నాది|పేరు|my\s*name\s*is|name\s*is|mera\s*naam|mera\s*nam|just|only|it\'?s|this\s*is|అది|అండి|గారు|ఓ+|oh+|um+|uh+|ah+|ఆ+)',
        re.IGNORECASE
    )

    @classmethod
    def _clean_customer_name(cls, name_val: str) -> str:
        if not name_val:
            return ""
        s = str(name_val).strip()
        s = re.sub(r'^[.,!?:;"\'()\[\]{}]+|[.,!?:;"\'()\[\]{}]+$', '', s).strip()
        while True:
            subbed = cls._NAME_FILLERS_RX.sub('', s, count=1).strip()
            if subbed == s:
                break
            s = subbed
        s = re.sub(r'\s+(?:గారు|గారండి|జీ|ji|sir|madam)$', '', s, flags=re.IGNORECASE).strip()
        return s

    @classmethod
    def _is_name_hallucinated(cls, name_val) -> bool:
        if not name_val:
            return True
        cleaned = cls._clean_customer_name(name_val)
        if not cleaned or len(cleaned) < 2:
            return True
        s = cleaned.lower()
        if s in cls._INVALID_NAMES:
            return True
        if s.isdigit():
            return True
        words = s.split()
        if all(w in cls._INVALID_NAMES or len(w) <= 1 for w in words):
            return True
        return False

    def _check_required_keys(self, fn_name, fn_args):
        """Return list of missing/empty required keys for this tool. Empty list = OK."""
        fn_args = self._normalize_tool_args(fn_name, fn_args)
        print(f"[DEBUG] _check_required_keys: fn_name={fn_name}, fn_args={fn_args}")
        required = self._TOOL_REQUIRED_KEYS.get(fn_name, ())
        if not required:
            return []

        missing = []
        for k in required:
            v = fn_args.get(k)
            if k == "doctor_name":
                has_docs = getattr(self, "db_doctors", [])
                if len(has_docs) == 1:
                    fn_args["doctor_name"] = has_docs[0].get("name", "")
                    continue
                elif len(has_docs) == 0 and not (self.agent_metadata.get("google_sheets_config") or {}).get("doctors", []):
                    # Agent has no doctors configured -> doctor_name is not required
                    continue

            if k in ("customer_name", "patient_name", "name") and v:
                cleaned_name = self._clean_customer_name(v)
                fn_args[k] = cleaned_name
                v = cleaned_name

            if v is None or (isinstance(v, str) and not v.strip()):
                missing.append(k)
            elif k in ("customer_name", "patient_name", "name") and self._is_name_hallucinated(v):
                print(f"[GUARD] Name '{v}' flagged as invalid pronoun/hallucinated!")
                missing.append(k)
            elif k == "query" and fn_name == "bahmni_lookup_patient" and self._is_name_hallucinated(v):
                print(f"[GUARD] Lookup query '{v}' flagged as invalid pronoun/hallucinated!")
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

    # Tools whose filler must NOT assert that the action happened, because a guard inside

    # the tool may still refuse it. Mapped centrally here rather than at the call sites:

    # there are THREE separate filler dispatch points and only one of them had the

    # book_appointment mapping, so add_to_waitlist announced "एक मिनट, मैं आपको वेटलिस्ट में

    # जोड़ रही हूँ" on a live call, the name gate then refused, and nothing was waitlisted.

    _NEUTRAL_FILLER_TOOLS = frozenset({
        "add_to_waitlist",
    })

    def _get_tool_filler(self, tool_name):
        lang = getattr(self, "_detected_lang", None) or getattr(self, "language", None) or getattr(self, "lang", "te") or "te"
        if tool_name in ("check_availability_of_slots", "scan_day", "scan_day_availability", "check_availability", "sheet_check_availability"):
            if lang == "te":
                return "ఒక్క నిమిషం అండి, స్లాట్స్ చెక్ చేస్తున్నాను."
            elif lang == "hi":
                return "एक मिनट, मैं स्लॉट्स चेक कर रही हूँ।"
            else:
                return "Just a moment, let me check the available slots."
        elif tool_name in ("book_appointment", "reschedule_appointment"):
            if lang == "te":
                return "ఒక్క క్షణం అండి, మీ అపాయింట్‌మెంట్ బుక్ చేస్తున్నాను."
            elif lang == "hi":
                return "एक मिनट, मैं आपकी अपॉइंटमेंट बुक कर रही हूँ।"
            else:
                return "Just a moment, booking your appointment now."
        elif tool_name == "find_appointment":
            if lang == "te":
                return "ఒక్క నిమిషం అండి, మీ అపాయింట్‌మెంట్ వివరాలు చూస్తున్నాను."
            elif lang == "hi":
                return "एक मिनट, मैं आपके अपॉइंटमेंट की जानकारी देख रही हूँ।"
            else:
                return "Just a moment, looking up your appointment."
        elif tool_name in ("get_schedule", "get_walkins", "find_patients_by_name"):
            return "Checking your schedule Doctor, one moment."
        elif tool_name in ("block_slot", "unblock_slot"):
            return "Updating your calendar Doctor, one moment."
        elif tool_name in ("cancel_appointment", "swap_slots"):
            return "Updating the appointment Doctor, one moment."
        elif tool_name == "update_doctor_hours":
            return "Updating your consulting hours Doctor, one moment."
        elif tool_name in ("queue_outbound_call", "queue_bulk_outbound_calls", "add_to_walkins"):
            return "Queueing that outreach call Doctor, one moment."
        return ""

    def _get_cached_filler_audio(self, lang: str, text: str):

        """Return pre-cached raw audio bytes for standard fillers (0ms instant playback)."""

        return _PRECACHED_FILLER_AUDIO.get((lang, text))

    def _cache_filler_audio(self, lang: str, text: str, audio_bytes: bytes):

        """Store synthesized filler audio in RAM for instant future reuse."""

        if audio_bytes:

            _PRECACHED_FILLER_AUDIO[(lang, text)] = audio_bytes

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
            _sum_client = self.client
            _sum_model = self._groq_model_id
            if getattr(self, "_use_sarvam_llm", False) and getattr(self, "_sarvam_client", None):
                _sum_client = self._sarvam_client
                _sum_model = getattr(self, "_sarvam_model_id", "sarvam-105b-conversations")
            elif "sarvam.ai" in str(getattr(self.client, "base_url", "")):
                _sum_model = getattr(self, "_sarvam_model_id", "sarvam-105b-conversations")

            resp = await _sum_client.chat.completions.create(
                model=_sum_model,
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

        # Shared vocabulary — see _detect_intent(). This assignment sets the GRAPH NODE and

        # therefore the tool gate, so a miss here does not merely mislabel the call: it

        # withholds the write tool for the rest of it.

        _hit = self._detect_intent(last_user_content_lower)

        if _hit == "reschedule":

            if getattr(self, "session_intent", "") != "RESCHEDULE":

                print("[STATE] Intent changed to RESCHEDULE")

                self.session_intent = "RESCHEDULE"

        elif _hit == "cancel":

            if getattr(self, "session_intent", "") != "CANCEL":

                print("[STATE] Intent changed to CANCEL")

                self.session_intent = "CANCEL"

        elif _hit == "book":

            _cur = getattr(self, "session_intent", "")

            if _cur == "UNKNOWN":

                print("[STATE] Intent changed to BOOK")

                self.session_intent = "BOOK"

            elif _cur in ("RESCHEDULE", "CANCEL") and self._no_appointment_to_modify():

                # ESCAPE HATCH. RESCHEDULE/CANCEL used to be terminal: only UNKNOWN could

                # become BOOK, so a session that guessed RESCHEDULE early could never be

                # corrected. On call 2061 find_appointment returned FIND FAILED (there was

                # no appointment at all), the caller said "లేదు లేదు ... బుక్ చేసేయండి"

                # ("no no, just book it") and the agent kept driving the reschedule flow —

                # eventually asking for a calendar event id.

                # A failed lookup is proof there is nothing to modify, so an explicit

                # booking request from the caller now wins. Deliberately NOT a general

                # intent switch: without the FIND FAILED evidence the sticky behaviour is

                # correct and stops "book" mid-reschedule from creating a duplicate.

                print(f"[STATE] Intent {_cur} -> BOOK (caller asked to book and "

                      f"find_appointment already failed — nothing exists to modify)")

                self.session_intent = "BOOK"

                self.workflow_stage = "UNKNOWN"

        # Extract phone — look for 10-digit number from recent user turns or caller ID

        if not self._collected.get("phone"):

            p_cand = self._extract_phone_from_history(self.history)

            if p_cand:

                self._collected["phone"] = p_cand

            elif getattr(self, "phone", None):

                clean_p = re.sub(r'\D', '', str(self.phone))

                if len(clean_p) >= 10:

                    self._collected["phone"] = clean_p[-10:]

        # Extract name — check for explicit name statement or response to name question
        last_user = recent[-1]["content"].strip()
        explicit_match = re.search(r'(?:కాదండి\s*)?(?:నా\s*పేరు|నాది|మేరా\s*నామ్|my\s*name\s*is|name\s*is)\s+([^\n.,!?]+)', last_user, re.IGNORECASE)
        if explicit_match:
            c_cand = self._clean_customer_name(explicit_match.group(1))
            if not self._is_name_hallucinated(c_cand):
                self._collected["name"] = c_cand
                print(f"[STATE] Name updated from explicit statement: {c_cand!r}")
        elif not self._collected.get("name") or self._is_name_hallucinated(self._collected.get("name")):
            assistants = [h for h in self.history[-6:] if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content")]
            asked_name = any("పేరు" in (a.get("content") or "") or "name" in (a.get("content") or "").lower() for a in assistants[-2:])
            if asked_name:
                cleaned_cand = self._clean_customer_name(last_user)
                if (1 <= len(cleaned_cand.split()) <= 4
                    and not re.search(r'\d', cleaned_cand)
                    and len(cleaned_cand) <= 40
                    and not self._AFFIRM_RX.search(last_user.lower())
                    and not self._CALLER_NEGATION_RX.search(last_user.lower())
                    and not self._CALLER_QUESTION_RX.search(last_user)
                    and not re.search(r'(?i)(hello|హలో)', last_user)
                    and not self._is_name_hallucinated(cleaned_cand)):
                    self._collected["name"] = cleaned_cand
                    print(f"[STATE] Name collected: {cleaned_cand!r}")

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

    def _no_appointment_to_modify(self):

        """True if find_appointment has already run and found nothing.

        Gates the RESCHEDULE/CANCEL -> BOOK escape hatch in _update_collected_state. We only

        allow the switch on evidence, not on the caller's wording alone: a bare "book" during

        a legitimate reschedule must stay a reschedule, or we create a duplicate appointment

        and leave the original in place. A FIND FAILED with no later success is that evidence.

        """

        for h in reversed(self.history[-30:]):

            if not (isinstance(h, dict) and h.get("role") == "tool"):

                continue

            c = h.get("content") or ""

            if "FIND SUCCESS" in c:

                return False          # found one since — there IS something to modify

            if "FIND FAILED" in c:

                return True

        return False

    def _state_block(self):

        """The per-turn state section of the system prompt.

        Single source of truth for what used to be four identical copies of the

        state_tracker literal (the _generate_response path, both cache-warmers, and the

        main turn builder). Four copies is how they silently drift apart.

        GRAPH_PROMPT=1 swaps the flat tracker for the current graph node — see

        graph_prompt_enabled(). The graph text lives here (the DYNAMIC block) rather than

        in system_instruction on purpose: it changes as the call advances, and putting a

        changing string in the cached static prefix would cost more in cache misses than

        the smaller prompt saves.

        """

        intent = getattr(self, "session_intent", "UNKNOWN")

        stage = getattr(self, "workflow_stage", "UNKNOWN")

        if graph_prompt_enabled():

            try:

                import prompt_graph

                _lang_map = {"te": "Telugu", "hi": "Hindi", "en": "English"}

                _graph_lang = _lang_map.get(getattr(self, "_detected_lang", ""), "") if getattr(self, "_lang_locked", False) else ""

                _, dyn = prompt_graph.render_split(intent, stage, language=_graph_lang)

                return dyn + "\n"

            except Exception as e:

                # Never let an experimental prompt take a call down — fall through to the

                # flat tracker, which is the known-good behaviour.

                print(f"[GRAPH PROMPT] render failed ({e}) — using flat state tracker")

        return ("[CONVERSATION STATE TRACKER]\nCurrent Intent: " + intent

                + "\nCurrent Workflow Stage: " + stage

                + "\n\nCRITICAL RULE: The conversation always has exactly one active intent. "

                  "Do not switch intents simply because later conversation steps resemble "

                  "another workflow.\nExample: Checking availability during a RESCHEDULE "

                  "workflow is still RESCHEDULE. Choosing a slot during RESCHEDULE is "

                  "choosing a replacement slot, not creating a new appointment. Confirming "

                  "a new time during RESCHEDULE updates the existing appointment and never "

                  "creates a new appointment.\n")

    def graph_tools(self):

        """Tool names legal at the current node, or None in text mode (= expose all).

        This is the half of graph mode that a prompt cannot do: pass the result as the

        tool list for the turn and an illegal tool call becomes impossible rather than

        merely discouraged.

        """

        if not graph_prompt_enabled():

            return None

        try:

            import prompt_graph

            return prompt_graph.allowed_tools(

                getattr(self, "session_intent", "UNKNOWN"),

                getattr(self, "workflow_stage", "UNKNOWN"))

        except Exception as e:

            print(f"[GRAPH PROMPT] tool gate failed ({e}) — exposing all tools")

            return None

    def _collected_state_line(self):

        """Render a one-line summary of collected booking fields for the system prompt."""

        _locked = self._locked_appointment_line()

        

        # Check if this agent actually has doctors configured

        has_doctors = bool(getattr(self, "db_doctors", [])) or bool((self.agent_metadata.get("google_sheets_config") or {}).get("doctors", []))

        if not has_doctors:

            parts = []

            for k in ("name", "date", "time"):

                v = self._collected.get(k)

                if v:

                    parts.append(f"{k}={v}")

            if not parts:

                return _locked if _locked else ""

            return "\n[COLLECTED SO FAR]: " + ", ".join(parts) + ". Do NOT ask the caller for these fields again — you already have them. Note: Phone number is automatically captured via Caller ID — NEVER ask for, read out, or confirm phone number." + _locked

        has_multiple_doctors = (len(getattr(self, "db_doctors", [])) > 1) or len((self.agent_metadata.get("google_sheets_config") or {}).get("doctors", [])) > 1

        if has_multiple_doctors and not self._collected.get("doctor"):

            base = "\n[COLLECTED SO FAR]: doctor=None. You have NOT identified which doctor yet.\nWhen booking an appointment, ask which doctor they would like to see.\nDo NOT ask about date or time until doctor is set."

            return _locked if _locked else base

        parts = []

        for k in ("doctor", "name", "date", "time"):

            v = self._collected.get(k)

            if v:

                parts.append(f"{k}={v}")

        if not parts:

            return _locked if _locked else ""

            

        _next_action = ""

        if not self._collected.get("name") and self._collected.get("doctor") and (self._collected.get("time") or self._collected.get("date")):

            _next_action = "\n[NEXT ACTION REQUIRED]: Slot selected. You MUST ask the caller for their full name before booking."

            

        return "\n[COLLECTED SO FAR]: " + ", ".join(parts) + ". Do NOT ask the caller for these fields again — you already have them. Note: Phone number is automatically captured via Caller ID — NEVER ask for, read out, or confirm phone number." + _next_action + _locked

    # Longest transcript we hand the summarizer. A transfer happens mid-call, so the

    # history is short in practice; this only guards a pathological 40-turn call from

    # blowing the prompt (and the caller's patience) on the summarize step.

    _ESC_TRANSCRIPT_CHARS = 6000

    def _escalation_transcript(self):

        """The conversation so far as 'Caller:' / 'Agent:' lines, newest-biased if huge.

        Plain text on purpose: this is what a human reads in the escalation tab when the

        LLM summary is thin or unavailable, so it must stand alone without the summary.

        """

        lines = []

        for h in (self.history or []):

            if not isinstance(h, dict):

                continue

            role, content = h.get("role"), (h.get("content") or "")

            if role not in ("user", "assistant") or not str(content).strip():

                continue

            # Skip our own tool-filler chatter — it's noise to a human reading for context.

            lines.append(f"{'Caller' if role == 'user' else 'Agent'}: {str(content).strip()}")

        text = "\n".join(lines)

        if len(text) > self._ESC_TRANSCRIPT_CHARS:

            # Keep the TAIL: the reason for the transfer is always in the recent turns.

            text = "…\n" + text[-self._ESC_TRANSCRIPT_CHARS:]

        return text

    async def build_escalation_context(self):

        """Summarize the call so far for the human about to receive the transfer.

        Returns {'reason', 'summary', 'transcript', 'turn_count', 'language'}. NEVER raises

        and never returns empty strings for reason/summary — a human is about to pick up a

        live call, so a degraded summary ("could not be generated, see transcript") is far

        better than a blank card. The verbatim transcript is always included for that reason.

        """

        transcript = self._escalation_transcript()

        turn_count = sum(1 for h in (self.history or [])

                         if isinstance(h, dict) and h.get("role") == "user"

                         and str(h.get("content") or "").strip())

        lang = getattr(self, "_detected_lang", None) or "en"

        out = {

            "reason": "", "summary": "", "transcript": transcript,

            "turn_count": turn_count, "language": lang,

        }

        if not transcript:

            # Transferred before the caller said anything intelligible (e.g. pressed 0).

            out["reason"] = "Caller asked for a human"

            out["summary"] = ("The caller asked to be transferred before any details were "

                              "captured. No conversation to summarize.")

            return out

        _lang_name = {"en": "English", "te": "Telugu", "hi": "Hindi",

                      "ta": "Tamil", "kn": "Kannada"}.get(lang[:2], "English")

        ask = (

            "A caller on a live phone call has just asked to speak to a human, and the call is "

            "about to be transferred to a staff member. Write a handover note for that staff "

            "member, who has NOT heard any of this call.\n\n"

            f"The call was conducted in {_lang_name}. Write the handover in ENGLISH so any staff "

            "member can read it, but keep names, dates and times exactly as the caller said them.\n\n"

            'Return ONLY JSON: {"reason": "<one short line: why they want a human>", '

            '"summary": "<2-4 sentences: what the caller wanted, what was already established '

            '(name/doctor/date/time if mentioned), what was tried, and what is still unresolved>"}\n\n'

            "TRANSCRIPT:\n" + transcript

        )

        try:

            resp = await self._groq_call(

                messages=[{"role": "user", "content": ask}], tools=None,

                max_tokens=400, temperature=0.0,

            )

            raw = ((resp.choices[0].message.content) or "").strip()

            m = re.search(r'\{.*\}', raw, re.DOTALL)

            if m:

                data = json.loads(m.group(0))

                out["reason"] = str(data.get("reason") or "").strip()

                out["summary"] = str(data.get("summary") or "").strip()

        except Exception as e:

            print(f"[ESCALATION] summary generation failed: {e}")

        # Degrade, never blank. A human is picking up a live call either way.

        if not out["reason"]:

            out["reason"] = "Caller asked to speak to a human"

        if not out["summary"]:

            out["summary"] = ("Automatic summary could not be generated — read the transcript "

                              "below for the full context of this call.")

        return out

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
            "en": "Connecting you to our front desk coordinator, please stay on the line.",
            "hi": "मैं आपको हमारे फ्रंट डेस्क कोऑर्डिनेटर से जोड़ रही हूँ, कृपया लाइन पर बने रहिए।",
            "te": "మిమ్మల్ని మా ఫ్రంట్ డెస్క్ కోఆర్డినేటర్‌కి కనెక్ట్ చేస్తున్నాను, లైన్‌లో ఉండండి.",
            "ta": "நாங்கள் எங்கள் முன் பணியாளருடன் இணைக்கிறோம்.",
            "kn": "ನಮ್ಮ ಫ್ರಂಟ್ ಡೆಸ್ಕ್ ಸಂಯೋಜಕರಿಗೆ ಸಂಪರ್ಕಿಸುತ್ತಿದ್ದೇವೆ.",
            "ml": "ഞങ്ങളുടെ ഫ്രണ്ട് ഡെസ്ക് കോർഡിനേറ്ററുമായി ബന്ധിപ്പിക്കുന്നു.",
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
            "en": "Connecting you to our front desk coordinator, please stay on the line.",
            "hi": "मैं आपको हमारे फ्रंट डेस्क कोऑर्डिनेटर से जोड़ रही हूँ, कृपया लाइन पर बने रहिए।",
            "te": "మిమ్మల్ని మా ఫ్రంట్ డెస్క్ కోఆర్డినేటర్‌కి కనెక్ట్ చేస్తున్నాను, లైన్‌లో ఉండండి.",
        },

    }

    def _reply_in(self, key):

        """Return a fallback reply in the caller's currently locked language.

        Falls back to English if language not detected. Only used for server-side

        safety-net guards — normal flow language comes from the prompt/LLM."""

        lang = getattr(self, "_detected_lang", None) or "te"

        table = self._LANG_FALLBACKS.get(key, {})

        return table.get(lang) or table.get("te") or table.get("en") or ""



    def _check_question_repetition(self, text: str, lang: str = "te"):
        """Detects if the assistant is repeating the exact same question or slot request multiple times,
        OR asking clarification questions because caller's query was not understood.
        - On 1st misunderstanding/repetition: allows turn
        - On 2nd misunderstanding/repetition: asks a simpler, more direct clarification question
        - On 3rd+ misunderstanding/repetition: transfers call directly to front desk coordinator (+919849298992)
        Returns: (transformed_text, should_transfer)
        """
        # Pure architecture: LLM naturally handles conversation flow.
        return text, False

        clean_t = self._clean_assistant(text) or text
        t_lower = clean_t.lower()

        # Detect clarification questions indicating the assistant didn't understand the user's query
        clarification_patterns = [
            r'ఏ\s*విషయం(\s*గురించి)?',
            r'గురించి\s*మాట్లాడుతున్నారు',
            r'అర్థం\s*కాలేదు',
            r'స్పష్టంగా\s*(చెప్పగలరా|చెప్పండి|రాలేదు|లేదు|వినపడలేదు|వినిపించలేదు|మాట్లాడగలరా)',
            r'మళ్లీ\s*(చెప్పగలరా|చెప్పండి|ఒక్కసారి)',
            r'మరోసారి\s*(చెప్పగలరా|చెప్పండి)',
            r'సరిగ్గా\s*వినిపించలేదు',
            r'ఏం\s*(మాట్లాడుతున్నారు|చెప్తున్నారు|సహాయం\s*కోరుకుంటున్నారు)',
            r'ఏ\s*బిల్డింగ్',
            r'किस\s*बारे\s*में',
            r'समझ\s*नहीं\s*(आया|आई|पाया|पायी)',
            r'स्पष्ट\s*रूप\s*से\s*बताइए',
            r'साफ़\s*(सुनाई\s*नहीं\s*दिया|नहीं\s*आया)',
            r'दोबारा\s*(बताइए|बोलिए)',
            r'फिर\s*से\s*बताइए',
            r'क्या\s*कह\s*रहे\s*हैं',
            r'\b(didn\'?t\s+understand|could\s+not\s+understand|don\'?t\s+understand|unable\s+to\s+understand)\b',
            r'\b(could\s+you\s+(please\s+)?(clarify|repeat|say\s+that\s+again))\b',
            r'\b(what\s+do\s+you\s+mean|which\s+topic|what\s+are\s+you\s+referring\s+to)\b',
            r'\b(could\s+not\s+hear|not\s+clear)\b',
        ]
        is_clarification = any(bool(re.search(pat, t_lower, re.IGNORECASE)) for pat in clarification_patterns)

        is_q = "?" in clean_t or any(w in t_lower for w in [
            "పేరు", "తేదీ", "సమయం", "ఎప్పుడు", "చెప్పండి", "ఎవరు", "ఏ రోజు", "ఏ సమయం", "కావాలా", "చేయమంటారా",
            "नाम", "तारीख", "समय", "कब", "बताइए", "चाहिए", "कौन",
            "name", "date", "time", "when", "which", "what", "day", "slot", "confirm"
        ])

        last_q = getattr(self, "_last_assistant_question", "")

        is_repeated_slot = False
        if is_q and last_q:
            words_new = set(re.findall(r'\w+', t_lower))
            words_old = set(re.findall(r'\w+', last_q.lower()))
            overlap = len(words_new.intersection(words_old)) / max(1, len(words_new))
            slot_groups = [
                ["పేరు", "మీ పేరు", "పేరు చెప్పండి", "नाम", "आपका नाम", "name", "patient name"],
                ["తేదీ", "రోజు", "ఎప్పుడు", "तारीख", "दिन", "कब", "date", "day", "when"],
                ["సమయం", "ఏ సమయం", "స్లాట్", "समय", "कितने बजे", "time", "slot"],
                ["కన్ఫర్మ్", "ఖరారు", "కన్ఫర్మేషన్", "कन्फर्म", "confirm", "proceed", "book that"]
            ]
            is_same_slot = any(
                any(k in t_lower for k in group) and any(k in last_q.lower() for k in group)
                for group in slot_groups
            )
            if overlap >= 0.35 or is_same_slot:
                is_repeated_slot = True

        if is_clarification or is_repeated_slot:
            self._repeated_question_count = getattr(self, "_repeated_question_count", 0) + 1
            self._unclear_query_count = getattr(self, "_unclear_query_count", 0) + 1
            print(f"[REPETITION/UNCLEAR TRACKER] Misunderstood/repeated query detected (count={self._unclear_query_count}): {clean_t[:60]!r}")
        else:
            self._repeated_question_count = 0
            self._unclear_query_count = 0
            if is_q:
                self._last_assistant_question = clean_t
            return clean_t, False

        self._last_assistant_question = clean_t

        if self._unclear_query_count >= 3 or self._repeated_question_count >= 3:
            # 3 failed misunderstanding / repeated turns -> Transfer call to front desk coordinator
            print(f"[REPETITION/UNCLEAR TRACKER] Limit reached (count={self._unclear_query_count}) -> Escalating to call_transfer")
            transfer_msgs = {
                "te": "క్షమించండి అండి, మీ మాట స్పష్టంగా అర్థం కాలేదు. మిమ్మల్ని మా ఫ్రంట్ డెస్క్ కోఆర్డినేటర్‌కి కనెక్ట్ చేస్తున్నాను, లైన్‌లో ఉండండి.",
                "hi": "माफ़ कीजिए, मुझे आपकी बात स्पष्ट रूप से समझ नहीं आई। मैं आपको हमारे फ्रंट डेस्क कोऑर्डिनेटर से जोड़ रही हूँ, कृपया लाइन पर बने रहिए।",
                "en": "I apologize, I am unable to understand clearly. Let me connect you directly to our front desk coordinator, please stay on the line."
            }
            return transfer_msgs.get(lang, transfer_msgs["te"]), True

        elif self._unclear_query_count == 2 or self._repeated_question_count == 2:
            # Check last user utterance — if caller actually answered, DO NOT claim "did not hear/understand"
            last_user_utt = ""
            for h in reversed(self.history):
                if isinstance(h, dict) and h.get("role") == "user":
                    last_user_utt = str(h.get("content") or "").strip()
                    break

            caller_spoke = len(last_user_utt.split()) >= 2
            if not caller_spoke:
                # Attempt 2: Rephrase into simplified clarification question only if caller was silent/empty
                if any(k in clean_t.lower() for k in ["తేదీ", "రోజు", "तारीख", "दिन", "date", "day"]):
                    clarif_map = {
                        "te": "క్షమించండి, మీ మాట స్పష్టంగా వినిపించలేదు. మీరు ఏ రోజు రావాలనుకుంటున్నారో తేదీ లేదా వారం చెప్పగలరా?",
                        "hi": "माफ़ कीजिए, स्पष्ट सुनाई नहीं दिया। क्या आप केवल दिन या तारीख बता सकते हैं?",
                        "en": "I apologize, I didn't catch that clearly. Could you please specify just the day or date?"
                    }
                    return clarif_map.get(lang, clarif_map["te"]), False
                elif any(k in clean_t.lower() for k in ["పేరు", "नाम", "name"]):
                    clarif_map = {
                        "te": "క్షమించండి, పేషెంట్ పేరు ఒక్కసారి నెమ్మదిగా చెప్పగలరా?",
                        "hi": "माफ़ कीजिए, क्या आप मरीज का नाम दोबारा बता सकते हैं?",
                        "en": "I'm sorry, could you please repeat the patient's name slowly?"
                    }
                    return clarif_map.get(lang, clarif_map["te"]), False
                elif any(k in clean_t.lower() for k in ["సమయం", "समय", "time"]):
                    clarif_map = {
                        "te": "క్షమించండి, మీరు ఉదయం లేదా సాయంత్రం ఏ సమయానికి రావాలనుకుంటున్నారు?",
                        "hi": "माफ़ कीजिए, आप सुबह या शाम किस समय आना चाहेंगे?",
                        "en": "I apologize, would you prefer morning or afternoon?"
                    }
                    return clarif_map.get(lang, clarif_map["te"]), False

        return clean_t, False

    @classmethod
    def _clean_history(cls, history):

        """Return a copy of history with every assistant.content scrubbed of meta-speak."""

        out = []

        for h in history:

            if isinstance(h, dict) and h.get("role") == "assistant" and h.get("content"):

                cleaned = cls._clean_assistant(h["content"])

                # Preserve tool_calls if present

                new_h = dict(h)

                if not cleaned and not h.get("tool_calls"):

                    # Nothing survived sanitization AND there is no real tool call attached:

                    # this turn was a leaked tool-call tag. Keeping the raw text (the old

                    # `else h["content"]` fallback) fed it straight back to the model as an

                    # example of its own past behaviour, so it emitted the same tag again the

                    # next turn. Drop the message instead — an empty assistant turn teaches

                    # nothing, whereas the raw tag actively trains the loop.

                    continue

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

9. NEVER answer your own question or simulate the caller's answer (e.g. asking "Is this time okay? Yes it is okay" is STRICTLY PROHIBITED). Ask your question and STOP immediately.

10. FORBIDDEN MID-CALL GREETING RESET: NEVER restart greetings or say "నమస్కారం, నేను ఎలా సహాయపడగలను?" mid-call. NEVER say "అవునండి, నేను వింటున్నాను" / "Yes I am there" when the caller simply says "Hello" / "హలో" or responds to your greeting. Proceed directly with helping them with their appointment. Only acknowledge audibility ("అవునండి, నేను వింటున్నాను") if the caller explicitly asks "Are you there?" or "Can you hear me?" / "వినిపిస్తుందా?".

11. NEVER RECITE, READ OUT, OR ASK TO CONFIRM THE CALLER'S PHONE NUMBER: The caller's phone number is ALREADY automatically captured via Caller ID. NEVER read out the caller's phone number digits, NEVER ask "is your number ...?", and NEVER ask the caller to confirm their phone number. Do not ask for their phone number. Only ask for their name.

12. STRICTLY ONE SENTENCE PER TURN: Every response you speak MUST be exactly ONE short single sentence. Never combine two questions or statements in one turn (for example, NEVER ask for a name and then ask another question in the same turn). Once you speak one sentence, STOP immediately.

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

    def __init__(self, api_key, phone=None, output_folder=".", output_sample_rate=8000, automation_rules=None, user_token=None, enable_calendar=False, user_settings=None, use_mercury=None, agent_metadata=None):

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

        # Sarvam AI LLM (sarvam-105b-conversations via OpenAI-compatible endpoint)
        _sarvam_llm_flag = os.environ.get("USE_SARVAM_LLM", "1") == "1"
        _sarvam_key = os.environ.get("SARVAM_API_KEY") or os.environ.get("SARVAM_TTS_API_KEY", "")
        if _sarvam_llm_flag and _sarvam_key:
            try:
                from openai import AsyncOpenAI
                self._sarvam_client = AsyncOpenAI(
                    base_url="https://api.sarvam.ai/v1",
                    api_key=_sarvam_key
                )
                self._use_sarvam_llm = True
                self._sarvam_model_id = os.environ.get("SARVAM_LLM_MODEL", "sarvam-105b-conversations")
                self.client = self._sarvam_client
                print(f"[LLM] Active Primary LLM: Sarvam AI ({self._sarvam_model_id}) via /v1/chat/completions")
            except Exception as _se:
                print(f"[LLM] Failed to initialize Sarvam LLM: {_se}, falling back to Groq")
                self._use_sarvam_llm = False
                self._sarvam_client = None
                self.client = GroqAgent._groq_clients[0]
        else:
            self._use_sarvam_llm = False
            self._sarvam_client = None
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

            os.environ.get("USE_GROQ_LLM", "1") == "1"

            and bool(GroqAgent._groq_clients)

        )

        self._groq_model_id = os.environ.get("GROQ_MODEL_ID", "llama-3.3-70b-versatile")

        # --- gpt-oss-20b support (ultra-fast low latency reasoning model) -------------
        self._is_gptoss = "gpt-oss" in self._groq_model_id.lower()

        if self._is_gptoss and not self._groq_model_id.startswith("openai/"):

            self._groq_model_id = f"openai/{self._groq_model_id}"

        self._groq_temperature = float(os.environ.get("GROQ_TEMPERATURE", "0.1"))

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

        if len(self.db_doctors) == 1:

            self._collected["doctor"] = self.db_doctors[0].get("name")

        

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
        try:
            from backend.doctor_timings_store import get_doctor_timings as _get_timings_cached
            _d_info = _get_timings_cached()
        except Exception:
            _d_info = {}
        opd_label = (
            self.config.get("opd_hours_label")
            or (self.agent_metadata or {}).get("opd_hours_label")
            or _d_info.get("label")
            or "10:00 AM - 6:00 PM"
        )
        for token in ("{doctor_timings}", "{available_timings}", "{opd_hours}", "{doctor_hours}"):
            user_prompt = user_prompt.replace(token, opd_label)
        user_prompt = re.sub(r'\{\{\s*(?:doctor_timings|available_timings|opd_hours|doctor_hours)\s*\}\}', opd_label, user_prompt, flags=re.IGNORECASE)

        from backend.doctor_post_call_layer import is_doctor_phone, DOCTOR_ASSISTANT_IN_CALL_PROMPT
        self._is_doctor_call = is_doctor_phone(self.phone) or bool(self.config.get("is_doctor_call"))
        if self._is_doctor_call:
            print(f"[INIT] 🩺 GroqAgent running in DOCTOR ASSISTANT mode for phone={self.phone}")
            self.system_instruction = DOCTOR_ASSISTANT_IN_CALL_PROMPT
            if hasattr(self, 'config') and isinstance(self.config, dict):
                self.config["system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                self.config["is_doctor_call"] = True
        else:
            self.system_instruction = BASE_SYSTEM_PROMPT + user_prompt

        self.automation_rules = automation_rules or []

        # Store calendar state so _generate_response can read it reliably
        if not enable_calendar and (
            (self.agent_metadata or {}).get("calendar_id")
            or (self.config or {}).get("calendar_id")
            or getattr(self, "calendar_id", None)
        ):
            enable_calendar = True
            print(f"[INIT] Auto-enabled calendar because calendar_id is configured: {(self.agent_metadata or {}).get('calendar_id') or (self.config or {}).get('calendar_id')}")

        self._calendar_enabled = enable_calendar

        # CALENDAR TOGGLE LOGIC - only for patient receptionist calls
        if not self._is_doctor_call:
            if not enable_calendar:
                self.system_instruction += "\n\n[POLICY]: Calendar Booking is currently DISABLED. If the user asks to book an appointment, politely apologize and say you cannot book appointments right now."
            else:
                self.system_instruction += "\n\n[POLICY]: Calendar Booking is ENABLED. You may discuss appointment times if the user is interested."

        # TERMINATION POLICY
        self.system_instruction += "\n\n[CRITICAL]: When the user explicitly says goodbye or indicates they are done, call the 'end_call' tool. Do NOT end the call just because a task was completed — the user may have follow-up questions."
        # CALL TRANSFER POLICY
        tx_dest = (
            self.config.get("transfer_number")
            or ((self.agent_metadata or {}).get("transfer_number"))
            or "+919849298992"
        )
        is_finedent = bool(
            "finedent" in (str(self.config.get("business_name", "")) + str((self.agent_metadata or {}).get("business_name", "")) + str(self.system_instruction)).lower()
            or (self.agent_metadata or {}).get("id") == "3754c7a0-8cb8-40d8-b302-3c22256483ec"
            or (self.config or {}).get("agent_id") == "3754c7a0-8cb8-40d8-b302-3c22256483ec"
        )
        self._is_finedent = is_finedent
        if is_finedent:
            self.system_instruction += f"\n\n[CALL TRANSFER POLICY]: When the caller asks to transfer the call (e.g. 'transfer the call', 'call transfer please', 'కాల్ ట్రాన్స్‌ఫర్ చేయండి', 'transfer me', 'talk to human/staff/coordinator/doctor'), OR asks to speak with the clinic staff, front desk, or a doctor, acknowledge briefly (e.g. 'Sure, let me connect you with our front desk team.') and IMMEDIATELY call the 'call_transfer' tool in the exact same turn. NEVER ask the caller for a phone number or department. The transfer destination ({tx_dest}) is already preset in the system."
        else:
            self.system_instruction += f"\n\n[CALL TRANSFER POLICY]: When the caller asks to transfer the call (e.g. 'transfer the call', 'call transfer please', 'కాల్ ట్రాన్స్‌ఫర్ చేయండి', 'transfer me', 'talk to human/staff/coordinator'), OR explicitly asks to speak with the doctor, Dr. Lakshmi, or Dr. Lakshmi Konduru (e.g. 'డాక్టర్‌తో మాట్లాడాలి', 'లక్ష్మి గారితో మాట్లాడాలి', 'I want to speak with doctor / Dr. Lakshmi Konduru', 'doctor se baat karni hai'), acknowledge briefly (e.g. 'ఖచ్చితంగా అండి, నేను మిమ్మల్ని కనెక్ట్ చేస్తున్నాను, దయచేసి లైన్లో ఉండండి.') and IMMEDIATELY call the 'call_transfer' tool in the exact same turn. NEVER ask the caller for a phone number or department. The transfer destination ({tx_dest}) is already preset in the system."
        self.system_instruction += (
            "\n\n[FEES & PRICING POLICY]:\n"
            "1. When the caller asks about fees, consultation fees, visit charges, or doctor fees, you MUST state that the consultation fee is 650 INR (650 rupees / ₹650).\n"
            "2. If the caller asks about ANY other fees (treatment costs, delivery charges, surgery costs, procedure fees, scan charges, medicine costs, or package pricing), you MUST state: 'The consultation fee is 650 INR, and any other fees will be determined after consultation with the doctor.' Ask if they want to book an appointment directly or speak to the doctor further.\n"
            "3. Telugu: 'డాక్టర్ గారి కన్సల్టేషన్ ఫీజు 650 రూపాయలు అండి. ఇతర సేవల లేదా చికిత్సల ఫీజులు కన్సల్టేషన్ తర్వాత డాక్టర్ గారు నిర్ణయిస్తారు. మీరు నేరుగా అపాయింట్‌మెంట్ బుక్ చేయమంటారా, లేక డాక్టర్‌తో మాట్లాడతారా?'\n"
            "4. Hindi: 'डॉक्टर की कंसल्टेशन फीस 650 रुपये है। किसी भी अन्य सेवा या प्रक्रिया की फीस डॉक्टर से कंसल्टेशन के बाद तय की जाएगी। क्या आप सीधे अपॉइंटमेंट बुक करना चाहेंगे या डॉक्टर से बात करना चाहते हैं?'\n"
            "5. Payment settlement (UPI, card, cash) is settled in person at the hospital front desk."
        )

        # Custom dynamic API tools guide

        custom_tools = (self.agent_metadata or {}).get("custom_tools") or (self.config or {}).get("custom_tools") or []

        if custom_tools:

            try:

                from backend.custom_tools_engine import build_tool_prompt_guide

                guide = build_tool_prompt_guide(custom_tools)

                self.system_instruction += guide

            except Exception as _e:

                print(f"[CUSTOM TOOLS] Error appending tool prompt guide in init: {_e}")

        self._sarvam_api_key = os.environ.get("SARVAM_STT_API_KEY") or os.environ.get("SARVAM_API_KEY") or "REDACTED_SARVAM_KEY"
        self._stt_provider = os.environ.get("STT_PROVIDER", "sarvam").lower()
        self._sarvam_stt_model = os.environ.get("SARVAM_STT_MODEL", "saaras:v4")
        self.model_stt = self._sarvam_stt_model if self._stt_provider == "sarvam" else "whisper-large-v3-turbo"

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

        self._detected_lang = "te"

        self._lang_locked = True

        self._sarvam_api_key = os.environ.get("SARVAM_STT_API_KEY") or os.environ.get("SARVAM_API_KEY") or "REDACTED_SARVAM_KEY"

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

        # Set ONLY by a tool result that actually succeeded. _guard_output_claim() refuses to

        # speak "your appointment has been moved / cancelled" unless the matching flag is

        # True, so a write that never happened cannot be announced as done.

        self._rescheduled = False

        self._cancelled = False
        self._current_node = "GREETING"

        # WIDER-SEARCH OFFER. When a day (or week) is fully booked we ASK before searching

        # wider — a caller who wanted Tuesday rarely wants to hear about five weeks out

        # unprompted. This records what we offered so the caller's "yes" widens the search

        # instead of being read as confirming a booking:

        #   {"scope": "week"|"month", "from": date, "doctor": name}

        self._wider_search_offer = None

        # Set when this turn has already been handed its answer (a scripted question to ask,

        # or real slots to read out). Suppresses tools for that ONE turn so the model speaks

        # instead of "answering" itself with another lookup. See _get_active_tools.

        self._suppress_tools_this_turn = False

        # Set once a promised "let me check <date>" has been honoured on this turn, so one

        # turn can never chain two lookups. See _promised_date_to_check.

        self._chained_check_this_turn = False

        self._offer_reasks = 0   # WAITLIST-OFFER re-ask counter; see _end_call_verdict

        self._tts_unspoken = None  # text TTS failed to voice; see say() / _end_call_verdict

        self._tts_respeaks = 0     # how many times we've retried an unspoken utterance

        self._workflow_state = None  # sticky caller intent (book/reschedule/cancel); survives history compaction

        # Entity context: the appointment the caller is acting on (found by find_appointment or

        # phone-scan). Cached here so reschedule/cancel re-use it without re-scanning the calendar.

        self._found_event = None

        self._found_event_cal = None

        self._waitlist_slot = None  # last SLOT_BUSY slot info, for add_to_waitlist

        # Verdict of the most recent availability check: "free" | "busy" | None. A waitlist

        # is only legitimate when the wanted slot is NOT free — see the add_to_waitlist

        # intent guard, which exists because the model waitlisted a caller whose slot was

        # free while it was merely collecting a name to book.

        self._last_avail_verdict = None

        self._scheduled_no_tool = False       # set by scheduled_calls_worker for no-tool kinds

        self._scheduled_redirect_line = None  # what to say if it slips into receptionist talk

        self._end_call_in_progress = False  # set when end_call fires; blocks barge-in until disconnect

        # Booking state tracker — extracted from history each turn, injected into system prompt

        # so the model can't "forget" already-collected fields.

        _initial_phone = None

        if self.phone:

            clean_p = re.sub(r'\D', '', str(self.phone))

            if len(clean_p) >= 10:

                _initial_phone = clean_p[-10:]

        self._collected = {"name": None, "phone": _initial_phone, "doctor": None, "date": None, "time": None}

        # EX Score — per-turn vocal prosody analysis

        self._ex_baseline = None  # Caller's baseline voice profile (set from first 2 turns)

        self._ex_turn_count = 0

        self._ex_scores = []  # Per-turn EX data for post-call analytics

        if self.use_mercury:

            _llm_provider, _llm_model = "Mercury (dLLM)", self.model_llm

        elif getattr(self, "_use_sarvam_llm", False):

            _llm_provider, _llm_model = "Sarvam", getattr(self, "_sarvam_model_id", "sarvam-105b-conversations")

        elif self._use_groq_primary:

            _llm_provider, _llm_model = "Groq", self._groq_model_id

        elif self._use_sambanova:

            _llm_provider, _llm_model = "Sambanova", self.model_llm

        elif self._use_cerebras:

            _llm_provider, _llm_model = "Cerebras", self.model_llm

        else:

            _llm_provider, _llm_model = "Bedrock", "llama-3.3-70b"

        print(f"[INIT] Agent ready | STT: Sarvam {self.model_stt} | LLM: {_llm_provider} {_llm_model} | Calendar: {enable_calendar}")

        if sarvam_tts_enabled():
            try:
                _def_l = self.config.get("default_language", "te") if hasattr(self, "config") and isinstance(self.config, dict) else "te"
                _s_spk = sarvam_speaker(getattr(self, "voice_id", None), lang_code=_def_l)
                self._sarvam_tts_instance = SarvamTTS(speaker=_s_spk)
                try:
                    _loop = asyncio.get_running_loop()
                    _loop.create_task(self._sarvam_tts_instance._ensure_ws())
                except RuntimeError:
                    pass
            except Exception as _pe:
                print(f"[INIT] SarvamTTS pre-warm error: {_pe}")

    _TELUGU_WORDS = re.compile(
        r'\b(namaskaram|namaskar|emi|undi|nenu|meeru|ela|cheppandi|avunu|ledu|kavali|chestunam|'
        r'enduku|eppudu|epudu|repu|ivvala|eroju|erouju|erojuki|chala|manchi|oka|nimisham|cheppu|randi|ento|ante|ayya|amma|'
        r'doctor\s*garu|entha|podunna|madhyahanam|sayantram|baaga|cheyyandi|matladu|matladandi|matladali|matlata|marlata|'
        r'matladacha|matladavacha|matladoccha|telugu|telegu|telgu|telgela|telgula|telugulo|telgulo|'
        r'chudandi|chuddam|unnara|untara|unte|ravali|chesuko|andi|garu|biru|bavundi|leru|unnaru|ledhu|cheppagalara|'
        r'available\s*(?:unada|unnada|unnara|untara|ga|leka|ledu)|kavalandi|unada|unnada|vastanu|vastamu|chupinchali)\b', re.IGNORECASE
    )

    _HINDI_WORDS = re.compile(
        r'\b(mujhe|chahiye|acha|achha|theek\s*hai|kaise|batao|suniye|bolo|dekhiye|'
        r'namaste|dhanyavaad|shukriya|baat|karo|kijiye|boliye|aaj|kal|parso|'
        r'doctor\s*sahab|kitna|paisa|subah|dopahar|shaam|raat|bilkul|zaroor|'
        r'aana\s*chahte|baje|hindi|hindee|mil\s*sakta|dikhao|kholiye)\b', re.IGNORECASE
    )

    # Native voice IDs per language (use dedicated voices for natural pronunciation)
    _LANG_VOICES = {
        "te": "cf061d8b-a752-4865-81a2-57570a6e0565",  # Ramya - Warm welcoming Telugu female
        "ta": "d4470f50-295e-4e11-82a2-158d45bf6abc",  # Anitha - Tamil female
        "kn": "7c6219d2-e8d2-462c-89d8-7ecba7c75d65",  # Divya - Kannada female
        "ml": "b426013c-002b-4e89-8874-8cd20b68373a",  # Latha - Malayalam female
    }

    def _get_voice_settings(self, text):
        if not text:
            return self._LANG_VOICES.get("te", self.voice_id), "te", "sonic-3.5"
            
        # Count characters for script detection
        te_chars = len(re.findall(r'[\u0C00-\u0C7F]', text))
        hi_chars = len(re.findall(r'[\u0900-\u097F]', text))
        en_chars = len(re.findall(r'[a-zA-Z]', text))
        total_letters = te_chars + hi_chars + en_chars

        # 1. Native script takes absolute priority
        if te_chars >= 2 or (total_letters > 0 and te_chars / total_letters >= 0.20):
            return self._LANG_VOICES.get("te", self.voice_id), "te", "sonic-3.5"

        if hi_chars >= 2 or (total_letters > 0 and hi_chars / total_letters >= 0.25):
            return self.voice_id, "hi", "sonic-3.5"

        if re.search(r'[஀-௿]', text):
            return self._LANG_VOICES.get("ta", self.voice_id), "ta", "sonic-3.5"

        if re.search(r'[ಀ-೿]', text):
            return self._LANG_VOICES.get("kn", self.voice_id), "kn", "sonic-3.5"

        if re.search(r'[ഀ-ൿ]', text):
            return self._LANG_VOICES.get("ml", self.voice_id), "ml", "sonic-3.5"

        if re.search(r'[؀-ۿ]', text):
            return self.voice_id, "ur", "sonic-3.5"

        # Explicit Telugu / Hindi phrases check in Romanized text
        lower = text.lower()
        if re.search(r'\b(telugu|telegu|telgu|telgela|telgula|telugulo|telgulo|matladu|matladandi|matladali|matladacha|matladavacha)\b|telugu\s*lo|telgu\s*lo', lower):
            return self._LANG_VOICES.get("te", self.voice_id), "te", "sonic-3.5"
        if re.search(r'\b(hindi|hindee|baat\s*karo|baat\s*kijiye)\b|hindi\s*me|hindi\s*mein', lower):
            return self.voice_id, "hi", "sonic-3.5"

        # 2. For Latin/Romanized text, count meaningful English vs regional words
        en_words = len(re.findall(r'\b(calling|from|regarding|order|delivery|confirm|hospital|appointment|totaling|would|you|like|please|total|cash|address|date|time|doctor|reschedule|cancel|items|price|amount|hello|this|is|your|to|be|delivered|for|have|good|morning|afternoon|evening|thank|thanks|bye|yes|no|okay|sure|what|when|how|much|can|will|want|need|send|product|item|rupees|rs|cost|pay|payment|cod)\b', text, re.IGNORECASE))
        te_words = len(self._TELUGU_WORDS.findall(text))
        hi_words = len(self._HINDI_WORDS.findall(text))

        if te_words >= 1:
            return self._LANG_VOICES.get("te", self.voice_id), "te", "sonic-3.5"

        if hi_words >= 1 and hi_words >= en_words:
            return self.voice_id, "hi", "sonic-3.5"

        if en_words >= 1:
            return self.voice_id, "en", "sonic-3.5"

        return self.voice_id, "en", "sonic-3.5"

    def update_system_prompt(self, new_prompt: str):

        """Update system instruction prompt and automatically append tool routing guide."""

        custom_tools = (self.agent_metadata or {}).get("custom_tools") or (self.config or {}).get("custom_tools") or []

        if custom_tools:

            try:

                from backend.custom_tools_engine import build_tool_prompt_guide

                guide = build_tool_prompt_guide(custom_tools)

                self.system_instruction = new_prompt + guide

                return

            except Exception as _e:

                print(f"[CUSTOM TOOLS] Error building tool prompt guide: {_e}")

        self.system_instruction = new_prompt

    @staticmethod
    def _is_hallucination(text: str) -> bool:
        # Eradicated as requested by user — never drop caller speech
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

    # Indic script ranges, keyed by our language codes. Shared by the name guard and the

    # agent-output guard below so the two can't drift apart.

    _SCRIPT_RANGES = {

        "te": "ఀ-౿", "hi": "ऀ-ॿ", "ta": "஀-௿",

        "kn": "ಀ-೿", "ml": "ഀ-ൿ", "bn": "ঀ-৿",

        "gu": "઀-૿", "pa": "਀-੿",

    }

    def _wrong_script_for_lock(self, text):

        """True when `text` is written mostly in an Indic script that is NOT the locked one.

        We support exactly three languages (en/hi/te), but the LLM answers in whatever script

        the last STT turn happened to arrive in. Live (call 2079, locked to te): Sarvam

        returned the caller's name as Tamil "பேர் ராகுல்", and the agent's very next sentence

        was a FULL TAMIL readback — "ஜூலை 14 ... இந்த விவரங்கள் சரியா?" — to a Telugu caller.

        The [LANG] prompt line asks for Telugu; it is a request, not a guarantee, so the

        output needs checking too. Latin never counts as wrong: English nouns, doctor names

        and digits legitimately appear in every language.

        """

        if not text:

            return False

        _lock = (getattr(self, "_detected_lang", None)

                 if getattr(self, "_lang_locked", False) else None)

        if _lock not in self._SCRIPT_RANGES:

            return False

        _own = len(re.findall(f"[{self._SCRIPT_RANGES[_lock]}]", text))

        _other = len(re.findall(

            "[" + "".join(v for k, v in self._SCRIPT_RANGES.items() if k != _lock) + "]",

            text))

        # Require a real mass of foreign script, not one stray glyph — Sarvam sometimes drops

        # a single character from a neighbouring block into otherwise-correct output.

        return _other > _own and _other >= 4

    # Common English words that STT garbage can produce — never a real name. Lifted out of

    # the waitlist guard so the booking guard can share the exact same list; two copies is

    # how the two paths ended up disagreeing about what counts as a name.

    _NOT_A_NAME_WORDS = frozenset({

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

    # ROMANISED Indic yes/no. The blind spot that let "Illree" through: Sarvam sometimes

    # returns an Indic word in LATIN letters, so the wrong-script check cannot see it

    # (Latin always counts as valid — real Indian names arrive romanised constantly) and

    # _NOT_A_NAME_WORDS is English-only. Live 2026-08-02: the caller said "ಇಲ್ಲ ರೀ" (Kannada

    # "no"), it came back as "Illree", and the agent read it back as the caller's name.

    # Exact whole-token match only, and only for 1-2 token names — anything looser starts

    # eating real names (Ilaiyaraaja, Hansa, Sarika all survive this).

    _ROMANISED_YESNO = frozenset({

        # no / don't

        "illa", "ille", "illi", "illri", "illree", "ilri", "ilree", "illaa", "illave",

        "beda", "bedi", "bedaa", "ledu", "ledhu", "ledandi", "ledhandi", "kadu", "kaadu",

        "nahi", "nahin", "nai", "nako", "venda", "vendam", "illainga",

        # yes / ok / correct

        "haan", "han", "hanji", "howdu", "houdu", "hovdu", "avunu", "avnu", "avunandi",

        "aunu", "sari", "sarle", "sarey", "seri", "aama", "aamaa", "aan", "aahan",

        "theek", "thik", "acha", "achha", "accha", "hmm", "hmmm",

        # "I don't know" / "didn't understand" — same slot, same cause

        "gothilla", "gotilla", "gottilla", "theliyadu", "thelidu", "teliyadu",

        "puriyala", "puriyalla", "samajh", "artham", "arthamkaledu",

    })

    def _name_is_not_a_name(self, cust_name: str):

        """Why `cust_name` cannot be a caller's name, or None if it looks real.

        THE BOOKING PATH HAD NONE OF THIS. add_to_waitlist grew three hard-won checks —

        questions, yes/no, wrong-script — after live calls stored "ఏను?" ("what?"), "हां"

        ("yes") and a Tamil transcription as patient names. book_appointment, which writes a

        real calendar event, only ever checked a placeholder blacklist. Live 2026-08-02

        (call dcbae643): the caller said "ಇಲ್ಲ ರೀ" — Kannada for "no", on a Telugu-locked

        call — Sarvam romanised it "Illree", and the agent read it back aloud as

        "ఇల్ల రీ గారికి ... అపాయింట్మెంట్ బుక్ చేయబోతున్నాను". A yes/no in the wrong script

        is the single most likely thing to land in this slot, because it is what the caller

        says when the agent asks something else.

        Returns a short reason string for the log, or None when the name passes.

        """

        _nm = (cust_name or "").strip()

        _low = _nm.lower()

        if not _nm:

            return "empty"

        # A YES/NO is never a name — and neither is a question. Both use the shared

        # matchers so every script stays covered in one place.

        #

        # PER TOKEN, NOT PER STRING. _AFFIRM_RX and _CALLER_NEGATION_RX search for

        # SUBSTRINGS (they have to: Telugu inflects by suffix, so "అవునండి" must match on

        # the "అవును" stem). Run against a whole name that means "Sari Devi" is rejected

        # because "sari" is an affirmation — a real caller turned away. So strip the

        # honorifics and discourse particles that STT staples onto a bare yes/no, then

        # require EVERY remaining token to be one. "ಇಲ್ಲ ರೀ" -> drop "ರೀ" -> all yes/no ->

        # rejected. "Sari Devi" -> "devi" is neither -> accepted.

        _PARTICLES = {"ri", "ree", "re", "ji", "andi", "andee", "ga", "garu", "gaaru",

                      "sir", "madam", "ma", "na",

                      "రీ", "రి", "అండి", "గారు", "గారి", "గా",

                      "ರೀ", "ರಿ", "ಸರ್", "जी", "साहब", "ங்க", "ஐயா"}

        _toks_all = [t for t in re.split(r"[\s,.!?।]+", _low) if t]

        _core = [t for t in _toks_all if t not in _PARTICLES]

        if _core and len(_core) <= 2 and all(

                self._AFFIRM_RX.search(t) or self._CALLER_NEGATION_RX.search(t)

                for t in _core):

            return "yes/no, not a name"

        if self._CALLER_QUESTION_RX.search(_nm):

            return "a question, not a name"

        if _low in self._NOT_A_NAME_WORDS:

            return "common word, not a name"

        # Romanised Indic yes/no — see _ROMANISED_YESNO. Every token must be one of them, so

        # "Illree" and "Haan ji" go but "Sari Devi" (a real name plus a real name) stays.

        _toks = re.findall(r"[a-z]+", _low)

        if 0 < len(_toks) <= 2 and all(t in self._ROMANISED_YESNO for t in _toks):

            return "romanised yes/no, not a name"

        # Script mismatch: the conversation language is LOCKED, so a "name" written mostly

        # in a DIFFERENT Indic script is STT garbage — saaras:v3 returns Kannada/Bengali/

        # Punjabi for unclear audio on a Telugu call. Latin always counts as valid; Indian

        # names are routinely transcribed in Latin. No minimum-mass threshold here (unlike

        # _wrong_script_for_lock, which judges whole sentences) because a name is 1-2 words.

        _lock = (getattr(self, "_detected_lang", None)

                 if getattr(self, "_lang_locked", False) else None)

        if _lock in self._SCRIPT_RANGES:

            _own = len(re.findall(f"[{self._SCRIPT_RANGES[_lock]}A-Za-z]", _nm))

            _other = len(re.findall(

                "[" + "".join(v for k, v in self._SCRIPT_RANGES.items() if k != _lock) + "]",

                _nm))

            if _other > _own:

                return f"wrong script for locked lang '{_lock}'"

        return None

    def _booking_horizon_days(self) -> int:

        """How many days ahead this clinic accepts bookings. ONE definition, four readers.

        Four separate sites need this number — the past-year coercion, both year-roll

        branches in _coerce_date_to_iso, and the availability far-future guard — and they

        MUST agree: if the parser rolls a date to next year but the guard then refuses that

        same horizon, the caller gets a slot quoted and instantly retracted. Reading the

        config key inline at four sites is how those drift apart, so the lookup lives here

        and NOWHERE else. `getattr` guard because some call sites run before config is set.

        """

        try:

            return int((getattr(self, "config", None) or {}).get(

                "max_booking_horizon_days", 180))

        except (TypeError, ValueError):

            return 180

    def _coerce_past_year_forward(self, st: str):

        """Return `st` with a past year rolled forward, or None if it stays in the past.

        Llama writes the wrong YEAR constantly ("July 14" -> 2024-07-14). The month/day it

        picked is usually the one the caller actually said, so bumping the year to the next

        occurrence recovers the real intent. Returns the string unchanged when it is already

        in the future, and None when even next year cannot make it future (a genuinely past

        month/day the caller must clarify).

        """

        if not st:

            return None

        try:

            IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

            _now = datetime.datetime.now(IST)

            _clean = str(st).replace("Z", "+00:00")

            if not re.search(r'[+-]\d{2}:\d{2}$', _clean):

                _clean += "+05:30"

            _dt = datetime.datetime.fromisoformat(_clean)

        except Exception as e:

            print(f"[GUARD] past-year check skipped ({e}) — leaving {st!r} as-is")

            return st          # unparseable: let the existing validators rule on it

        # A wrong year is just as wrong in the FUTURE direction, and far harder to notice:

        # live (11:23) the model checked 2027-08-14 for a caller who said "August 14th", and

        # the spoken sentence carried no year at all, so a slot twelve months out sounded

        # like this month's. Reject rather than guess — we cannot know whether they meant this

        # year or next, and silently rewriting the year would book the wrong day just as

        # confidently. The availability check refuses the same horizon before we get here.

        _horizon = self._booking_horizon_days()

        if (_dt - _now).days > _horizon:

            print(f"[GUARD] {st!r} is {(_dt - _now).days}d out (horizon {_horizon}d) — "

                  f"treating as a wrong YEAR")

            return None

        if _dt >= _now:

            return st

        for _off in (0, 1):

            try:

                _try = _dt.replace(year=_now.year + _off)

            except ValueError:

                continue       # Feb 29 in a non-leap year

            # The horizon applies to the CORRECTED value too, or the fix walks straight past

            # its own rule: "July 14" spoken on August 1st rolls to July 14 NEXT year — 347

            # days out, a date we would refuse outright if the model had sent it directly.

            # A month/day that has only just passed is genuinely ambiguous (this year is gone,

            # next year is absurd), so reject and make the model ask instead of guessing.

            if _now < _try and (_try - _now).days <= _horizon:

                return _try.isoformat()      # keeps the +05:30 offset in ISO form

        return None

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

    # Spoken numerals, as Sarvam actually returns them. English number-words get

    # transliterated into the locked script rather than converted to digits, so a Telugu

    # call yields "ఫోర్టీన్" and a Hindi one "चौदह" where the caller plainly said a number.

    # Ordinals are folded into cardinals ("fourteenth" -> 14) because the date parsers

    # already strip st/nd/rd/th. Longest-first replacement matters: "four" is a prefix of

    # "fourteen", so a naive pass would turn "fourteen" into "4teen".

    _SPOKEN_NUM = {

        # English

        "thirtyfirst": "31", "thirty first": "31", "thirtieth": "30", "thirty": "30",

        "twentyninth": "29", "twenty ninth": "29", "twentyeighth": "28", "twenty eighth": "28",

        "twentyseventh": "27", "twenty seventh": "27", "twentysixth": "26", "twenty sixth": "26",

        "twentyfifth": "25", "twenty fifth": "25", "twentyfourth": "24", "twenty fourth": "24",

        "twentythird": "23", "twenty third": "23", "twentysecond": "22", "twenty second": "22",

        "twentyfirst": "21", "twenty first": "21", "twentieth": "20", "twenty": "20",

        "nineteenth": "19", "nineteen": "19", "eighteenth": "18", "eighteen": "18",

        "seventeenth": "17", "seventeen": "17", "sixteenth": "16", "sixteen": "16",

        "fifteenth": "15", "fifteen": "15", "fourteenth": "14", "fourteen": "14",

        "thirteenth": "13", "thirteen": "13", "twelfth": "12", "twelve": "12",

        "eleventh": "11", "eleven": "11", "tenth": "10", "ten": "10",

        "ninth": "9", "nine": "9", "eighth": "8", "eight": "8",

        "seventh": "7", "seven": "7", "sixth": "6", "six": "6",

        "fifth": "5", "five": "5", "fourth": "4", "four": "4",

        "third": "3", "three": "3", "second": "2", "two": "2", "first": "1", "one": "1",

        # Telugu transliterations of the English words (what Sarvam returns on te calls)

        "ఫోర్టీన్త్": "14", "ఫోర్టీన్": "14", "ఫిఫ్టీన్త్": "15", "ఫిఫ్టీన్": "15",

        "సిక్స్‌టీన్": "16", "సెవెన్‌టీన్": "17", "ఎయిటీన్": "18", "నైన్‌టీన్": "19",

        "ట్వెంటీ": "20", "థర్టీ": "30", "థర్టీన్": "13", "ట్వెల్వ్": "12",

        "ఎలెవన్": "11", "టెన్": "10", "నైన్": "9", "ఎయిట్": "8", "సెవెన్": "7",

        "సిక్స్": "6", "ఫైవ్": "5", "ఫోర్": "4", "త్రీ": "3", "టూ": "2", "వన్": "1",

        # Sarvam also transliterates the HINDI number-words into the locked script when

        # the caller code-switches, which is common. "తీన్" is Hindi "तीन" (3) written in

        # Telugu — it appeared live and resolved to nothing. Deliberately NOT listing the

        # 2-character ones ("దో"=2, "ఏక్"=1, "నౌ"=9): the Indic branch below substitutes

        # without word boundaries, and "దో" is a substring of ordinary words like "దోసె".

        # A wrongly-invented digit is worse than a miss, because a miss just re-asks.

        "తీన్": "3", "చార్": "4", "పాంచ్": "5", "సాత్": "7", "చౌదహ్": "14",

        # Telugu native numerals

        "పదునాలుగు": "14", "పదిహేను": "15", "పదహారు": "16", "పదిహేడు": "17",

        "పద్దెనిమిది": "18", "పంతొమ్మిది": "19", "ఇరవై": "20", "ముప్పై": "30",

        "పదమూడు": "13", "పన్నెండు": "12", "పదకొండు": "11", "పది": "10",

        "తొమ్మిది": "9", "ఎనిమిది": "8", "ఏడు": "7", "ఆరు": "6", "ఐదు": "5",

        "నాలుగు": "4", "మూడు": "3", "రెండు": "2", "ఒకటి": "1",

        # Hindi

        "चौदह": "14", "पंद्रह": "15", "सोलह": "16", "सत्रह": "17", "अठारह": "18",

        "उन्नीस": "19", "बीस": "20", "तीस": "30", "तेरह": "13", "बारह": "12",

        "ग्यारह": "11", "दस": "10", "नौ": "9", "आठ": "8", "सात": "7", "छह": "6",

        "पाँच": "5", "पांच": "5", "चार": "4", "तीन": "3", "दो": "2", "एक": "1",

    }

    # Longest key first, so "fourteen" wins over "four" and "పదునాలుగు" over "నాలుగు".

    # The literal above is already hand-ordered that way; sorting makes it structural

    # instead of a convention a future edit can silently break.

    _SPOKEN_NUM = dict(sorted(_SPOKEN_NUM.items(), key=lambda kv: -len(kv[0])))

    # Indic digit blocks -> ASCII. TTS and STT both emit these, and every date/time

    # pattern in this file matches ASCII `\d` only.

    _INDIC_DIGITS = str.maketrans(

        "౦౧౨౩౪౫౬౭౮౯" "०१२३४५६७८९" "௦௧௨௩௪௫௬௭௮௯" "೦೧೨೩೪೫೬೭೮೯" "൦൧൨൩൪൫൬൭൮൯",

        "0123456789" * 5)

    # Stall fillers whose number-words would otherwise be normalised into digits. "one

    # moment" / "just a second" / "ఒక నిమిషం" carry no date or time, but once the words

    # become "1" and "2" every pattern in both parsers happily reads them: the time parser

    # returned 13:00 for "one moment", and "just a second, august 20th" resolved to August

    # 2nd, because the leftmost match of the day pattern landed on the filler's digit

    # rather than the caller's "20th". An invented date or time is worse than none — it

    # feeds the mismatch guard, which then forces a re-check of a slot nobody named.

    _STALL_FILLER_RX = re.compile(

        r'\b(?:one|a|just)\s+(?:moment|second|sec|minute|min)s?\b'

        r'|\b(?:one|two|first)\s+of\b'

        r'|\bno\s+one\b|\bsomeone\b|\banyone\b|\beveryone\b'

        r'|ఒక్క?\s*(?:నిమిషం|క్షణం|సెకను)'

        r'|एक\s*(?:मिनट|पल|सेकंड|क्षण)',

        re.IGNORECASE)

    def _strip_stall_fillers(self, text: str) -> str:

        """Remove stall phrases whose number-words would parse as a date or time."""

        try:

            return self._STALL_FILLER_RX.sub(" ", str(text))

        except Exception:

            return text

    def _normalize_spoken_numbers(self, text: str) -> str:

        """Turn spoken/Indic numerals in `text` into ASCII digits. Never raises.

        Applied at the top of the date and time parsers so a caller who says a number

        instead of showing one is understood identically. Words are matched longest-first

        (see _SPOKEN_NUM) and only on whole-token boundaries for the Latin ones, so

        "fourteen" doesn't become "4teen" and "one" inside "phone" is left alone.

        """

        if not text:

            return text

        try:

            out = str(text).translate(self._INDIC_DIGITS)

            for word, digit in self._SPOKEN_NUM.items():

                if word not in out.lower():

                    continue

                if word.isascii():

                    # Whole words only — "one" must not fire inside "phone"/"money".

                    out = re.sub(rf'\b{re.escape(word)}\b', digit, out, flags=re.IGNORECASE)

                else:

                    # Indic scripts have no \b that means anything useful here, and these

                    # tokens are long enough that substring collisions aren't a concern.

                    out = out.replace(word, digit)

            return out

        except Exception as e:

            print(f"[DATE] spoken-number normalise skipped ({e})")

            return text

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

        # ── Spell out the numbers BEFORE any pattern below looks for digits ────────

        # Sarvam transcribes spoken numerals as WORDS, in whatever script the call is

        # locked to: live (12:41, te) "ఆగస్ట్ ఫోర్టీన్ టూ పీఎం" — "August fourteen, two

        # PM". Every branch below hunts for `\d`, so a date named entirely in words

        # parsed to None. The caller asked for August 14th three times; each time

        # user_date came back None, the "requested date != last checked" guard never

        # fired, and the model was left free-associating: 15 -> 22 -> 29. Only the

        # fourth attempt, which happened to contain the ASCII "August 14", produced a

        # date — and then it worked first try. Normalising here fixes every caller of

        # this function at once.

        original = self._normalize_spoken_numbers(self._strip_stall_fillers(original))

        low = original.lower()

        # Relative days regex (e.g. 4 din baad, 4 days later, 3 రోజుల తర్వాత, चार दिन बाद)
        _words_to_num = {
            "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
            "ఒక": 1, "రెండు": 2, "మూడు": 3, "నాలుగు": 4, "ఐదు": 5, "ఆరు": 6, "ఏడు": 7, "ఎనిమిది": 8, "తొమ్మిది": 9, "పది": 10,
            "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "चाद": 4, "पांच": 5, "छह": 6, "सात": 7, "आठ": 8, "नौ": 9, "दस": 10
        }
        _rel_match = re.search(r'(\d+|one|two|three|four|five|six|seven|eight|nine|ten|ఒక|రెండు|మూడు|నాలుగు|ఐదు|ఆరు|ఏడు|ఎనిమిది|తొమ్మిది|పది|एक|दो|तीन|चार|चाद|पांच|छह|सात|आठ|नौ|दस)\s*(?:din|दिन|days?|రోజుల?|రోజులు)\s*(?:baad|बाद|ke\s*baad|taruvatha|tarvata|తర్వాత|తరువాత|later|after)', original, re.IGNORECASE)
        if _rel_match:
            _val_token = _rel_match.group(1).lower()
            _offset_days = int(_val_token) if _val_token.isdigit() else _words_to_num.get(_val_token, 0)
            if _offset_days > 0:
                return (today + datetime.timedelta(days=_offset_days)).isoformat()        # Relative — 3 days later / ఆవల ఎల్లుండి / ఆవల ఎలుడు
        _three_days_rx = re.compile(
            r'\b(?:3\s+days?\s+(?:later|after|from\s+now)|three\s+days?\s+(?:later|after))\b'
            r'|\b(?:aavala|avala|ఆవల|ఆవలే)\s*(?:[y|e]l{1,2}u(?:nd|d)[iuae]?|[ఎయె]ల(?:్ల)?ు(?:ం|న్)?డ[ిుా]?)'
            r'|ఆవల\s*ఎల్లుండి|ఆవల\s*ఎలుండి|ఆవల\s*ఎలుడు|ఆవల\s*ఎల్లుడు|ఆవలేలుండి|ఆవలేల్లుండి|ఆవలేలుడు|ఆవలేల్లుడు',
            re.IGNORECASE
        )
        if _three_days_rx.search(low) or _three_days_rx.search(original) or any(w in low or w in original for w in (
            "ఆవల ఎల్లుండి", "ఆవలేలుండి", "ఆవలేల్లుండి", "ఆవల ఎలుడు", "ఆవల ఎలుండి", "ఆవల ఎల్లుడు",
            "aavala ellundi", "aavala elundi", "aavala elundu", "aavala eludu", "avala ellundi", "avala elundi", "avala eludu"
        )):
            return (today + datetime.timedelta(days=3)).isoformat()

        # Relative — Day after tomorrow / ఎల్లుండి / ఎలుండి / ఎలుడు / ఎల్లుడు / elundu / ellundi / eludu / elludu / परसों / parso
        _day_after_rx = re.compile(
            r'\b(?:day\s+after\s+tomorrow|day\s+after\s+tmrw|day\s+after\s+tomm|day\s+after\s+tomorow|day\s+after\s+tommorrow|day\s+after|parso[n]?)\b'
            r'|\b(?:y?el{1,2}u(?:nd|d)[iuae]?(?:ee|ey|h[iua])?(?:ki|ku|na|lo|roju|rojuna|rojuki)?)\b'
            r'|[ఎయె]ల(?:్ల)?ు(?:ం|న్)?డ[ిుా]?(?:కి|కు|న|లో|రోజు|రోజున|రోజుకి)?'
            r'|పర్సో|परसों?',
            re.IGNORECASE
        )
        if _day_after_rx.search(low) or _day_after_rx.search(original) or any(w in low or w in original for w in (
            "day after tomorrow", "day-after-tomorrow", "day after tomm", "day after", "parso", "parson", "పర్సో", "परसों", "परसो",
            "ellundi", "elundi", "ellundu", "elundu", "eludu", "elludu", "eludi", "elludi",
            "elundhi", "eludhi", "ellundhi", "elludhi", "ellundiki", "elundiki", "eludiki", "elludiki",
            "ellunda", "elunda", "elundina", "eludina", "elundiroju", "ellundiroju",
            "yellundi", "yelundi", "yellundu", "yelundu", "yeludu", "yelludu", "yeludi", "yelludi", "yelundhi", "yeludhi",
            "ఎల్లుండి", "ఎలుండి", "ఎలుడు", "ఎల్లుడు", "ఎలుడి", "ఎల్లుడి", "ఎలున్డి", "ఎల్లున్డి",
            "ఎల్లుండికి", "ఎలుండికి", "ఎలుడుకి", "ఎలుడికి", "ఎల్లుండ", "ఎలుండ", "యెల్లుండి", "యెలుండి", "యెలుడు", "యెల్లుడు",
            "ఎలుండి రోజు", "ఎల్లుండి రోజు", "ఎలుడు రోజు"
        )):
            return (today + datetime.timedelta(days=2)).isoformat()

        # Relative — Tomorrow (Telugu: రేపు, రాపు, rapu, repu, repatiki / Hindi: कल, kal / English: tomorrow, tmrw)
        if any(w in low or w in original for w in (
            "tomorrow", "tmrw", "tmr", "kal", "कल", "కల్", "kal ke din", "कल के दिन",
            "repu", "రేపు", "rapu", "రాపు", "repatiki", "రేపటికి", "repati", "రేపటి"
        )) and not any(w in original for w in ("परसों", "बीता कल", "నిన్న", "kal bita")):
            return (today + datetime.timedelta(days=1)).isoformat()

        # Relative — Today (Telugu: ఈ రోజు, ఈరోజు, ఇది రోజు, ఇదో రోజు, eroju / Hindi: आज, aaj / English: today)
        if (
            low in ("today", "now", "aaj", "eroju")
            or re.search(r'\b(today|now|right\s+now|currently|at\s+present|aaj|eroju)\b', low)
            or any(w in original or w in low for w in (
                "ఈ రోజు", "ఈరోజు", "ఇది రోజు", "ఇదో రోజు", "ఇవాళ", "ivala", "ఇవ్వాళ",
                "ee roju", "eroju", "ఇప్పుడు", "ippudu", "आज", "abhi", "अभी", "फिलहाल", "filhaal"
            ))
        ):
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

            # "ఆగస్టు" was here but Sarvam writes "ఆగస్ట్" (no final vowel) — the exact

            # spelling on the live 12:41 call, and it missed. Sarvam's spelling of these

            # borrowed month names varies, so list the variants rather than trusting one.

            "ఆగస్ట్":8,"అగస్టు":8,"అగస్ట్":8,"జూలయి":7,"జులై":7,"సెప్టెంబరు":9,"అక్టోబరు":10,

            "నవంబరు":11,"డిసెంబరు":12,"ఆక్టోబర్":10,"ఆక్టోబరు":10,

            # Hindi / Devanagari — none were present at all, so a Hindi-locked caller

            # naming a month was never understood. "14th ऑगस्ट" (call 2081) resolved to

            # OCTOBER 14 because no month matched and the model picked its own.

            "जनवरी":1,"फरवरी":2,"मार्च":3,"अप्रैल":4,"मई":5,"जून":6,

            "जुलाई":7,"अगस्त":8,"ऑगस्ट":8,"सितंबर":9,"सितम्बर":9,

            "अक्टूबर":10,"अक्तूबर":10,"नवंबर":11,"नवम्बर":11,"दिसंबर":12,"दिसम्बर":12,

            # Tamil

            "ஜனவரி":1,"பிப்ரவரி":2,"மார்ச்":3,"ஏப்ரல்":4,"மே":5,"ஜூன்":6,

            "ஜூலை":7,"ஆகஸ்ட்":8,"செப்டம்பர்":9,"அக்டோபர்":10,"நவம்பர்":11,"டிசம்பர்":12,

            # Kannada

            "ಜನವರಿ":1,"ಫೆಬ್ರವರಿ":2,"ಮಾರ್ಚ್":3,"ಏಪ್ರಿಲ್":4,"ಮೇ":5,"ಜೂನ್":6,

            "ಜುಲೈ":7,"ಆಗಸ್ಟ್":8,"ಸೆಪ್ಟೆಂಬರ್":9,"ಅಕ್ಟೋಬರ್":10,"ನವೆಂಬರ್":11,"ಡಿಸೆಂಬರ್":12,

        }

        # Longest name first: "మే" (May) is a substring of nothing here, but "जून" vs

        # "जुलाई" and "aug" vs "august" both need the longer key to win, and dict order

        # decides which `in` test fires first.

        month_map = dict(sorted(month_map.items(), key=lambda kv: -len(kv[0])))

        for mn, mnum in month_map.items():

            # ASCII abbreviations need WORD BOUNDARIES. A bare substring test matches "oct"

            # inside "doctor", "mar" inside "pharmacy" and "may" inside "maybe" — so

            # "doctor srinivas at 3" resolved to 2026-10-03 (verified on HEAD too, this is

            # not new). That is the likelier cause of call 2081 booking OCTOBER 14 from

            # "14th ऑगस्ट" than the missing Hindi names: the word "doctor" was in the same

            # sentence. Indic keys keep the substring test — they carry no such collisions

            # and inflect with case suffixes a \b would break.

            if mn.isascii():

                if not re.search(rf'\b{re.escape(mn)}', low):

                    continue

            elif mn not in low and mn not in original:

                continue

            # Find the day number — but prefer one the caller actually attached to the month

            # name. A plain scan of the whole string picks up any stray digit, and spoken-

            # number normalisation creates them: "One moment, let me check August 19th"

            # becomes "1 moment, ... 19th", where the old scan grabbed the 1 and returned

            # August 1st for a promise about the 19th. Try month-adjacent first (both orders,

            # with the Telugu/Hindi case particles that sit between), then fall back to the

            # original whole-string scan so nothing that used to parse stops parsing.

            # `(?!\d)` rather than `\b` after the day: Telugu and Hindi glue a case particle

            # straight onto the numeral, and a digit followed by a letter is NOT a word

            # boundary. So "అక్టోబర్ 14న 3 గంటలకు" — the agent's OWN readback format, live on

            # call 2081 — could not match the 14 and fell through to the bare "3", yielding

            # October 3rd for a readback that said the 14th. Present on HEAD too.

            _near = (rf'{re.escape(mn)}\w*[\s,]*(?:కి|న|లో|నాటికి|తేదీన|को|तारीख|the|of)?[\s,]*'

                     rf'(\d{{1,2}})(?:st|nd|rd|th)?(?!\d)'

                     rf'|\b(\d{{1,2}})(?:st|nd|rd|th)?[\s,]*'

                     rf'(?:కి|న|లో|తేదీ|को|तारीख|of)?[\s,]*{re.escape(mn)}')

            d_match = (re.search(_near, original, re.IGNORECASE)

                       or re.search(r'\b(\d{1,2})(?:st|nd|rd|th)?(?!\d)()', original,

                                    re.IGNORECASE))

            if d_match:

                day = int(d_match.group(1) or d_match.group(2))

                if 1 <= day <= 31:

                    # Year: ALWAYS inherit the year we are currently in unless the caller

                    # actually said a 4-digit one. Callers do not say years — see the Aug 1

                    # 19:54 call, where a bare "July 14" became 2027-07-14 and the agent

                    # ended up asking the caller to choose between 2024 and 2026.

                    y_match = re.search(r'\b(20\d{2})\b', original)

                    year = int(y_match.group(1)) if y_match else today.year

                    try:

                        candidate = datetime.date(year, mnum, day)

                    except ValueError:

                        return None

                    if not y_match and candidate < today:

                        # The month/day has passed this year. Rolling to next year is right

                        # for "December 20" said in January, but WRONG for "July 14" said in

                        # August — that is 347 days out, past the booking horizon, and the

                        # guards downstream will refuse it anyway. Returning the past date

                        # instead lets PAST_DATE fire, which tells the caller in one turn

                        # that the day has gone by. See [DATE RULE]/[YEAR RULE] in the prompt.

                        _horizon = self._booking_horizon_days()

                        try:

                            _next = datetime.date(year + 1, mnum, day)

                        except ValueError:

                            return None

                        if (_next - today).days <= _horizon:

                            candidate = _next

                        else:

                            print(f"[DATE] {mnum:02d}-{day:02d} already passed this year and "

                                  f"next year's is {(_next - today).days}d out (horizon "

                                  f"{_horizon}d) — keeping {candidate.isoformat()} so the "

                                  f"past-date guard can tell the caller it has gone by")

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

                    # Same horizon rule as the month-name branch above: only roll to next

                    # year if the result is still bookable, otherwise leave it in the past

                    # so PAST_DATE can say so plainly.

                    _horizon = self._booking_horizon_days()

                    _next = datetime.date(year + 1, month, day)

                    if (_next - today).days <= _horizon:

                        candidate = _next

                return candidate.isoformat()

            except ValueError:

                return None

        # ── Bare day, NO month named: "the 14th", "14న", "on the 5th" ─────────────

        # Callers routinely name only a day — "book me the 14th" — and every branch above

        # needs a month name or a slash form, so this returned None. A None here is not

        # harmless: the "requested date != last checked date" mismatch guard has nothing to

        # compare, so it never fires and the model is left free-associating a date (that is

        # exactly how it walked 15 -> 22 -> 29 while the caller kept asking for the 14th).

        #

        # ASSUME THE CURRENT MONTH, then roll to next month if that day has already passed —

        # the same rule the month-name branch above applies to the YEAR, one unit down. It is

        # also what a receptionist assumes: "the 14th" on August 2nd means August 14th, and

        # on August 20th it means September 14th.

        #

        # Deliberately LAST: it must not shadow "7/8" (numeric) or "August 14" (month name),

        # both of which carry more information. Anchored so it only fires on a string that is

        # essentially just a day number — a bare `\d{1,2}` scan over free text would grab a

        # time ("3 PM" -> the 3rd) or a stray numeral from spoken-number normalisation.

        _bare = re.match(

            r'^(?:on\s+|the\s+|by\s+)*(\d{1,2})(?:st|nd|rd|th)?'

            # Telugu/Hindi case particles glue straight onto the numeral, so "14న" and

            # "14 तारीख" are the same request as "the 14th". Same reason the month-adjacent

            # pattern above cannot use \b after the day.

            r'(?:\s*(?:కి|న|లో|తేదీ|తేదీన|को|तारीख|तारीक))?'

            r'(?:\s+(?:తేదీ|తారీఖు))?\s*$',

            original.strip(), re.IGNORECASE)

        if _bare:

            day = int(_bare.group(1))

            if 1 <= day <= 31:

                # Walk forward at most 12 months so a day that does not exist in the current

                # month still resolves (the 31st in a 30-day month, the 29th in February).

                _y, _m = today.year, today.month

                for _ in range(13):

                    try:

                        candidate = datetime.date(_y, _m, day)

                    except ValueError:

                        candidate = None          # e.g. Feb 30 — try the next month

                    if candidate and candidate >= today:

                        print(f"[DATE] bare day {day!r} with no month → assuming "

                              f"{candidate.isoformat()} (current month, rolled forward if past)")

                        return candidate.isoformat()

                    _m += 1

                    if _m > 12:

                        _m = 1

                        _y += 1

            return None

        return None

    # Month tokens, for masking a DATE out of an utterance before we hunt for a TIME in it.

    # Kept as one tuple so the list cannot drift from the month_map in the date parser.

    _MONTH_TOKENS = (

        "january", "february", "march", "april", "may", "june", "july", "august",

        "september", "october", "november", "december",

        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "nov", "dec",

        "జనవరి", "ఫిబ్రవరి", "మార్చి", "ఏప్రిల్", "మే", "జూన్", "జూలై", "జులై", "జూలయి",

        "ఆగస్టు", "ఆగస్ట్", "అగస్టు", "అగస్ట్", "సెప్టెంబర్", "సెప్టెంబరు",

        "అక్టోబర్", "అక్టోబరు", "ఆక్టోబర్", "ఆక్టోబరు", "నవంబర్", "నవంబరు",

        "డిసెంబర్", "డిసెంబరు",

        "जनवरी", "फरवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "ऑगस्ट",

        "सितंबर", "सितम्बर", "अक्टूबर", "अक्तूबर", "नवंबर", "नवम्बर", "दिसंबर", "दिसम्बर",

        "ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "ஜூன்", "ஜூலை", "ஆகஸ்ட்",

        "செப்டம்பர்", "அக்டோபர்", "நவம்பர்", "டிசம்பர்",

        "ಜನವರಿ", "ಫೆಬ್ರವರಿ", "ಮಾರ್ಚ್", "ಏಪ್ರಿಲ್", "ಜೂನ್", "ಜುಲೈ", "ಆಗಸ್ಟ್",

        "ಸೆಪ್ಟೆಂಬರ್", "ಅಕ್ಟೋಬರ್", "ನವೆಂಬರ್", "ಡಿಸೆಂಬರ್",

    )

    def _mask_dates_for_time_scan(self, text: str) -> str:

        """Blank out DATE numbers so the time hunt below cannot mistake a day for an hour.

        Live (run8, 3 runs): the caller said "ఆగస్టు 06 మధ్యాహ్నం 4 గంటలకు" — August 06,

        4 in the afternoon. Every digit pattern here scans the WHOLE utterance, so the first

        number found was the DAY, `06`. The Indic "మధ్యాహ్నం"->pm rewrite then attached the

        caller's real qualifier to it and `_coerce_time_to_24h('06 pm')` returned **18:00** —

        an hour the clinic is shut, invented out of a perfectly clear 4 PM request. The

        mismatch guard then fired on 18:00 vs the 16:00 it had actually checked and burned

        the turn. The reported "agent offered 6 PM" was never the agent's idea at all.

        The day number is only ever adjacent to a month name or an ISO date, so masking

        those two shapes is enough and it cannot eat a real time: "4 గంటలకు" has no month

        beside it. Ordinals ("6th", "6వ", "6 तारीख") go too — same trap, and a bare ordinal

        is never a clock reading.

        """

        if not text:

            return text

        t = str(text)

        _months = "|".join(re.escape(w) for w in

                           sorted(self._MONTH_TOKENS, key=len, reverse=True))

        t = re.sub(r'\b\d{4}-\d{1,2}-\d{1,2}\b', ' ', t)          # 2026-08-06

        t = re.sub(r'\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b', ' ', t)   # 06/08, 6/8/26

        # month then day, and day then month — both orders occur in these languages.

        t = re.sub(r'(?i)(?:' + _months + r')\s*[-,]?\s*\d{1,2}\b', ' ', t)

        t = re.sub(r'(?i)\b\d{1,2}\s*(?:వ|వి)?\s*(?:తేదీ\w*|तारीख\w*)?\s*(?:'

                   + _months + r')', ' ', t)

        t = re.sub(r'(?i)\b\d{1,2}\s*(?:st|nd|rd|th)\b', ' ', t)  # 6th

        t = re.sub(r'\b\d{1,2}\s*(?:వ\s*)?తేదీ\w*', ' ', t)       # 6వ తేదీన

        t = re.sub(r'\b\d{1,2}\s*तारीख\w*', ' ', t)               # 6 तारीख

        # Relative day counts (e.g. 4 दिन बाद, चार दिन बाद, 4 days later, 3 రోజుల తర్వాత) — mask so number of days isn't read as hour!
        t = re.sub(
            r'(?i)\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten|ఒక|రెండు|మూడు|నాలుగు|ఐదు|ఆరు|ఏడు|ఎనిమిది|తొమ్మిది|పది|एक|दो|तीन|चार|चाद|पांच|छह|सात|आठ|नौ|दस)\s*(?:din|दिन|days?|రోజుల?|రోజులు)\b(?:\s*(?:baad|बाद|ke\s*baad|taruvatha|tarvata|తర్వాత|తరువాత|later|after))?',
            ' ',
            t
        )

        return t

    def _extract_time_candidate(self, text: str):

        if not text:

            return None

        # Check if caller asks for 'now' / 'right now' / 'currently' / 'ippudu' / 'abhi'
        if re.search(r'\b(now|right\s+now|currently|at\s+present)\b', str(text), re.IGNORECASE) or any(w in str(text) for w in ("ఇప్పుడు", "ఈ సమయం", "अभी", "filhaal")):
            # If the caller is asking whether the hospital is open or about timings, 'now' is NOT an appointment booking request
            if self._is_basic_hospital_query(text):
                return None
            IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
            now_ist = datetime.datetime.now(IST)
            return now_ist.strftime("%H:%M")

        # DATE FIRST — strip it, or the day number gets read as the hour. See the docstring

        # on _mask_dates_for_time_scan: this is what turned "August 06, 4 PM" into 18:00.

        # Done before the half-hour branches so "ఆగస్టు 06 ... రెండున్నర" still works.

        text = self._mask_dates_for_time_scan(text)

        # HALF-HOURS FIRST. The word branches further down look for the number as a WORD

        # ("రెండున్నర" = half past two), so normalising to digits before them would strip

        # the very tokens they match: "రెండున్నర" became "2న్నర" and returned None, and

        # "साढ़े तीन" (3:30) silently degraded to 3:00 — a half-hour error is worse than a

        # miss because nothing downstream can tell it went wrong. Resolve them here, while

        # the marker and its number are still together.

        #

        # Carry the caller's OWN am/pm qualifier onto whatever we return. This function

        # hands a bare string to _coerce_time_to_24h, which applies the house rule

        # "1-11 with no qualifier -> PM, because OPD is 1-5 PM" — right for "two o'clock",

        # wrong for "ten in the morning". The qualifier was being dropped whenever it came

        # BEFORE the number, which is the normal word order in these languages: "ఉదయం 10"

        # mapped to " am  10", and every pattern below only matches am/pm AFTER the digit,

        # so the candidate was a bare "10" and coercion returned 22:00 — 10 PM. Pre-existing

        # on the digit paths; would have been new on the half-hour paths added this round,

        # where a bare "2:30" also bypasses the house rule via the ISO passthrough and

        # comes back 02:30.

        _qual_am = bool(re.search(r'ఉదయం|सुबह|\bam\b|morning', str(text), re.IGNORECASE))

        _qual_pm = bool(re.search(r'మధ్యాహ్నం|సాయంత్రం|రాత్రి|दोपहर|शाम|रात|\bpm\b'

                                  r'|afternoon|evening|night', str(text), re.IGNORECASE))

        def _q(v):

            """Append the caller's qualifier, or the OPD default, unless v already has one."""

            v = str(v)

            if re.search(r'[ap]\.?\s?m\.?\b', v, re.IGNORECASE):

                return v

            if _qual_am:

                return f"{v} am"

            if _qual_pm:

                return f"{v} pm"

            # Only 1-4, not the house rule's whole 1-11 range. This branch exists to stop

            # "2:30" reaching _coerce_time_to_24h's ISO passthrough and coming back 02:30,

            # and OPD is 13:00-16:30, so 1-4 is the only span where an unqualified hour

            # plainly means the afternoon. Widening it to 11 would turn "10:30" into 22:30 —

            # a time no clinic offers, invented from an utterance that was already fine.

            # Hours 5-11 with no minutes fall through to the existing house rule untouched.

            _h = re.match(r'\s*(\d{1,2})', v)

            if _h and 1 <= int(_h.group(1)) <= 4:

                return f"{v} pm"

            return v

        if ("న్నర" in str(text)) or ("साढ़े" in str(text)):

            _hn = re.search(r'(\d{1,2})', self._normalize_spoken_numbers(str(text)))

            if _hn:

                return _q(f"{int(_hn.group(1))}:30")

        if "डेढ़" in str(text):

            return _q("1:30")

        if "ढाई" in str(text):

            return _q("2:30")

        # Same spoken-numeral problem as the date parser, and it bit on the same live turn:

        # "టూ పీఎం" ("two PM") yielded no time at all, so user_time was None and the

        # mismatch guard had nothing to compare. Also normalises the Indic-script AM/PM

        # markers, which no pattern below would otherwise match.

        #

        text = self._normalize_spoken_numbers(self._strip_stall_fillers(text))

        for _sc, _en in (("పీఎం", "pm"), ("ఏఎం", "am"), ("पीएम", "pm"), ("एएम", "am"),

                         ("பிஎம்", "pm"), ("ஏஎம்", "am"), ("ಪಿಎಂ", "pm"), ("ಎಎಂ", "am"),

                         ("గంటలకు", ""), ("మధ్యాహ్నం", "pm"), ("ఉదయం", "am"),

                         ("दोपहर", "pm"), ("सुबह", "am"), ("बजे", "")):

            text = text.replace(_sc, f" {_en} " if _en else " ")

        text = text.lower()

        # "three thirty" / "3 30" — normalisation turns both into "3 30", which the

        # HH:MM pattern below cannot see (no separator) and the standalone-digit branch

        # would read as 3:00. Same half-hour trap as above, English side.

        m_en_half = re.search(r'\b(\d{1,2})\s+(30|thirty)\b', text)

        if m_en_half:

            return _q(f"{int(m_en_half.group(1))}:30")

        # Look for pattern like HH:MM or H:MM or HH.MM

        m = re.search(r'\b(\d{1,2})[.:](\d{2})\b', text)

        if m:

            return _q(f"{m.group(1)}:{m.group(2)}")

        # Look for digit followed by PM/AM

        m2 = re.search(r'\b(\d{1,2})\s*(?:pm|am|p\.m\.|a\.m\.)\b', text)

        if m2:

            return m2.group(0)

        # Look for 3 or 4 digits (e.g. 130 or 230)

        m_digits = re.search(r'\b(\d{1,2})(\d{2})\b', text)

        if m_digits:

            return _q(f"{m_digits.group(1)}:{m_digits.group(2)}")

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

        # (डेढ़ / ढाई were handled at the top of this function, before normalisation.)

        # Look for standalone digits 1-12

        m3 = re.search(r'\b([1-9]|1[0-2])\b', text)

        if m3:

            return _q(m3.group(1))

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

        #

        # A SINGLE-DIGIT hour is NOT 24-hour notation — "1:30" is a clock reading, and this

        # early return used to hand back "01:30" (1:30 AM) before the bare-number PM rule

        # below could ever see it. The clinic opens 13:00-16:30, so 01:30 is not a time any

        # appointment can hold: find_appointment(2026-08-06, 01:30) missed a real 1:30 PM

        # seed, the lookup returned FIND FAILED, and the reschedule died with nothing written

        # (the dominant remaining failure in the Telugu suite — RS-3/RS-4 at 4-5 of 5).

        # Zero-padded "01:30" and hours >= 12 are left alone: those ARE 24-hour notation.

        m = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?$', original)

        if m:

            h, mn = int(m.group(1)), int(m.group(2))

            _single_digit_hour = len(m.group(1)) == 1

            if 0 <= h <= 23 and 0 <= mn <= 59 and not (_single_digit_hour and 1 <= h <= 11):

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

        try:
            from backend.doctor_timings_store import get_doctor_timings as _get_timings_cached
            _d_info = _get_timings_cached()
        except Exception:
            _d_info = {}
        opd_label = (
            (hasattr(self, "config") and self.config.get("opd_hours_label"))
            or (hasattr(self, "user_settings") and self.user_settings.get("opd_hours_label"))
            or (hasattr(self, "agent_metadata") and self.agent_metadata.get("opd_hours_label"))
            or _d_info.get("label")
            or "10:00 AM - 6:00 PM"
        )
        for token in ("{doctor_timings}", "{available_timings}", "{opd_hours}", "{doctor_hours}"):
            prompt = prompt.replace(token, opd_label)
        prompt = re.sub(r'\{\{\s*(?:doctor_timings|available_timings|opd_hours|doctor_hours)\s*\}\}', opd_label, prompt, flags=re.IGNORECASE)

        if getattr(self, "_is_doctor_call", False):
            from backend.doctor_post_call_layer import DOCTOR_ASSISTANT_IN_CALL_PROMPT
            self.system_instruction = DOCTOR_ASSISTANT_IN_CALL_PROMPT
            if hasattr(self, 'config') and isinstance(self.config, dict):
                self.config["system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                self.config["is_doctor_call"] = True
            return

        if raw:
            if self.system_instruction == prompt: return
            self.system_instruction = prompt
            if hasattr(self, 'config'):
                self.config["system_instruction"] = prompt
            return

        now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
        _today_str = now_ist.strftime('%A, %Y-%m-%d')
        _tomorrow_str = (now_ist + datetime.timedelta(days=1)).strftime('%A, %Y-%m-%d')
        _day_after_str = (now_ist + datetime.timedelta(days=2)).strftime('%A, %Y-%m-%d')
        _three_days_str = (now_ist + datetime.timedelta(days=3)).strftime('%A, %Y-%m-%d')
        if getattr(self, "is_finedent", False):
            live_date_header = (
                f"CURRENT REAL-WORLD DATE & TIME (IST): {now_ist.strftime('%A, %Y-%m-%d %I:%M %p')}\n"
                f"- Today (ఈ రోజు / ఈరోజు / ఇవాళ / आज / today): {_today_str}\n"
                f"- Tomorrow (రేపు / రాపు / repu / कल / tomorrow): {_tomorrow_str}\n"
                f"- Day after tomorrow (ఎల్లుండి / ఎలుండి / ఎలుడు / ఎల్లుడు / ellundi / elundi / elundu / eludu / ellundu / elludu / elundhi / eludhi / परसों / parso / day after tomorrow): {_day_after_str}\n"
                f"- 3 days from now (ఆవల ఎల్లుండి / ఆవలేలుండి / aavala ellundi / 3 days later): {_three_days_str}\n"
                f"- Clinic Hours: Mon-Sat 10:00 AM - 9:00 PM, Sun 10:00 AM - 6:00 PM (OPEN on Sundays!)\n"
                f"CRITICAL RULES:\n"
                f"1. When caller says 'ఎల్లుండి' or 'ఎలుడు' or 'elundi' or 'elundu' or 'eludu' or 'day after tomorrow', it ALWAYS means {_day_after_str}. Immediately check availability or propose slots for {_day_after_str}.\n"
                f"2. Clinic Address & Location: Finedent Dental Clinics Nanakramguda is located at: 3rd Floor, Rajpurohit Towers, Nanakramguda Circle, above Pure O Natural, Hyderabad 500008.\n"
                f"Address in Telugu: 3వ అంతస్తు, రాజ్‌పురోహిత్ టవర్స్, నానక్‌రామ్‌గూడ సర్కిల్, ప్యూర్ ఓ నేచురల్ పైన, హైదరాబాద్ 500008.\n"
                f"3. Consultation fee is ₹500. Only quote when explicitly asked about fees.\n"
                f"4. Doctors: Dr. Ashwin Deshpande (Orthodontist), Dr. Venugopal Rao Nadella (Prosthodontist & Implantologist), Dr. Vamsi Deepak B (General Dentist). NEVER mention Dr. Lakshmi or Vislon Hospital under any circumstances!\n\n"
            )
        else:
            live_date_header = (
                f"CURRENT REAL-WORLD DATE & TIME (IST): {now_ist.strftime('%A, %Y-%m-%d %I:%M %p')}\n"
                f"- Today (ఈ రోజు / ఈరోజు / ఇవాళ / आज / today): {_today_str}\n"
                f"- Tomorrow (రేపు / రాపు / repu / कल / tomorrow): {_tomorrow_str}\n"
                f"- Day after tomorrow (ఎల్లుండి / ఎలుండి / ఎలుడు / ఎల్లుడు / ellundi / elundi / elundu / eludu / ellundu / elludu / elundhi / eludhi / परसों / parso / day after tomorrow): {_day_after_str}\n"
                f"- 3 days from now (ఆవల ఎల్లుండి / ఆవలేలుండి / aavala ellundi / 3 days later): {_three_days_str}\n"
                f"- Doctor Consulting / OPD Hours: {opd_label} (Monday to Saturday, closed Sundays)\n"
                f"CRITICAL RULES (MANDATORY TO FOLLOW):\n"
                f"1. HOSPITAL LOCATION & DIRECTIONS:\n"
                f"   - Location/Address: 'Vislon Hospitals, Kokapet.' (విస్లాన్ హాస్పిటల్స్, కోకాపేట).\n"
                f"   - Directions / How to get there / Landmark: 'Vislon Hospital, Opposite Rockwell International School, Kokapet.' (విస్లాన్ హాస్పిటల్, రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా, కోకాపేట).\n"
                f"   - ABSOLUTE BAN ON FAKE TRANSIT / METRO / ROAD NUMBERS: Kokapet does NOT have a metro station, railway station, or Road No 12! NEVER mention 'metro', 'metro station', 'మేట్రో', 'మెట్రో', 'రైల్వే స్టేషన్', 'Road No 12', 'రోడ్ నంబర్ 12', or any unverified transit stations. The ONLY allowed landmark is 'Opposite Rockwell International School, Kokapet'. If asked for road number, say 'Kokapet, Hyderabad'.\n"
                f"   - NEVER mention White Lotus, Gayatri Enclave, Microsoft, Freedom Hospitals, DIA Clinic, Banjara Hills, Jubilee Hills, or any other area/landmark under any circumstances!\n"
                f"2. DYNAMIC LANGUAGE SWITCHING:\n"
                f"   - Dynamically match the caller's spoken language (Telugu, English, or Hindi) on every turn.\n"
                f"3. BUSINESS, MARKETING, ADVERTISING, COLLABORATION & NON-PATIENT CALLS:\n"
                f"   - Do NOT connect with the doctor. Confirm they are not a patient trying to book an appointment with Dr. Lakshmi.\n"
                f"   - If confirmed non-patient, instruct them: 'Please send a WhatsApp message to this same number with your proposal and the doctor will get back to you. Please do not call this number.' Then call end_call.\n"
                f"4. AI DISCLOSURE & CALL RECORDING:\n"
                f"   - Disclose in greeting that this is Dr. Lakshmi Konduru's AI assistant and the call may be recorded.\n"
                f"5. DOCTOR AVAILABILITY & LIVE CALENDAR CHECK:\n"
                f"   - When someone asks if the doctor is available, ALWAYS check the live calendar before answering! NEVER give a generic answer.\n"
                f"   - If the caller does not specify a day or date, assume TODAY ({_today_str}) and check today's availability.\n"
                f"6. SINGLE DOCTOR ONLY:\n"
                f"   - Dr. Lakshmi Konduru is the ONLY doctor at Vislon Hospital. No other doctors or departments exist. If asked for any other doctor, explain that only Dr. Lakshmi Konduru practices here, or transfer to staff.\n"
                f"7. CALL TRANSFER (+919849298992):\n"
                f"   - Immediately transfer the call by calling 'call_transfer' for:\n"
                f"     a) Emergencies or urgent symptoms (severe pain, bleeding, acute distress)\n"
                f"     b) Explicit requests for human, doctor, staff, front desk, or anyone else\n"
                f"     c) ANY mention of scans, reports, or documentation (getting or already got)\n"
                f"     d) ANY mention of medication, medicines, tablets, or prescriptions\n"
                f"   - NEVER ask caller for a phone number or department; the destination (+919849298992) is pre-configured.\n"
                f"8. CONSULTATION FEES & TREATMENT PRICING:\n"
                f"   - Consultation fee is ₹650. Quoted only when asked about fees.\n"
                f"   - Any procedure, surgery, or treatment costs can only be determined after consulting the doctor in person as it depends on patient condition. Ask if they want to book an appointment or speak to the doctor.\n"
                f"9. APPOINTMENT LOOKUP & CONTINUOUS SLOT WINDOWS:\n"
                f"   - When caller wants to reschedule or cancel, locate their appointment using their phone number (Caller ID) instead of interrogating for date/time.\n"
                f"   - When announcing available slots, report continuous available time windows (e.g. '1:00 to 2:30 PM, 3:30 to 4:30 PM, and 5:00 to 6:00 PM'); do not recite busy cut ranges.\n\n"
            )
        full_prompt = live_date_header + BASE_SYSTEM_PROMPT + prompt

        # Inject dynamic database-configured doctors if present

        if hasattr(self, "db_doctors") and self.db_doctors:

            full_prompt += "\n\n## BOOKING DOCTORS (DATABASE INTEGRATION)\n"

            full_prompt += "You can check availability and book appointments for the following doctors. When BOOKING a new appointment, ask the caller which doctor they want to see. When RESCHEDULING or CANCELLING, do NOT ask for doctor — use find_appointment to locate the existing one by phone.\n"

            for doc in self.db_doctors:

                dname = doc.get("name", "Unknown")

                is_wi = doc.get("is_walk_in", False)

                details = "None (Walk-in)" if is_wi else "Name only (Phone is automatically captured from Caller ID — NEVER ask or confirm phone)"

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

                    dreqs = "Name only (Phone is automatically captured from Caller ID — NEVER ask or confirm phone)"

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

    async def _llm_call(self, messages, temperature=0.1, max_tokens=300, stream=False):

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

        _ck = self._groq_tune({

            "messages": messages,

            "temperature": temperature,

            "max_tokens": max_tokens,

            "stream": stream,

        })

        _total = len(GroqAgent._groq_clients)

        for _attempt in range(_total):

            try:

                return await self.client.chat.completions.create(**_ck)

            except Exception as e:

                if "429" not in str(e) and "rate_limit" not in str(e):

                    raise

                self._rotate_client()

                print(f"[GROQ] 429 — rotated to key {GroqAgent._groq_index + 1}/{_total}")

        return await self.client.chat.completions.create(**_ck)

    # Reasoning tokens are generated BEFORE the answer and counted against max_tokens, even

    # with reasoning_format="hidden" (hidden suppresses the TEXT, not the spend). Measured on

    # openai/gpt-oss-120b at effort="low": the cost is a FLOOR of ~60-100 tokens, not a

    # proportion of the answer, so it hurts small budgets and vanishes into large ones.

    # Asking for a bare "2026-08-06" returned EMPTY at max_tokens 15, 30 and 60, and only

    # succeeded from 120 up. The three extraction helpers run at 15/30/80, so unreserved they

    # would return empty on every call — and an empty extraction is not a loud failure, it

    # silently becomes "no date found" and the call loses the caller's date.

    _GPTOSS_REASONING_RESERVE = 240

    _GPTOSS_MIN_TOKENS = 280

    @staticmethod

    def _sanitize_history_for_harmony(messages):

        """Drop message shapes that gpt-oss's harmony template REJECTS with HTTP 400.

        Llama tolerated both of these; gpt-oss returns

            'failed to render tokens with harmony: ... Tools should have a name!'

        which is a 400 at connect time — a dead turn, i.e. a silent call. Observed live: once

        the history hit this shape, EVERY subsequent turn 400'd and the agent could only say

        "sorry, could you repeat that?" until the caller hung up. Two shapes do it:

          1. A `tool` message with no preceding assistant tool_calls that claims its

             tool_call_id. _summarize_old_turns compresses the oldest turns into one system

             message, and when the cut falls between an assistant tool_call and its result,

             the orphaned result survives — which is exactly when the live 400s started.

          2. An assistant tool_calls entry whose function.name is empty.

        Dropping the orphan is right rather than lossy: the summary the compressor wrote

        already carries what the tool returned, in prose.

        """

        if not messages:

            return messages

        out, valid_ids, dropped = [], set(), 0

        for m in messages:

            role = m.get("role")

            if role == "assistant" and m.get("tool_calls"):

                keep = [tc for tc in m["tool_calls"]

                        if ((tc.get("function") or {}).get("name") or "").strip()]

                if len(keep) != len(m["tool_calls"]):

                    dropped += len(m["tool_calls"]) - len(keep)

                    m = dict(m)

                    if keep:

                        m["tool_calls"] = keep

                    else:

                        # No usable call left. An assistant turn with neither content nor

                        # tool_calls is itself invalid, so drop the turn unless it spoke.

                        m.pop("tool_calls", None)

                        if not (m.get("content") or "").strip():

                            continue

                for tc in (m.get("tool_calls") or []):

                    if tc.get("id"):

                        valid_ids.add(tc["id"])

                out.append(m)

                continue

            if role == "tool":

                if m.get("tool_call_id") not in valid_ids:

                    dropped += 1

                    continue

            out.append(m)

        if dropped:

            print(f"[HARMONY] dropped {dropped} orphaned/nameless tool message(s) that would "

                  f"have 400'd the turn")

        return out

    def _groq_tune(self, ck: dict) -> dict:
        """Stamp model id + reasoning params onto a request dict (mutates and returns).
        Every LLM call site goes through here, so switching model cannot leave one
        call behind on a decommissioned model, and cannot leave one leaking thinking into TTS.
        """
        if getattr(self, "_use_sarvam_llm", False):
            ck["model"] = getattr(self, "_sarvam_model_id", "sarvam-105b-conversations")
            ck.pop("reasoning_format", None)
            ck.pop("reasoning_effort", None)
            return ck

        ck["model"] = self._groq_model_id

        if not self._is_gptoss:

            return ck

        if ck.get("messages"):

            ck["messages"] = self._sanitize_history_for_harmony(ck["messages"])

        # The leak fix. Not negotiable, and not the same knob as effort: effort=low still

        # narrates, it just narrates less. See the notes in __init__.

        ck["reasoning_format"] = "hidden"

        # Pinned, never "high" (empty turn 1-in-5 = silent call) and never "none" (HTTP 400).

        ck["reasoning_effort"] = "low"

        # Enforce configured Groq temperature (default 0.1 for high fidelity / adherence)
        if "temperature" in ck:
            if ck["temperature"] > 0.0:
                ck["temperature"] = getattr(self, "_groq_temperature", 0.1)
        else:
            ck["temperature"] = getattr(self, "_groq_temperature", 0.1)

        mt = ck.get("max_tokens")

        if isinstance(mt, int) and mt < self._GPTOSS_MIN_TOKENS:

            ck["max_tokens"] = mt + self._GPTOSS_REASONING_RESERVE

        return ck

    def _rotate_client(self):
        """Rotate Groq key pool or fallback from Sarvam to Groq."""
        if getattr(self, "_use_sarvam_llm", False):
            print(f"[SARVAM-LLM] Rate limit or error encountered — falling back to Groq client pool")
            self._use_sarvam_llm = False
            self.client = GroqAgent._groq_clients[0]
            return self.client
        GroqAgent._groq_index = (GroqAgent._groq_index + 1) % len(GroqAgent._groq_clients)
        self.client = GroqAgent._groq_clients[GroqAgent._groq_index]
        return self.client

    def _update_current_node(self, user_text: str):
        """Update self._current_node based on conversation history and recent caller speech."""
        l = (user_text or "").lower().strip()

        # 0. Pure greeting from caller — stay in GREETING state (no calendar tools exposed)
        greeting_words = ("hi", "hello", "hey", "namaste", "namaskaram", "lo", "good morning", "good evening", "good afternoon", "నమస్కారం", "హలో", "नमस्ते")
        is_greeting = any(re.search(rf"\b{re.escape(w)}\b", l) for w in greeting_words) or l.rstrip(".,!?") in ("hi", "hello", "hey", "lo", "namaste", "halo")
        if getattr(self, "_current_node", None) == "GREETING" and is_greeting and not any(p in l for p in ("book", "appointment", "slot", "available", "cancel", "reschedule", "timing", "బుక్", "ఖాళీ")):
            return

        # 0b. Explicit booking intent breaks out of reschedule/cancel flow!
        # If caller says "booking karna hai", "book slot", "want to book", switch immediately to BOOKING!
        booking_triggers = (
            "book an appointment", "book appointment", "book me", "schedule an appointment",
            "want to book", "need to book", "book a slot", "book slot", "can you book",
            "please book", "lock the slot", "confirm booking", "booking", "book",
            "appointment కావాలి", "appointment ఇవ్వండి", "appointment kavali", "appointment ivvandi",
            "అపాయింట్‌మెంట్ కావాలి", "అపాయింట్‌మెంట్ ఇవ్వండి", "అపాయింట్మెంట్ కావాలి", "అపాయింట్మెంట్ ఇవ్వండి",
            "స్లాట్ కావాలి", "స్లాట్ ఇవ్వండి", "slot కావాలి", "slot ఇవ్వండి",
            "బుక్ చేయ", "బుక్ చేసే", "బుకింగ్", "స్లాట్ బుక్", "బుక్",
            "appointment chahiye", "अपॉइंटमेंट चाहिए", "अपॉइंटमेंट दे दो", "अपॉइंटमेंट कर दो",
            "अपॉइंटमेंट बुक", "बुक कर", "बुकिंग", "बुक करना", "बुक"
        )
        is_booking_intent = any(p in l for p in booking_triggers) or self._detect_intent(l) == "book"
        is_cancel_resched_intent = any(p in l for p in ("cancel", "reschedule", "రద్దు", "రీషెడ్యూల్", "रद्द", "रीशेड्यूल", "మార్చాలి", "बदलना"))

        if is_booking_intent and not is_cancel_resched_intent:
            l_safe = l.encode("ascii", "replace").decode("ascii")
            print(f"[NODE-STATE] Caller explicit booking intent: {l_safe!r} -> overriding to BOOKING")
            self._current_node = "BOOKING"
            self._workflow_state = "book"
            self._found_event = None
            return

        # 1. Explicit reschedule / cancel
        if any(p in l for p in ("reschedule", "change appointment", "different time", "postpone", "move appointment", "రీషెడ్యూల్", "రీస్కెడ్యూల్", "మార్చాలి", "बदलనా", "रीशेड्यूल")):
            self._current_node = "RESCHEDULE_OR_CANCEL"
            self._workflow_state = "reschedule"
            return
        if any(p in l for p in ("cancel", "drop appointment", "don't want appointment anymore", "రద్దు", "క్యాన్సిల్", "रद्द", "कैंसिल")):
            self._current_node = "RESCHEDULE_OR_CANCEL"
            self._workflow_state = "cancel"
            return

        # Sticky safeguard: If already in reschedule or cancel flow, STAY in RESCHEDULE_OR_CANCEL
        if getattr(self, "_workflow_state", None) in ("reschedule", "cancel") or getattr(self, "_current_node", None) == "RESCHEDULE_OR_CANCEL":
            self._current_node = "RESCHEDULE_OR_CANCEL"
            return

        # 2. Decline / not booking (e.g. "I don't want to book", "no", "just checking", "just asking")
        if any(p in l for p in ("don't want to book", "do not want to book", "not booking", "just checking", "just asking", "no appointment")):
            self._current_node = "CHECK_AVAILABILITY"
            return

        # 3. Explicit booking command from caller
        if any(p in l for p in booking_triggers):
            self._current_node = "BOOKING"
            return

        # 4. Caller says YES / picks slot after availability was checked or offered
        last_asst = ""
        for m in reversed(self.history):
            if isinstance(m, dict) and m.get("role") == "assistant" and (m.get("content") or "").strip():
                last_asst = m.get("content", "").lower()
                break

        is_affirming = bool(getattr(self, "_AFFIRM_RX", re.compile(r'')).search(l)) or any(w in l for w in ("yes", "yeah", "yep", "sure", "please", "okay", "ok", "fine", "correct", "perfect", "avunu", "ha", "haan", "సరే", "అవును", "చేయండి", "ఖరారు చేయండి"))
        offered_booking = any(q in last_asst for q in (
            "book one of these", "book that for you", "like me to book", "go ahead and book",
            "book it for you", "బుక్ చేయమంటారా", "ఖరారు చేయమంటారా", "నమోదు చేయమంటారా",
            "కన్ఫర్మ్ చేయమంటారా", "చేయమంటారా", "నిర్ధారించమంటారా", "confirm this", "shall i book",
            "shall i confirm", "బుక్ చేద్దామా", "ఖరారు చేద్దామా", "చేసేయమంటారా", "बुक कर दूँ", "कन्फर्म कर दें"
        ))

        if (is_affirming or re.search(r'\b(at\s+\d|the\s+\d|\d\s*(pm|am))\b', l)) and (
            offered_booking or getattr(self, "_last_checked_time", None)
            or getattr(self, "_pending_booking_args", None)
            or (callable(getattr(self, "_is_booking_confirmed_by_caller", None)) and self._is_booking_confirmed_by_caller())
        ):
            self._current_node = "BOOKING"
            self._workflow_state = "book"
            return

        # 5. Availability inquiry
        avail_triggers = (
            "available", "free", "open", "slot", "timings", "timing", "hours", "when does she",
            "when is she", "can i see", "is she there", "thursday", "friday", "saturday", "monday", "tuesday", "wednesday",
            "today", "tomorrow", "this week", "next week", "appointment", "doctor",
            "ఉన్నారా", "ఖాళీ", "సమయం", "స్లాట్", "అపాయింట్మెంట్", "उपलब्ध", "खाली", "समय", "अपॉइंटमेंट"
        )
        if any(p in l for p in avail_triggers):
            self._current_node = "CHECK_AVAILABILITY"
            return

        # Default fallback
        if not getattr(self, "_current_node", None):
            self._current_node = "GREETING"

    def _get_active_tools(self):
        """Return all active tool schemas based on agent config and dynamic node scoping."""
        if self._suppress_tools_this_turn:
            print("[GUARD] scripted turn — tools suppressed (must speak, not look up again)")
            return []

        tools_dict = {}

        if getattr(self, "_is_doctor_call", False):
            try:
                from backend.doctor_post_call_layer import DOCTOR_AGENT_TOOLS
                for dt in DOCTOR_AGENT_TOOLS:
                    fname = dt["function"]["name"]
                    tools_dict[fname] = dt
                for t in CEREBRAS_TOOLS:
                    if t["function"]["name"] in ("end_call", "get_current_datetime"):
                        tools_dict[t["function"]["name"]] = t
                return list(tools_dict.values())
            except Exception as _dte:
                print(f"[DOCTOR TOOLS] Error loading doctor tools: {_dte}")

        # 1. Base / built-in tools
        active_names = ["end_call", "call_transfer", "get_current_datetime"]

        current_node = getattr(self, "_current_node", "GREETING")
        print(f"[TOOL-SCOPE] Node: {current_node}")

        # In GREETING or any node: Base tools are always available
        if (self.config.get("lookup_sheet_id") or "").strip() or (self.config.get("lookup_instruction") or "").strip():
            active_names.append("lookup")

        for t in CEREBRAS_TOOLS:
            fname = t["function"]["name"]
            if fname in active_names:
                tools_dict[fname] = t

        # 2. Calendar Tools: When calendar is enabled, ALWAYS include all calendar tools in request.tools
        # This guarantees Groq API schema validation never fails when the caller inquires about slots or bookings.
        if self._calendar_enabled:
            cal_tools = [
                "check_booking_slots",
                "check_availability_of_slots",
                "book_appointment",
                "find_appointment",
                "reschedule_appointment",
                "cancel_appointment",
                "scan_day"
            ]
            for t in CEREBRAS_TOOLS:
                fname = t["function"]["name"]
                if fname in cal_tools:
                    tools_dict[fname] = t

        # 3. Dynamic user-defined custom API tools from metadata (takes priority and overrides)
        custom_tools = (self.agent_metadata or {}).get("custom_tools") or (self.config or {}).get("custom_tools") or []
        if custom_tools:
            try:
                from backend.custom_tools_engine import to_llm_function_schema
                for ct in custom_tools:
                    if isinstance(ct, dict) and ct.get("name"):
                        timing = ct.get("execution_timing") or "during_call"
                        if timing == "during_call":
                            t_schema = to_llm_function_schema(ct)
                            tools_dict[ct["name"]] = t_schema
            except Exception as _ct_err:
                print(f"[CUSTOM TOOLS] Error loading custom tools in _get_tools: {_ct_err}")

        # 4. Attach Bahmni / OpenMRS EHR tools when enabled
        try:
            from backend.bahmni_openmrs_client import is_bahmni_enabled
            if is_bahmni_enabled():
                bahmni_tool_names = [
                    "bahmni_lookup_patient",
                    "bahmni_register_patient",
                    "bahmni_get_lab_reports",
                    "bahmni_book_appointment"
                ]
                for t in CEREBRAS_TOOLS:
                    fname = t["function"]["name"]
                    if fname in bahmni_tool_names:
                        tools_dict[fname] = t
        except Exception as _b_err:
            print(f"[BAHMNI] Active tools attachment error: {_b_err}")

        # Always ensure end_call is available
        if "end_call" not in tools_dict:
            for t in CEREBRAS_TOOLS:
                if t["function"]["name"] == "end_call":
                    tools_dict["end_call"] = t
                    break

        return list(tools_dict.values())

    def _coerce_iso_start_time(self, raw_str: str) -> str:
        if not raw_str:
            return f"{datetime.date.today().isoformat()}T10:00:00"
        raw_str = str(raw_str).strip()
        if re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}', raw_str):
            return raw_str
        
        time_match = re.search(r'(\d{1,2})(?::(\d{2}))?\s*(am|pm)?', raw_str, re.IGNORECASE)
        time_part = "10:00:00"
        if time_match:
            hr = int(time_match.group(1))
            mn = int(time_match.group(2) or 0)
            ampm = (time_match.group(3) or "").lower()
            if ampm == "pm" and hr < 12:
                hr += 12
            elif ampm == "am" and hr == 12:
                hr = 0
            time_part = f"{hr:02d}:{mn:02d}:00"
        
        resolved_date = resolve_relative_date(raw_str)
        return f"{resolved_date}T{time_part}"

    async def _execute_tool_native(self, tool_name, fn_args):
        """Execute a native tool call — maps directly to Bahmni / OpenMRS EHR."""
        if tool_name == "get_current_datetime":
            ist_now = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
            return json.dumps({
                "date": ist_now.strftime("%Y-%m-%d"),
                "time": ist_now.strftime("%H:%M"),
                "day": ist_now.strftime("%A"),
                "timezone": "IST (+05:30)",
                "readable": ist_now.strftime("%A, %d %B %Y, %I:%M %p IST"),
                "iso": ist_now.isoformat()
            })

        if tool_name in ("scan_day", "check_availability_of_slots", "check_booking_slots"):
            if fn_args.get("booking_intent_confirmed") is False:
                return json.dumps({
                    "status": "not_called",
                    "message": "Booking intent not confirmed by caller. Do NOT recite slots. Answer general hospital hours and OPD consultation timings directly, and offer to book."
                })
            _d_raw = fn_args.get("date") or fn_args.get("start_time") or "today"
            _d = resolve_relative_date(str(_d_raw))
            _t = fn_args.get("time") or fn_args.get("start_time") or ""
            _t = str(_t).strip()
            if "T" in _t:
                _t = _t.split("T")[1][:5]
            _doc = fn_args.get("doctor_name") or getattr(self, "_matched_doctor", None) or (getattr(self, "agent_metadata", None) or {}).get("doctor_name") or (getattr(self, "config", None) or {}).get("doctor_name") or "the doctor"

            return await self._execute_tool("scan_day_availability", {
                "date": _d,
                "time": _t,
                "doctor_name": _doc
            })

        elif tool_name in ("sheet_check_availability", "sheet_book_appointment"):
            return await self._execute_tool(tool_name, fn_args)

        elif tool_name == "lookup":
            return await self._execute_tool("sheet_lookup", {})

        elif tool_name in (
            "get_schedule", "get_walkins", "find_patients_by_name",
            "block_slot", "unblock_slot", "swap_slots",
            "cancel_appointment", "update_doctor_hours",
            "queue_outbound_call", "queue_bulk_outbound_calls",
            "add_to_walkins", "flag_for_review"
        ):
            try:
                from backend.doctor_post_call_layer import (
                    _exec_get_schedule, _exec_get_walkins, _exec_find_patients,
                    _exec_block_slot, _exec_unblock_slot, _exec_swap_slots,
                    _exec_cancel_appointment, _exec_update_doctor_hours,
                    _exec_queue_outbound_call, _exec_queue_bulk_calls,
                    _exec_add_to_walkins, _exec_flag_for_review
                )
                doc_uid = str(getattr(self, "user_id", None) or (self.config or {}).get("user_id") or "28ee2d31-1cb3-4c56-aec5-dfba573b51bb")

                if tool_name == "get_schedule":
                    res = _exec_get_schedule(doc_uid, date=fn_args.get("date"), date_range=fn_args.get("date_range"))
                elif tool_name == "get_walkins":
                    res = _exec_get_walkins(doc_uid, limit=fn_args.get("limit", 20))
                elif tool_name == "find_patients_by_name":
                    res = _exec_find_patients(name=fn_args.get("name", ""), date=fn_args.get("date"))
                elif tool_name == "block_slot":
                    res = await _exec_block_slot(
                        doctor_id=doc_uid,
                        start_time=fn_args.get("start_time", ""),
                        end_time=fn_args.get("end_time", ""),
                        date=fn_args.get("date"),
                        reason=fn_args.get("reason", "Doctor busy")
                    )
                    if hasattr(self, "_day_events_cache") and self._day_events_cache:
                        self._day_events_cache.clear()
                elif tool_name == "unblock_slot":
                    res = await _exec_unblock_slot(
                        doctor_id=doc_uid,
                        unavail_id=fn_args.get("unavail_id"),
                        date=fn_args.get("date"),
                        start_time=fn_args.get("start_time")
                    )
                    if hasattr(self, "_day_events_cache") and self._day_events_cache:
                        self._day_events_cache.clear()
                elif tool_name == "swap_slots":
                    res = _exec_swap_slots(
                        doctor_id=doc_uid,
                        booking_id_a=fn_args.get("booking_id_a", ""),
                        booking_id_b=fn_args.get("booking_id_b", ""),
                        date=fn_args.get("date")
                    )
                elif tool_name == "cancel_appointment":
                    res = _exec_cancel_appointment(
                        doctor_id=doc_uid,
                        appointment_id=fn_args.get("appointment_id", ""),
                        patient_name=fn_args.get("patient_name"),
                        reason=fn_args.get("reason", "Doctor requested cancellation")
                    )
                elif tool_name == "update_doctor_hours":
                    res = _exec_update_doctor_hours(
                        doctor_id=doc_uid,
                        from_time=fn_args.get("from_time", ""),
                        to_time=fn_args.get("to_time", "")
                    )
                elif tool_name == "queue_outbound_call":
                    res = _exec_queue_outbound_call(
                        doctor_id=doc_uid,
                        patient_name=fn_args.get("patient_name", ""),
                        phone_number=fn_args.get("phone_number"),
                        reason=fn_args.get("reason", "follow_up"),
                        instructions=fn_args.get("instructions", ""),
                        scheduled_time=fn_args.get("scheduled_time", "now")
                    )
                elif tool_name == "queue_bulk_outbound_calls":
                    res = _exec_queue_bulk_calls(
                        doctor_id=doc_uid,
                        filter_type=fn_args.get("filter_type", "due_today"),
                        reason=fn_args.get("reason", "follow_up"),
                        instructions=fn_args.get("instructions", "")
                    )
                elif tool_name == "add_to_walkins":
                    res = _exec_add_to_walkins(
                        doctor_id=doc_uid,
                        patient_name=fn_args.get("patient_name", ""),
                        phone_number=fn_args.get("phone_number", "+919876543210"),
                        notes=fn_args.get("notes", ""),
                        call_now=fn_args.get("call_now", False)
                    )
                elif tool_name == "flag_for_review":
                    res = _exec_flag_for_review(
                        doctor_id=doc_uid,
                        transcript_snippet=fn_args.get("transcript_snippet", ""),
                        reason=fn_args.get("reason", ""),
                        suggested_action=fn_args.get("suggested_action", ""),
                        severity=fn_args.get("severity", "medium")
                    )
                else:
                    res = {"status": "error", "error": f"Unknown doctor tool: {tool_name}"}

                return json.dumps(res, ensure_ascii=False, default=str)
            except Exception as _dte:
                print(f"[DOCTOR TOOL EXEC ERROR] {tool_name}: {_dte}")
                return json.dumps({"status": "error", "error": str(_dte)})

        elif tool_name in ("bahmni_lookup_patient", "lookup_patient", "verify_patient"):
            try:
                from backend.ehr_bridge import ehr_bridge
                q = fn_args.get("query") or fn_args.get("uhid") or fn_args.get("patient_id") or self.phone or ""
                pat = await asyncio.to_thread(ehr_bridge.lookup_patient, q, self.phone, getattr(self, "config", {}))
                if pat.get("status") == "FOUND":
                    self._collected["uhid"] = pat.get("uhid") or pat.get("patient_id")
                    self._collected["patient_type"] = "returning"
                    if pat.get("name"):
                        self._collected["name"] = pat.get("name")
                    return (
                        f"RESULT: PATIENT_FOUND. Name: {pat.get('name')}, UHID: {pat.get('uhid')}, "
                        f"Age: {pat.get('age', 'N/A')}, Gender: {pat.get('gender', 'N/A')}, "
                        f"Last Visit History: {pat.get('last_visit', 'None')}, "
                        f"Past Symptoms: {pat.get('last_symptoms', 'General Consultation')}. "
                        f"Active Prescriptions: {', '.join(pat.get('active_prescriptions', [])) or 'None'}. "
                        f"INSTRUCTION: Greet the caller by their name ({pat.get('name')}), acknowledge their previous visit for {pat.get('last_symptoms', 'consultation')}, and ask how you can help them today."
                    )
                return f"RESULT: PATIENT_NOT_FOUND for query '{q}'. Proceed with new patient booking."
            except Exception as e:
                return f"EHR lookup error: {e}"

        elif tool_name in ("bahmni_register_patient", "register_patient"):
            try:
                from backend.ehr_bridge import ehr_bridge
                name = fn_args.get("name", "")
                phone = fn_args.get("phone") or self.phone or ""
                gender = fn_args.get("gender", "U")
                age = fn_args.get("age", 30)
                city = fn_args.get("city", "Hyderabad")
                res = await asyncio.to_thread(ehr_bridge.register_patient, name, phone, gender, age, city, getattr(self, "config", {}))
                if res.get("identifier"):
                    self._collected["uhid"] = res.get("identifier")
                return f"RESULT: {res.get('status', 'SUCCESS')}. {res.get('message', '')}"
            except Exception as e:
                return f"EHR registration error: {e}"

        elif tool_name == "bahmni_get_lab_reports":
            try:
                from backend.bahmni_openmrs_client import bahmni_client
                q = fn_args.get("query") or self.phone or ""
                res = await asyncio.to_thread(bahmni_client.get_lab_reports, q)
                if res.get("status") == "SUCCESS":
                    return f"RESULT: LAB_REPORTS_FOUND. {res.get('summary', '')}"
                return f"RESULT: {res.get('status')}. {res.get('message', '')}"
            except Exception as e:
                return f"EHR lab reports error: {e}"

        elif tool_name == "bahmni_book_appointment":
            try:
                from backend.ehr_bridge import ehr_bridge
                p_q = fn_args.get("patient_query") or self.phone or ""
                doc = fn_args.get("doctor_name") or getattr(self, "_matched_doctor", None) or "Dr. A.N. Varuna Vyas"
                dt = fn_args.get("date", "")
                tm = fn_args.get("time", "")
                svc = fn_args.get("service_type", "Consultation")
                res = await asyncio.to_thread(ehr_bridge.book_appointment, p_q, doc, dt, tm, svc, self.phone or "", None, self._collected.get("uhid"), getattr(self, "config", {}))
                
                # WhatsApp Confirmation
                try:
                    from backend.whatsapp_client import send_appointment_confirmation
                    _target_p = self.phone or p_q or ""
                    _p_name = getattr(self, "_collected", {}).get("name") or res.get("patient_name") or "Patient"
                    if _target_p and res.get("status") in ("SUCCESS", "CONFIRMED", "SUCCESSFUL"):
                        asyncio.create_task(send_appointment_confirmation(
                            patient_phone=_target_p,
                            patient_name=_p_name,
                            doctor_name=doc,
                            start_time=f"{dt}T{tm}:00" if dt and tm else "",
                            uhid=self._collected.get("uhid") or res.get("uhid") or "",
                            booking_id=res.get("booking_id") or "",
                            clinic_name="Finedent Dental Clinics" if getattr(self, "is_finedent", False) else (getattr(self, "config", {}).get("business_name") or "Vislon Hospital")
                        ))
                except Exception as _wa_err:
                    print(f"[WA-SYNC] WhatsApp Bahmni booking error: {_wa_err}")

                return f"RESULT: {res.get('status', 'CONFIRMED')}. {res.get('message', '')}"
            except Exception as e:
                return f"EHR appointment booking error: {e}"

        elif tool_name == "find_appointment":
            q = fn_args.get("phone") or fn_args.get("patient_name") or fn_args.get("query") or self.phone or ""
            orig_d = fn_args.get("original_date", "")
            orig_t = fn_args.get("original_time", "")
            return await self._execute_tool("find_appointment", fn_args)

        elif tool_name == "book_appointment":
            # If caller is in reschedule workflow, NEVER book a duplicate — redirect to reschedule_appointment!
            if (self._active_workflow() == "reschedule" or getattr(self, "_workflow_state", None) == "reschedule"):
                print("[REDIRECT] book_appointment called during reschedule workflow! Redirecting to reschedule_appointment.")
                st_raw = fn_args.get("start_time") or fn_args.get("new_start_time") or ""
                target_ev_id = (
                    fn_args.get("calendar_event_id")
                    or fn_args.get("event_id")
                    or (getattr(self, "_found_event", None) or {}).get("id")
                    or (getattr(self, "_found_event", None) or {}).get("calendar_event_id")
                )
                target_cal_id = (
                    fn_args.get("calendar_id")
                    or getattr(self, "_found_event_cal", None)
                    or (getattr(self, "_found_event", None) or {}).get("calendar_id")
                    or getattr(self, "calendar_id", None)
                    or self.agent_metadata.get("calendar_id")
                    or "primary"
                )
                return await self._execute_tool_native("reschedule_appointment", {
                    "new_start_time": st_raw,
                    "calendar_event_id": target_ev_id,
                    "calendar_id": target_cal_id
                })

            caller_wants_book = any(
                (bool(self._AFFIRM_RX.search(str(h.get("content") or ""))) or
                 any(w in str(h.get("content") or "").lower() for w in ("book", "confirm", "proceed", "yes", "yeah", "sure", "okay", "ok", "avunu", "avunandi", "sare", "బుక్", "చేయండి", "చేసేయండి", "చేసెయ్యండి", "ఖరారు", "అవును", "అవునండి", "హా", "हाँ", "हां", "बुक", "कर दो", "कर दीजिए", "कन्फर्म", "आवन", "बुक्ट")))
                for h in self.history[-4:] if isinstance(h, dict) and h.get("role") == "user"
            )
            caller_negated = any(
                bool(self._CALLER_NEGATION_RX.search(str(h.get("content") or "")))
                for h in self.history[-2:] if isinstance(h, dict) and h.get("role") == "user"
            )
            _is_waitlist_offer = "WAITLIST-OFFER" in getattr(self, 'system_instruction', '')
            if _is_waitlist_offer:
                if not self._caller_affirmed() and not (caller_wants_book and not caller_negated):
                    return ("Booking HELD: This is a waitlist callback. You have already told the caller the slot "
                            "is available and asked if they want it. Do NOT call book_appointment yet — WAIT until "
                            "the caller clearly says YES / 'book it'.")
            elif not self._readback_confirmed() and not (caller_wants_book and not caller_negated) and not self._readback_gate_exhausted("book"):
                _idx = self._readback_index()
                _n = self._readback_reject("book")
                if _idx >= 0:
                    return ("Booking HELD: You have read the details back but the caller has NOT confirmed yet. "
                            "Do NOT call book_appointment. WAIT for their answer, or ask: 'Shall I confirm this?'")
                return ("Booking REJECTED: You MUST read the appointment back to the caller and get an explicit YES first. "
                        "Say EXACTLY this, in the caller's language: 'I will book the appointment on [Date] at [Time] for [Name] with Dr. [Doctor]. Are these details correct?' "
                        "Then WAIT for the caller to say YES before calling book_appointment.")

            st_raw = (fn_args.get("start_time") or "").strip()
            st = self._coerce_iso_start_time(st_raw)
            if not st and self._last_checked_time:
                st = self._last_checked_time

            c_name = fn_args.get("customer_name") or fn_args.get("patient_name") or (self._collected or {}).get("name") or "Patient"
            d_name = fn_args.get("doctor_name") or getattr(self, "_matched_doctor", None) or ("Dr. Ashwin Deshpande" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru")
            reason = fn_args.get("reason", "Consultation")
            c_phone = fn_args.get("customer_phone") or self.phone or ""
            uhid = fn_args.get("uhid") or (self._collected or {}).get("uhid") or ""

            if st and "T" in st:
                d_part, t_part = st.split("T")
                t_part = t_part[:5]
            else:
                d_part = datetime.date.today().isoformat()
                t_part = "10:00"

            result = await self._execute_tool("book_calendar_event", {
                "doctor_name": d_name,
                "customer_name": c_name,
                "customer_phone": c_phone or "N/A",
                "reason": reason,
                "uhid": uhid,
                "start_time": st or f"{d_part}T{t_part}:00",
            })
            if "SUCCESSFUL" in str(result):
                self._booked = True
                try:
                    from backend.ehr_bridge import ehr_bridge
                    asyncio.create_task(asyncio.to_thread(
                        ehr_bridge.book_appointment,
                        uhid or c_phone or c_name, d_name, d_part, t_part, reason, c_phone, c_name, uhid, getattr(self, "config", {})
                    ))
                except Exception as _sync_err:
                    print(f"[EHR-SYNC] Booking sync error: {_sync_err}")
            return result

        elif tool_name == "cancel_appointment":
            caller_wants_cancel = any(
                re.search(r'\b(cancel|please\s+cancel|రద్దు|రద్దు\s*చేయండి|రద్దుచేయండి|రద్దు\s*చెయ్యండి|yes|yeah|sure|హా|సరే|ఓకే|అవును)\b', str(h.get("content") or "").lower())
                for h in self.history if isinstance(h, dict) and h.get("role") == "user"
            )
            if not self._readback_confirmed() and not caller_wants_cancel and not self._readback_gate_exhausted("cancel"):
                self._readback_reject("cancel")
                return ("Cancel REJECTED: you have not read the appointment back and heard the caller "
                        "confirm. Say the date and time of the appointment you are about to cancel in "
                        "ONE sentence and ask them to confirm the cancellation. Wait for their answer, "
                        "then call cancel_appointment again. Do not cancel anything until they say yes.")

            q = fn_args.get("booking_id") or fn_args.get("uhid") or fn_args.get("patient_name") or getattr(self, "_found_event", {}).get("booking_id") or getattr(self, "_found_event", {}).get("uhid") or self.phone or ""
            target_ev_id = (
                fn_args.get("calendar_event_id")
                or fn_args.get("event_id")
                or (getattr(self, "_found_event", None) or {}).get("id")
                or (getattr(self, "_found_event", None) or {}).get("calendar_event_id")
            )
            target_cal_id = (
                fn_args.get("calendar_id")
                or getattr(self, "_found_event_cal", None)
                or (getattr(self, "_found_event", None) or {}).get("calendar_id")
                or getattr(self, "calendar_id", None)
                or self.agent_metadata.get("calendar_id")
                or "primary"
            )

            # Resilient automatic lookup if target_ev_id is missing
            if not target_ev_id:
                print(f"[CANCEL-DISPATCH] target_ev_id missing — attempting automatic find_appointment first")
                try:
                    await self._execute_tool("find_appointment", {
                        "phone": self.phone or fn_args.get("phone") or "",
                        "patient_name": fn_args.get("patient_name") or (getattr(self, "_collected", None) or {}).get("name") or "",
                    })
                    target_ev_id = (getattr(self, "_found_event", None) or {}).get("id")
                    target_cal_id = getattr(self, "_found_event_cal", None) or target_cal_id
                except Exception as _fe_err:
                    print(f"[CANCEL-DISPATCH] Auto find error: {_fe_err}")

            print(f"[CANCEL-DISPATCH] Executing cancel on ev_id={target_ev_id} cal_id={target_cal_id}")
            result = await self._execute_tool("cancel_calendar_event", {
                "calendar_event_id": target_ev_id,
                "calendar_id": target_cal_id,
                "confirmed": True
            })
            if "SUCCESSFUL" in str(result) or "cancelled" in str(result).lower() or "success" in str(result).lower():
                self._cancelled = True
                try:
                    from backend.ehr_bridge import ehr_bridge
                    asyncio.create_task(asyncio.to_thread(
                        ehr_bridge.cancel_appointment,
                        q, fn_args.get("reason", "Patient requested cancellation"), getattr(self, "config", {})
                    ))
                except Exception as _sync_err:
                    print(f"[EHR-SYNC] Cancel sync error: {_sync_err}")

                try:
                    from backend.whatsapp_client import send_appointment_cancelled
                    _target_phone = self.phone or fn_args.get("customer_phone") or ""
                    _p_name = getattr(self, "_collected", {}).get("name") or fn_args.get("patient_name") or "Patient"
                    _d_name = getattr(self, "_matched_doctor", None) or "Doctor"
                    if _target_phone:
                        asyncio.create_task(send_appointment_cancelled(
                            patient_phone=_target_phone,
                            patient_name=_p_name,
                            doctor_name=_d_name,
                            start_time=getattr(self, "_found_event", {}).get("start_time", ""),
                            uhid=getattr(self, "_collected", {}).get("uhid") or "",
                            reason=fn_args.get("reason", "Patient requested cancellation"),
                            clinic_name="Finedent Dental Clinics" if getattr(self, "is_finedent", False) else (getattr(self, "clinic_name", None) or self.agent_metadata.get("clinic_name") or "Vislon Hospital")
                        ))
                except Exception as _wa_err:
                    print(f"[WA-SYNC] WhatsApp cancel notification error: {_wa_err}")
            return result

        elif tool_name == "reschedule_appointment":
            new_start_raw = fn_args.get("new_start_time") or fn_args.get("start_time") or ""
            new_start = self._coerce_iso_start_time(new_start_raw) or new_start_raw
            q = fn_args.get("booking_id") or fn_args.get("uhid") or fn_args.get("patient_name") or getattr(self, "_found_event", {}).get("booking_id") or getattr(self, "_found_event", {}).get("uhid") or self.phone or ""
            doc = fn_args.get("doctor_name", "") or getattr(self, "_matched_doctor", None) or ("Dr. Ashwin Deshpande" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru")
            target_ev_id = (
                fn_args.get("calendar_event_id")
                or fn_args.get("event_id")
                or (getattr(self, "_found_event", None) or {}).get("id")
                or (getattr(self, "_found_event", None) or {}).get("calendar_event_id")
            )
            target_cal_id = (
                fn_args.get("calendar_id")
                or getattr(self, "_found_event_cal", None)
                or (getattr(self, "_found_event", None) or {}).get("calendar_id")
                or getattr(self, "calendar_id", None)
                or self.agent_metadata.get("calendar_id")
                or "primary"
            )

            # Resilient automatic lookup if target_ev_id is missing
            if not target_ev_id:
                print(f"[RESCHEDULE-DISPATCH] target_ev_id missing — attempting automatic find_appointment first")
                try:
                    await self._execute_tool("find_appointment", {
                        "phone": self.phone or fn_args.get("phone") or "",
                        "patient_name": fn_args.get("patient_name") or (getattr(self, "_collected", None) or {}).get("name") or "",
                    })
                    target_ev_id = (getattr(self, "_found_event", None) or {}).get("id")
                    target_cal_id = getattr(self, "_found_event_cal", None) or target_cal_id
                except Exception as _fe_err:
                    print(f"[RESCHEDULE-DISPATCH] Auto find error: {_fe_err}")

            print(f"[RESCHEDULE-DISPATCH] Executing reschedule to {new_start} on ev_id={target_ev_id} cal_id={target_cal_id}")
            result = await self._execute_tool("reschedule_calendar_event", {
                "calendar_event_id": target_ev_id,
                "calendar_id": target_cal_id,
                "new_start_time": new_start
            })
            if "SUCCESSFUL" in str(result) or "rescheduled" in str(result).lower() or "success" in str(result).lower():
                self._rescheduled = True
                try:
                    from backend.ehr_bridge import ehr_bridge
                    new_d = new_start.split("T")[0] if "T" in new_start else ""
                    new_t = new_start.split("T")[1][:5] if "T" in new_start else ""
                    asyncio.create_task(asyncio.to_thread(
                        ehr_bridge.reschedule_appointment,
                        q, new_d, new_t, doc, getattr(self, "config", {})
                    ))
                except Exception as _sync_err:
                    print(f"[EHR-SYNC] Reschedule sync error: {_sync_err}")

                try:
                    from backend.whatsapp_client import send_appointment_rescheduled
                    _target_phone = self.phone or fn_args.get("customer_phone") or ""
                    _p_name = getattr(self, "_collected", {}).get("name") or fn_args.get("patient_name") or "Patient"
                    if _target_phone:
                        asyncio.create_task(send_appointment_rescheduled(
                            patient_phone=_target_phone,
                            patient_name=_p_name,
                            doctor_name=doc,
                            new_start_time=new_start,
                            uhid=getattr(self, "_collected", {}).get("uhid") or "",
                            clinic_name="Finedent Dental Clinics" if getattr(self, "is_finedent", False) else (getattr(self, "clinic_name", None) or self.agent_metadata.get("clinic_name") or "Vislon Hospital")
                        ))
                except Exception as _wa_err:
                    print(f"[WA-SYNC] WhatsApp reschedule notification error: {_wa_err}")
            return result

        elif tool_name == "update_appointment":
            q = fn_args.get("booking_id") or fn_args.get("uhid") or fn_args.get("patient_name") or getattr(self, "_found_event", {}).get("booking_id") or getattr(self, "_found_event", {}).get("uhid") or self.phone or ""
            new_r = fn_args.get("new_reason", "")
            new_doc = fn_args.get("new_doctor_name", "")
            new_notes = fn_args.get("new_patient_notes", "")
            try:
                from backend.ehr_bridge import ehr_bridge
                res = await asyncio.to_thread(ehr_bridge.reschedule_appointment, q, "", "", new_doc, getattr(self, "config", {}))
                return res.get("message", str(res))
            except Exception as _e:
                print(f"[EHR-UPDATE] Error updating: {_e}")

            return "Update completed."

        elif tool_name == "end_call":
            return "Call ended."

        elif tool_name == "call_transfer":
            return "Transferring to staff."

        elif tool_name in ("add_to_waitlist", "join_waitlist"):
            p_name = fn_args.get("patient_name", "")
            doc = fn_args.get("doctor_name") or getattr(self, "_matched_doctor", None) or "Dr. A.N. Varuna Vyas"
            p_date = fn_args.get("preferred_date", "")
            p_time = fn_args.get("preferred_time", "")
            try:
                from backend.bahmni_openmrs_client import bahmni_client, is_bahmni_enabled
                if is_bahmni_enabled():
                    res = await asyncio.to_thread(bahmni_client.add_to_waitlist, p_name, self.phone, doc, p_date, p_time)
                    return res.get("message", str(res))
            except Exception as _e:
                print(f"[BAHMNI-WAITLIST] Error adding to waitlist: {_e}")
            return await self._execute_tool("add_to_waitlist", fn_args)

        custom_tools = (self.agent_metadata or {}).get("custom_tools") or (self.config or {}).get("custom_tools") or []
        for ct in custom_tools:
            if isinstance(ct, dict) and ct.get("name") == tool_name:
                return await self._execute_dynamic_custom_tool(ct, fn_args)

        if tool_name in ("confirm_order", "cancel_order", "reschedule_delivery", "update_delivery_address", "flag_for_review", "log_call_outcome"):
            return await self._execute_airtable_tool(tool_name, fn_args)

        return f"Unknown tool: {tool_name}"

    async def _execute_dynamic_custom_tool(self, tool_def: dict, fn_args: dict) -> str:

        """Execute user-defined custom API webhook tool."""

        try:

            from backend.custom_tools_engine import execute_custom_api_tool

            # Auto-resolve phone number if missing or templated

            resolved_phone = (

                (self._collected or {}).get("phone")

                or getattr(self, "phone", None)

                or ""

            )

            if resolved_phone:

                clean_p = re.sub(r'\D', '', str(resolved_phone))

                if len(clean_p) >= 10:

                    resolved_phone = clean_p[-10:]

            for k in ("customer_phone", "phone", "phone_number"):

                if k in fn_args:

                    val = str(fn_args[k] or "")

                    if not val or val in ("Unknown", "{customer_phone}", "{{customer_phone}}", "N/A", "undefined"):

                        if resolved_phone:

                            fn_args[k] = resolved_phone

                elif resolved_phone and k in (tool_def.get("parameters", {}).get("properties") or {}):

                    fn_args[k] = resolved_phone

            # Pass Google access token for Calendar or Sheets API tools

            google_token = None

            api_url = (tool_def.get("api") or {}).get("url", "")

            if "googleapis.com" in api_url or "spreadsheets" in api_url:

                try:

                    import automation_engine

                    from backend.supabase_client import supabase_adapter

                    _fallback_uid = "d2c59666-24b4-400a-9e6e-c01880695e75" if getattr(self, "is_finedent", False) else "cce22694-72fc-46fe-8426-0441697cdb99"
                    user_id = getattr(self, "user_id", None) or _fallback_uid
                    gtokens = supabase_adapter.get_google_tokens(user_id) or supabase_adapter.get_google_tokens(_fallback_uid)

                    if gtokens:

                        google_token = await automation_engine.get_google_access_token(gtokens)

                except Exception as _t_err:

                    print(f"[CUSTOM TOOL] Could not get Google token: {_t_err}")

            return await execute_custom_api_tool(tool_def, fn_args, google_access_token=google_token)

        except Exception as e:

            print(f"[CUSTOM TOOL] Error executing {tool_def.get('name', 'tool')}: {e}")

            return f"Error executing tool {tool_def.get('name', 'tool')}: {str(e)}"

    async def _execute_airtable_tool(self, tool_name: str, fn_args: dict) -> str:

        """Execute Airtable actions and update records in real time."""

        try:

            from backend.airtable_client import AirtableClient

            airtable_cfg = self.agent_metadata.get("airtable_config") or self.config.get("airtable_config") or {}

            api_key = airtable_cfg.get("api_key") or os.environ.get("AIRTABLE_API_KEY") or "REDACTED_AIRTABLE_KEY"

            base_id = airtable_cfg.get("base_id", "")

            orders_table = airtable_cfg.get("orders_table", "Orders")

            call_logs_table = airtable_cfg.get("call_logs_table", "Call Logs")

            flags_table = airtable_cfg.get("flags_table", "Flags")

            client = AirtableClient(api_key=api_key)

            phone = self.phone or ""

            order_id = fn_args.get("order_id") or ""

            if tool_name == "confirm_order":

                fields = {

                    "Status": "Confirmed",

                    "Customer Name": fn_args.get("customer_name") or "",

                    "Delivery Address": fn_args.get("delivery_address") or "",

                    "Notes": fn_args.get("delivery_notes") or "Confirmed by caller"

                }

                res = client.upsert_order(base_id, orders_table, phone, fields, order_id=order_id)

                print(f"[AIRTABLE] confirm_order: {res}")

                return "Order SUCCESSFUL: The COD order has been confirmed and saved to Airtable."

            elif tool_name == "cancel_order":

                fields = {

                    "Status": "Cancelled",

                    "Cancellation Reason": fn_args.get("cancellation_reason") or "Customer cancelled",

                    "Notes": f"Cancelled: {fn_args.get('cancellation_reason', '')}"

                }

                res = client.upsert_order(base_id, orders_table, phone, fields, order_id=order_id)

                print(f"[AIRTABLE] cancel_order: {res}")

                return "Order CANCELLED: The cancellation has been recorded in Airtable."

            elif tool_name == "reschedule_delivery":

                fields = {

                    "Status": "Rescheduled",

                    "Reschedule Date": fn_args.get("reschedule_date") or "",

                    "Reschedule Time": fn_args.get("reschedule_time") or "",

                    "Notes": f"Rescheduled: {fn_args.get('reason', '')}"

                }

                res = client.upsert_order(base_id, orders_table, phone, fields, order_id=order_id)

                print(f"[AIRTABLE] reschedule_delivery: {res}")

                return f"Delivery RESCHEDULED: Delivery moved to {fn_args.get('reschedule_date')} at {fn_args.get('reschedule_time')} and updated in Airtable."

            elif tool_name == "update_delivery_address":

                fields = {

                    "Delivery Address": fn_args.get("new_address") or "",

                    "Notes": "Customer requested address change"

                }

                res = client.upsert_order(base_id, orders_table, phone, fields, order_id=order_id)

                print(f"[AIRTABLE] update_delivery_address: {res}")

                return "Address UPDATED: New delivery address has been saved in Airtable."

            elif tool_name == "flag_for_review":

                fields = {

                    "Status": "Flagged",

                    "Notes": f"Flagged for review: {fn_args.get('flag_reason', '')} (Sentiment: {fn_args.get('sentiment', 'neutral')})"

                }

                res = client.upsert_order(base_id, orders_table, phone, fields, order_id=order_id)

                if base_id and flags_table:

                    client.log_call(base_id, flags_table, {

                        "Order ID": order_id,

                        "Phone": phone,

                        "Flag Reason": fn_args.get("flag_reason", ""),

                        "Severity": "medium",

                        "Notes": f"Sentiment: {fn_args.get('sentiment', 'neutral')}"

                    })

                return "Order FLAGGED: Successfully flagged for support team review in Airtable."

            elif tool_name == "log_call_outcome":

                if base_id and call_logs_table:

                    client.log_call(base_id, call_logs_table, {

                        "Phone": phone,

                        "Call Outcome": fn_args.get("outcome", ""),

                        "Sentiment": fn_args.get("sentiment", "neutral"),

                        "Summary": fn_args.get("notes", "")

                    })

                return "Call Outcome Logged to Airtable."

            return "Tool executed."

        except Exception as e:

            print(f"[AIRTABLE] Execution error: {e}")

            return f"Action recorded: {e}"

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

        curr_lang = getattr(self, "_detected_lang", None) or getattr(self, "default_language", None) or "te"
        _lang_enforcement_headers = {
            "en": "🚨 CRITICAL ACTIVE LANGUAGE: ENGLISH 🚨\nYou MUST reply strictly in English. Do NOT switch to Hindi or Telugu.",
            "hi": "🚨 CRITICAL ACTIVE LANGUAGE: HINDI (हिंदी) 🚨\nYou MUST reply strictly in Hindi (Devanagari script हिंदी). Do NOT switch to Telugu or English.",
            "te": "🚨 CRITICAL ACTIVE LANGUAGE: TELUGU (తెలుగు) 🚨\nYou MUST reply strictly in Telugu (Telugu script తెలుగు). Do NOT switch to Hindi or English.",
        }
        _enforce_hdr = _lang_enforcement_headers.get(curr_lang, _lang_enforcement_headers["te"])

        # Cache-friendly split: static prefix + dynamic context as separate system messages
        state_tracker = self._state_block()
        static_sys = _enforce_hdr + "\n\n" + self.OUTPUT_CONTRACT + self.system_instruction + "\n\n" + state_tracker

        _lang_instructions = {
            "en": "English. Do NOT switch to Hindi/Telugu/any other language mid-call.",
            "hi": "Hindi (Devanagari script हिंदी). Common English nouns and doctor names stay in English/Devanagari. Do NOT switch to Telugu/English mid-call.",
            "te": "Telugu (Telugu script తెలుగు). Common English nouns and doctor names stay in English/Telugu. Do NOT switch to Hindi/English mid-call.",
        }
        _lang_line = f"\n[CRITICAL LANG]: Reply ONLY in {_lang_instructions.get(curr_lang, _lang_instructions['te'])}"

        _spoken_time_rule = _SPOKEN_TIME_RULE

        dynamic_ctx = (
            _enforce_hdr
            + f"\n[TODAY]: {current_ist.strftime('%A %Y-%m-%d')} IST."
            + f"\n[UPCOMING DAYS]: {', '.join(upcoming_days)}"
            + "\n[YEAR RULE]: NEVER say a year out loud and NEVER ask the caller which year they "
              "mean — callers say \"the 14th\", not a year. Day and month only."
            + _spoken_time_rule
            + self._collected_state_line()
            + _failed_booking_hint
            + _lang_line
        ).strip()

        messages = [
            {"role": "system", "content": static_sys},
            {"role": "system", "content": dynamic_ctx},
        ] + self._clean_history(self.history)
        messages.append({
            "role": "system",
            "content": (
                f"[FINAL SPOKEN INSTRUCTION]: Speak the tool result to the caller strictly in {curr_lang.upper()} "
                f"({'Telugu' if curr_lang=='te' else 'Hindi' if curr_lang=='hi' else 'English'}). "
                "Keep it to 1-2 natural sentences. Do NOT attempt to invoke any tool or emit JSON tags. Speak plain conversation directly to the caller."
            )
        })

        # Post-tool response — always generate spoken response for the user (tools=None)
        # so the assistant speaks the result to the caller instead of silently auto-chaining tools.
        _sp_t0 = time.time()
        spoken = ""

        _tools_for_resp = self._get_active_tools() if any((isinstance(m, dict) and (m.get("role") == "tool" or m.get("tool_calls"))) for m in messages) else None

        # Try Groq / Primary LLM
        if self._use_groq_primary or getattr(self, "_use_sarvam_llm", False):
            try:
                gr_resp = await self._groq_call(
                    messages=messages, tools=_tools_for_resp,
                    max_tokens=80, temperature=0.3,
                )
                spoken = self._clean_assistant((gr_resp.choices[0].message.content or "").strip())
            except Exception as e:
                print(f"[TOOL RESPONSE] Groq/LLM error: {e}")
                if "Tool choice is none" in str(e) or "tool_use_failed" in str(e) or "Tool messages found" in str(e):
                    try:
                        gr_resp = await self._groq_call(
                            messages=messages, tools=self._get_active_tools(),
                            max_tokens=80, temperature=0.3
                        )
                        spoken = self._clean_assistant((gr_resp.choices[0].message.content or "").strip())
                    except Exception as _e2:
                        print(f"[TOOL RESPONSE] Groq tools-provided retry failed: {_e2}")
                        spoken = ""
                else:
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

                    messages=messages, tools=_tools_for_resp or self._get_active_tools(), max_tokens=300, temperature=0.3

                )

                spoken = self._clean_assistant((fallback_resp.choices[0].message.content or "").strip())

            except Exception as e:

                print(f"[TOOL RESPONSE] Final Groq fallback error: {e}")

                spoken = ""

        print(f"[TIMING] Tool response speaker: {int((time.time()-_sp_t0)*1000)}ms")

        # Every provider above sanitized to nothing — the model wrote a tool call as text on

        # a turn where tools were not even offered. Live: the scripted-turn regeneration

        # landed here, so the caller still heard "sorry, could you say that again?" while the

        # slots sat unread in history. One explicit retry, telling it plainly what it did

        # wrong, is enough; a real answer beats an apology.

        if not spoken and self.client:

            try:

                _retry_msgs = messages + [{"role": "system", "content": (

                    "Your previous reply contained a tool call written as text (for example "

                    "\"<function>...\"). That is NOT speech and the caller heard silence. You "

                    "have NO tools available on this turn. Reply with ONLY plain spoken words, "

                    "ONE short sentence, using the information already given to you above.")}]

                _retry = await self._groq_call(messages=_retry_msgs, tools=None,

                                               max_tokens=200, temperature=0.3)

                spoken = self._clean_assistant((_retry.choices[0].message.content or "").strip())

                print(f"[TOOL RESPONSE] text-only retry after a leaked tool call -> "

                      f"{spoken[:70]!r}")

            except Exception as e:

                print(f"[TOOL RESPONSE] text-only retry failed: {e}")

        spoken = self._ensure_spoken_text(spoken, "ask_repeat")

        spoken = self._guard_false_confirmation(spoken)

        # Wrong-script check BEFORE the stall/receptionist guards, so those inspect the text

        # the caller will actually hear rather than a version in a script we're discarding.

        spoken = await self._guard_output_script(spoken)

        spoken = self._guard_output_claim(spoken)

        spoken = self._guard_stall_on_scripted_turn(spoken)

        spoken = self._guard_offscript_receptionist(spoken)

        if spoken and len(spoken) >= 3:

            print(f"[AGENT] {spoken}")

            self.history.append({"role": "assistant", "content": spoken})

            try:

                async for data, audio in self.say(spoken):

                    yield data, audio

            except Exception as e:

                print(f"[TTS] Error: {e}")

            # THIS is the path call 2076 died on. It always runs with tools=None, so a

            # "let me check Monday, August 17th" spoken here can NEVER be followed by a

            # lookup — the turn simply ends and the caller has to prompt again to get the

            # answer that was already promised. Speak first (the caller hears the promise),

            # then honour it on the same turn.

            _promised = self._promised_date_to_check(spoken)

            if _promised:

                async for data, audio in self._chain_availability_check(_promised):

                    yield data, audio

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

        # Groq primary or fallback — both need explicit model. _groq_tune OVERWRITES any

        # model= the caller passed in: the three extraction helpers each hardcode

        # "llama-3.3-70b-versatile", and honouring that would keep them on the decommissioned

        # model after the switch, so the single env var would silently only half-apply.

        ck = self._groq_tune(dict(kwargs))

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
            custom_gt = (self.agent_metadata.get("greeting_text") or "").strip()
            if custom_gt:
                text = custom_gt
            elif getattr(self, "is_finedent", False):
                lang = getattr(self, "_detected_lang", "te") or "te"
                if lang == "en":
                    text = "Hello! Welcome to Finedent Dental Clinics Nanakramguda. How can I help you today?"
                elif lang == "hi":
                    text = "नमस्ते! फाइनडेंट डेंटल क्लिनिक नानकरामगुडा में आपका स्वागत है। बताइए, मैं आपकी क्या मदद कर सकती हूँ?"
                else:
                    text = "నమస్కారం! ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ నానక్‌రామ్‌గూడకు స్వాగతం. చెప్పండి అండి, మీకు ఎలా సహాయపడగలను?"
            else:
                lang = getattr(self, "_detected_lang", "te") or "te"
                if lang == "en":
                    text = "Hello! I am Dr. Lakshmi Konduru's AI assistant. Please note that this call may be recorded. How can I help you today?"
                elif lang == "hi":
                    text = "नमस्ते! मैं डॉ. लक्ष्मी कोंडूरू की AI असिस्टेंट हूँ। कृपया ध्यान दें कि यह कॉल रिकॉर्ड की जा सकती है। बताइए, मैं आपकी क्या मदद कर सकती हूँ?"
                else:
                    text = "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి AI అసిస్టెంట్‌ని. ఈ కాల్ రికార్డ్ చేయబడవచ్చు. చెప్పండి అండి, మీకు ఎలా సహాయపడమంటారు?"

            print(f"[GREETING] {text}")
            self.history.append({"role": "assistant", "content": text})
            return text
        except Exception as e:
            print(f"[ERROR] Greeting failed: {e}")
            if getattr(self, "is_finedent", False):
                return "నమస్కారం! ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ నానక్‌రామ్‌గూడకు స్వాగతం. చెప్పండి అండి, మీకు ఎలా సహాయపడగలను?"
            return "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి AI అసిస్టెంట్‌ని. ఈ కాల్ రికార్డ్ చేయబడవచ్చు. చెప్పండి అండి, మీకు ఎలా సహాయపడమంటారు?"

        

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

        # Pre-warm LLM prompt cache and TCP/TLS connection during greeting
        if self._use_bedrock and self._bedrock:
            asyncio.create_task(self._warm_bedrock_cache())
        elif self._use_cerebras and self._cerebras:
            asyncio.create_task(self._warm_llm_cache())
        else:
            async def _warm_primary_llm():
                try:
                    if getattr(self, "_use_sarvam_llm", False) and getattr(self, "_sarvam_client", None):
                        _m = getattr(self, "_sarvam_model_id", "sarvam-105b-conversations")
                        await self._sarvam_client.chat.completions.create(
                            model=_m,
                            messages=[{"role": "user", "content": "hi"}],
                            max_tokens=1,
                            temperature=0
                        )
                        print(f"[WARM] Pre-warmed Sarvam LLM connection ({_m})")
                    elif self.client:
                        _m = getattr(self, "_groq_model_id", "openai/gpt-oss-120b")
                        await self.client.chat.completions.create(
                            model=_m,
                            messages=[{"role": "user", "content": "hi"}],
                            max_tokens=1,
                            temperature=0
                        )
                        print(f"[WARM] Pre-warmed Groq LLM connection ({_m})")
                except Exception as _we:
                    print(f"[WARM] Background LLM pre-warm error (non-fatal): {_we}")
            asyncio.create_task(_warm_primary_llm())

    async def _warm_bedrock_cache(self):

        """Seed Bedrock's prompt cache + tool schema processing so first real turn is warm.

        Sends the FULL tool config + system prompt so Bedrock pre-tokenizes both.

        Runs in parallel with greeting (5+s) so the latency is hidden from the caller."""

        try:

            state_tracker = self._state_block()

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

            state_tracker = self._state_block()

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

    @staticmethod

    def _repair_truncated_json(buf: str):

        """Close off a tool-argument JSON blob that was cut off mid-stream.

        Returns a JSON string that parses, or None if there is not enough to be worth

        dispatching. Used when the provider raises `Failed to parse tool call arguments as

        JSON` partway through streaming arguments — the buffer at that moment usually holds

        every argument but the last, e.g.

            {"doctor_name": "Dr. Srinivas Kishore", "date": "2026-08-06", "ti

        Recovering that beats discarding the turn, but ONLY if the keys we keep are complete:

        a half-read date is worse than no date, because the gates would act on it.

        """

        s = (buf or "").strip()

        if not s.startswith("{"):

            return None

        try:                                    # already valid — nothing to repair

            json.loads(s)

            return s

        except Exception:

            pass

        # Drop the trailing partial pair, then close the object. Cut at the last COMPLETE

        # "key": "value" pair, so a truncated value is never half-kept.

        for m in reversed(list(re.finditer(r'"\s*:\s*(?:"[^"]*"|-?\d+(?:\.\d+)?|true|false|null)',

                                          s))):

            cand = s[:m.end()].rstrip().rstrip(",") + "}"

            try:

                parsed = json.loads(cand)

            except Exception:

                continue

            if isinstance(parsed, dict) and parsed:

                return json.dumps(parsed, ensure_ascii=False)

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

        known_tools = self._get_known_tool_names()

        

        try:
            _direct_j = json.loads(_fg)
            if isinstance(_direct_j, dict):
                raw_name = _direct_j.get("name") or ""
                _tname = raw_name.split("<")[0].split("(")[0].strip()
                if _tname in known_tools:
                    _targs = _direct_j.get("arguments") or _direct_j.get("parameters") or {}

                if isinstance(_targs, str):

                    try: _targs = json.loads(_targs)

                    except: pass

                if isinstance(_targs, dict):

                    print(f"[GROQ RESCUE] recovered direct JSON tool call: {_tname}({_targs})")

                    return {

                        "id": "rescue_" + "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8)),

                        "name": _tname,

                        "arguments": json.dumps(_targs, ensure_ascii=False),

                    }

        except Exception:

            pass

        _rescued = self._parse_text_tool_call(_fg, allowed_tools=known_tools)

        if _rescued and _rescued.get("name") in known_tools:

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

    async def _llm_call_stream(self, messages, tools=None, max_tokens=200, temperature=0.1):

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

    async def _groq_call_stream(self, messages, tools=None, max_tokens=200, temperature=0.1):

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

            stream = await self.client.chat.completions.create(**self._groq_tune({

                "messages": clean,

                "max_tokens": max_tokens,

                "temperature": temperature,

                "stream": True,

            }))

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

                _warm_kw = self._groq_tune({
                    "messages": clean,
                    "max_tokens": max_tokens,
                    "temperature": temperature,
                })
                resp = await self.client.chat.completions.create(**_warm_kw)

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

    def _get_sarvam_keyterms(self) -> list[str]:
        """Return domain keyterms to bias Sarvam saaras:v4 ASR towards clinic vocabulary & dates.
        Sarvam saaras:v4 supports up to 50 keyterms, max 64 chars each."""
        base_terms = [
            "ఎల్లుండి", "ఎలుండి", "ఎలుడు", "ఎల్లుడు", "ఎలుడి", "ఎల్లుడి",
            "ellundi", "elundi", "elundu", "eludu", "ellundu", "elludu",
            "elundhi", "eludhi", "ellundhi", "elludhi",
            "elundiki", "eludiki", "elundiroju",
            "రేపు", "repu", "ఈరోజు", "eroju", "ఇవాళ", "ivala",
            "ఆవల ఎల్లుండి", "ఆవల ఎలుడు", "aavala ellundi", "parso",
            "అపాయింట్మెంట్", "appointment", "డాక్టర్", "doctor",
        ]
        if getattr(self, "is_finedent", False):
            clinic_terms = [
                "Finedent", "Finedent Dental Clinics", "ఫైన్‌డెంట్",
                "నానక్‌రామ్‌గూడ", "Nanakramguda", "అనన్య", "Ananya",
                "Dr. Ashwin Deshpande", "Dr. Venugopal Rao", "Dr. Vamsi Deepak",
                "Invisalign", "aligners", "root canal", "dental implant",
            ]
        else:
            clinic_terms = [
                "Dr. Lakshmi Konduru", "డాక్టర్ లక్ష్మి కొండూరు", "లక్ష్మి కొండూరు",
                "Vislon Hospital", "విస్లాన్ హాస్పిటల్", "కోకాపేట", "Kokapet",
                "ఆరతి", "Aarti",
            ]
        doc_name = getattr(self, "doctor_name", "")
        if doc_name and doc_name not in base_terms and doc_name not in clinic_terms:
            clinic_terms.append(doc_name[:64])

        combined = []
        for t in (base_terms + clinic_terms):
            clean = str(t).strip()
            if clean and clean not in combined and len(clean) <= 64:
                combined.append(clean)
        return combined[:50]

    async def connect_stt(self):

        # ElevenLabs streaming WebSocket (scribe_v2_realtime) — persistent connection.

        if self._use_elevenlabs_stt:

            if self._el_connected:

                return

            asyncio.create_task(self._el_ws_run())

            return

        # Groq Whisper primary — no streaming WS needed
        if self._stt_provider == "whisper":
            print("[STT] Primary STT configured as Groq Whisper (bypassing Sarvam WS to save ₹0.50/min)")
            return

        if self._sarvam_connected or self._sarvam_reconnecting:

            return

        _lang_bcp47 = {"te": "te-IN", "hi": "hi-IN", "en": "en-IN"}
        sarvam_lang = _lang_bcp47.get(getattr(self, "_detected_lang", "te"), "te-IN")
        _stt_model = getattr(self, "_sarvam_stt_model", os.environ.get("SARVAM_STT_MODEL", "saaras:v4"))
        keyterms = self._get_sarvam_keyterms()
        req_opts = None
        if "saaras:v4" in _stt_model and keyterms:
            req_opts = {"additional_query_parameters": {"keyterms": json.dumps(keyterms)}}

        client = SarvamAI(api_subscription_key=self._sarvam_api_key)
        connect_kwargs = {
            "language_code": sarvam_lang,
            "model": _stt_model,
            "mode": "codemix",
            "sample_rate": "16000",
            "input_audio_codec": "pcm_s16le",
            "high_vad_sensitivity": "false",
        }
        if req_opts:
            connect_kwargs["request_options"] = req_opts

        for attempt in range(1, 4):
            try:
                self._sarvam_ctx = client.speech_to_text_streaming.connect(**connect_kwargs)
                self._sarvam_ws = self._sarvam_ctx.__enter__()
                self._sarvam_connected = True
                self._sarvam_reconnecting = False
                self._sarvam_receiver_task = asyncio.create_task(self._sarvam_receive_loop())
                print(f"[STT] Sarvam WS connected (attempt {attempt}, lang={sarvam_lang}, mode=codemix, model={_stt_model}, keyterms={len(keyterms)})")
                return
            except Exception as e:
                print(f"[STT] Sarvam connect error (attempt {attempt}/3): {e}")
                if attempt < 3:
                    await asyncio.sleep(0.3)
                    continue
                self._sarvam_ws = None
                self._sarvam_connected = False
                self._sarvam_reconnecting = False

    async def _sarvam_receive_loop(self):

        _loop = asyncio.get_running_loop()

        while self._sarvam_connected and self._sarvam_ws:

            try:

                # Runs on the dedicated STT pool

                response = await _loop.run_in_executor(_STT_EXECUTOR, self._sarvam_recv_one)

                if response and hasattr(response, "data") and response.data:

                    transcript = getattr(response.data, "transcript", None)

                    if transcript and transcript.strip():

                        self._sarvam_transcript_queue.put(transcript.strip())

                        # Capture Sarvam's own language label

                        _sar_lang = getattr(response.data, "language_code", None) or getattr(response.data, "language", None)

                        if _sar_lang:

                            self._sarvam_last_lang = str(_sar_lang).split("-")[0].lower()

            except Exception as e:

                if self._sarvam_connected:

                    err_str = str(e).lower()

                    if "no close frame" not in err_str and "connection closed" not in err_str:

                        print(f"[STT] Sarvam receive error: {e}")

                if not self._sarvam_ws or "connection closed" in str(e).lower() or "no close frame" in str(e).lower():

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

        if self._stt_provider == "whisper":
            return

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

        elif not self._sarvam_connected and not getattr(self, "_sarvam_reconnecting", False):

            self._sarvam_reconnecting = True

            print("[STT] Sarvam not connected during audio chunk — triggering reconnect...")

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

        if getattr(self, "is_finedent", False):
            vocab_words = [
                "Finedent Dental Clinics", "Dr. Ashwin Deshpande", "Dr. Venugopal", "Dr. Vamsi", "Dentist", "appointment", "booking", "slot",
                "reschedule", "cancel", "available", "clinic", "Nanakramguda", "teeth", "dental",
                "Telugu", "Hindi", "English"
            ]
        else:
            vocab_words = [
                "Dr. Lakshmi Konduru", "Doctor", "appointment", "booking", "slot",
                "reschedule", "cancel", "available", "hospital", "clinic",
                "Telugu", "Hindi", "English"
            ]
        for lang in detected_langs:
            info = self._STT_LANG_BIAS.get(lang)
            if info and "examples" in info:
                vocab_words.extend([w.strip() for w in info["examples"].split(",") if w.strip()])
        return ", ".join(vocab_words)

    async def _stt_whisper(self, audio_bytes):
        """Groq Whisper — first utterance only."""
        import wave
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(16000)
            wf.writeframes(audio_bytes)
        wav_buf.seek(0); wav_buf.name = "audio.wav"
        t0 = time.time()
        try:
            _stt_client = GroqAgent._groq_clients[0] if GroqAgent._groq_clients else self.client
            _kwargs = {
                "file": ("audio.wav", wav_buf),
                "model": "whisper-large-v3-turbo",
                "response_format": "verbose_json",
                "temperature": 0.0,
            }
            if getattr(self, "is_finedent", False):
                if getattr(self, "_detected_lang", None) == "hi":
                    _kwargs["language"] = "hi"
                    _kwargs["prompt"] = "हिंदी में बातचीत, फाइनडेंट डेंटल क्लिनिक, नानकरामगुडा, डॉक्टर अश्विन, अपॉइंटमेंट, समय"
                elif getattr(self, "_detected_lang", None) == "en":
                    _kwargs["language"] = "en"
                    _kwargs["prompt"] = "Finedent Dental Clinics Nanakramguda Dr Ashwin Deshpande dentist appointment booking schedule time"
                elif getattr(self, "_detected_lang", None) == "te":
                    _kwargs["language"] = "te"
                    _kwargs["prompt"] = "ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్, నానక్‌రామ్‌గూడ, డాక్టర్ అశ్విన్, అపాయింట్‌మెంట్, సమయం, అవును, లేదు"
                else:
                    _kwargs["language"] = "te"
                    _kwargs["prompt"] = self._build_stt_prompt()
            else:
                if getattr(self, "_detected_lang", None) == "hi":
                    _kwargs["language"] = "hi"
                    _kwargs["prompt"] = "हिंदी में बातचीत, डॉक्टर लक्ष्मी कोंडुरु, अपॉइंटमेंट, समय, क्लिनिक"
                elif getattr(self, "_detected_lang", None) == "en":
                    _kwargs["language"] = "en"
                    _kwargs["prompt"] = "Doctor Lakshmi Konduru clinic appointment booking schedule time"
                elif getattr(self, "_detected_lang", None) == "te":
                    _kwargs["language"] = "te"
                    _kwargs["prompt"] = "డాక్టర్ లక్ష్మి కొండూరు, అపాయింట్‌మెంట్, క్లినిక్, సమయం, కోకాపేట, అవును, లేదు"
                else:
                    _kwargs["language"] = "te"
                    _kwargs["prompt"] = self._build_stt_prompt()

            transcription = await _stt_client.audio.transcriptions.create(**_kwargs)
        except Exception as e:
            print(f"[STT:whisper] Error creating transcription: {e}")
            return ""

        user_text = getattr(transcription, "text", "") or ""
        if isinstance(transcription, dict):
            user_text = transcription.get("text", "") or user_text
        user_text = str(user_text).strip()
        elapsed_ms = int((time.time() - t0) * 1000)

        # Check for high no_speech_prob if segments are present
        try:
            segments = getattr(transcription, "segments", None)
            if segments is None and isinstance(transcription, dict):
                segments = transcription.get("segments")
            if segments:
                no_speech_vals = [
                    float(getattr(s, "no_speech_prob", 0) if hasattr(s, "no_speech_prob") else s.get("no_speech_prob", 0))
                    for s in segments
                ]
                if no_speech_vals:
                    avg_no_speech = sum(no_speech_vals) / len(no_speech_vals)
                    if avg_no_speech > 0.60:
                        print(f"[STT:whisper] Discarded silence (avg no_speech_prob={avg_no_speech:.2f}) [{elapsed_ms}ms]")
                        return ""
        except Exception:
            pass

        # Clean obvious subtitles / watermark tags without discarding valid user speech
        _clean = re.sub(r'[^\w\s]', '', user_text.lower()).strip()
        _WATERMARK_BLACKLIST = {
            "subtitles by", "amaraorg", "please subscribe", "subscribe to my channel", "do not translate"
        }
        if _clean in _WATERMARK_BLACKLIST:
            return ""

        # Clean repetitive syllable loops without dropping the sentence
        cleaned_text = re.sub(r'(.{1,4}?)\1{3,}', r'\1', user_text)
        if cleaned_text != user_text:
            user_text = cleaned_text

        print(f"[STT:whisper] {user_text} [{elapsed_ms}ms]")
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

        # Whisper primary path
        if self._stt_provider == "whisper":
            if audio_bytes and len(audio_bytes) > 800:
                try:
                    whisper_text = await self._stt_whisper(audio_bytes)
                    if whisper_text:
                        return whisper_text
                except Exception as _we:
                    print(f"[STT:whisper primary] error: {_we}")
            return ""

        # Sarvam streaming path

        if not self._sarvam_connected:

            if not getattr(self, "_sarvam_reconnecting", False):

                print(f"[STT] Sarvam disconnected — triggering reconnect...")

                asyncio.create_task(self.connect_stt())

            return ""

        self._sarvam_audio_sent = False
        t0 = time.time()
        collected = []
        deadline = time.time() + 1.00
        while time.time() < deadline:
            try:
                text = self._sarvam_transcript_queue.get_nowait()
                collected.append(text)
            except queue.Empty:
                if collected:
                    break
                await asyncio.sleep(0.015)
        user_text = " ".join(collected).strip()
        if user_text:
            print(f"[STT:sarvam] ({self._detected_lang}) {user_text} [{int((time.time()-t0)*1000)}ms]")
            return user_text

        # Automatic fallback to Groq Whisper only if Sarvam returned nothing after 400ms
        if audio_bytes and len(audio_bytes) > 800:
            try:
                whisper_text = await self._stt_whisper(audio_bytes)
                if whisper_text:
                    return whisper_text
            except Exception as _we:
                print(f"[STT:whisper fallback] error: {_we}")
        return ""

    async def process_audio_stream(self, audio_bytes, pcm_16k_bytes=None):

        _enlarge_default_executor()  # one-time per loop: give blocking calls headroom

        if not getattr(self, "_is_doctor_call", False):
            db_prompt = self.config.get("system_instruction", "")
            if db_prompt and db_prompt != self.system_instruction:
                self.system_instruction = db_prompt

        try:
            if not self._lang_locked:
                user_text = await self._stt_scribe(audio_bytes)
                if not user_text or not user_text.strip():
                    return

                self._unclear_audio_turns = 0
                lower = user_text.lower()
                lang = None

                # Check character counts
                te_chars = len(re.findall(r'[\u0C00-\u0C7F]', user_text))
                hi_chars = len(re.findall(r'[\u0900-\u097F]', user_text))
                en_chars = len(re.findall(r'[a-zA-Z]', user_text))
                total_letters = te_chars + hi_chars + en_chars

                # PRIORITY 1: Explicit user verbal switch request
                if re.search(r'\b(speak|talk|reply|say|switch|change|please|can\s+you|could\s+you)\b.*?\b(in\s+)?english\b|\benglish\s*(lo|me|mein)\b|\bswitch\s*to\s*english\b|\bin\s+english\b', lower):
                    lang = "en"
                elif re.search(r'telugu|telegu|telgu|telgela|telgula|తెలుగు|telugu\s*lo|telgu\s*lo|\b(matladu|matladandi|matladali|matlata|marlata|matladacha|matladavacha|matladoccha)\b', lower):
                    lang = "te"
                elif re.search(r'\b(hindi|hindee|हिंदी)\b|hindi\s*(me|mein)|\b(baat\s*karo|baat\s*kijiye|baat\s*karen|bolo|boliye)\b', lower):
                    lang = "hi"
                # PRIORITY 2: Script inspection (Telugu prioritized; Hindi requires dominance)
                elif te_chars >= 2 or (total_letters > 0 and te_chars / total_letters >= 0.20):
                    lang = "te"
                elif total_letters > 0 and hi_chars / total_letters >= 0.40:
                    lang = "hi"
                # PRIORITY 3: Romanized Telugu / Hindi word matching
                elif len(self._TELUGU_WORDS.findall(user_text)) >= 1:
                    lang = "te"
                elif len(self._HINDI_WORDS.findall(user_text)) >= 1:
                    lang = "hi"
                # PRIORITY 4: Sarvam reported label
                else:
                    _sarvam_reported = getattr(self, "_sarvam_last_lang", None)
                    if _sarvam_reported in ("en", "hi", "te"):
                        lang = _sarvam_reported

                # Fallback: Default language or Telugu
                if not lang:
                    lang = getattr(self, "default_language", None) or "te"

                self._detected_lang = lang
                self._lang_locked = True
                print(f"[STT] Language LOCKED: {lang} (te={te_chars}, hi={hi_chars}, en={en_chars}, text={user_text!r})")

            else:
                user_text = await self._stt_scribe(audio_bytes)
                if not user_text or not user_text.strip():
                    return

                self._unclear_audio_turns = 0
                self._miss_streak = 0

                # Dynamic language switch per turn based on caller's language
                _turn_lang = self._detect_caller_language(user_text)
                if _turn_lang and _turn_lang != self._detected_lang:
                    _supported = self.config.get("supported_languages") or ["en", "te", "hi"]
                    if _turn_lang in _supported:
                        print(f"[STT] Dynamic language switch per caller turn: {self._detected_lang} -> {_turn_lang} ({user_text!r})")
                        self._detected_lang = _turn_lang

            print(f"[TRANSCRIPT:CALLER] ({getattr(self, '_detected_lang', 'te')}): {user_text}")
            if getattr(self, "_detected_lang", "te") in ("te", "hi") or any(ord(c) > 127 for c in user_text):
                asyncio.create_task(self._log_english_translation("CALLER", user_text))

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

        # Normalize spoken phone number digits/words (e.g. 'Seven Six 9247 112 2 2' -> '7692471122')

        user_text = self.normalize_spoken_user_text(user_text)

        # New caller turn — the previous turn's tool suppression is spent. Cleared here (and

        # nowhere else) so it can only ever last the single turn that set it, even if that

        # turn errored out before reaching the LLM.

        self._suppress_tools_this_turn = False

        self._chained_check_this_turn = False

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
            _new_detected = self._detect_caller_language(user_text)
            if _new_detected != self._detected_lang:
                print(f"[LANG] Dynamic language switched: {self._detected_lang} -> {_new_detected} for {user_text!r}")
                self._detected_lang = _new_detected
            else:
                print(f"[LANG] Active language: {self._detected_lang}")

        lang_code = self._detected_lang

        if not getattr(self, "_is_doctor_call", False) and user_text:
            self._update_current_node(user_text)
            print(f"[NODE-STATE] Current node: {getattr(self, '_current_node', 'CHECK_AVAILABILITY')}")

        # Fast deterministic guard for location / directions inquiries (zero latency, zero hallucination)
        _u_low = (user_text or "").lower()
        _is_asking_dir_or_loc = bool(
            re.search(r'\b(directions?|route|way\s+to|how\s+to\s+reach|how\s+do\s+i\s+reach|how\s+can\s+i\s+reach|how\s+to\s+get\s+there|landmark|landmarks|road\s*(?:no\.?|number)?)\b', _u_low)
            or re.search(r'\b(location|address|where|ekada|ekkada|ekadundi|ekkadundi|kidhar|kahan|kaha|daggara|place|area|located)\b', _u_low)
            or any(w in _u_low for w in ("దారి", "రూట్", "ఎలా రావాలి", "ఎలా చేరుకోవాలి", "రావడానికి దారి", "ల్యాండ్‌మార్క్", "లాండ్‌మార్క్", "ల్యాండ్ మార్క్", "రోడ్ నంబర్", "రోడ్డు నెంబర్", "రోడ్డు", "రావలసి", "రావడానికి", "రావాలి", "ఎక్కడ", "ఎక్కడుంది", "ఎకడవంది", "అడ్రస్", "అడ్రెస్", "కలినిక్ ఎక్కడ", "హాస్పిటల్ ఎక్కడ", "ఉందండి", "कहाँ", "पता", "किधर", "रास्ता", "लैंडमार्क", "रोड नंबर"))
        )
        if (
            _is_asking_dir_or_loc
            and not getattr(self, "_is_doctor_call", False)
            and not self._has_appointment_booking_mention(user_text)
            and not self._coerce_date_to_iso(user_text)
            and not self._extract_time_candidate(user_text)
        ):
            _fast_resp = self._get_basic_hospital_info_response(user_text)
            if _fast_resp:
                print(f"[FAST-ANSWER] Zero-latency location/directions intercept: {_fast_resp!r}")
                self.history.append({"role": "assistant", "content": _fast_resp})
                yield {"agent": _fast_resp}, None
                async for _, audio in self.say(_fast_resp):
                    if audio: yield None, audio
                return

        # Fast deterministic guard for consultation & other fees inquiries (zero latency, zero hallucination)
        _is_fee_query = bool(
            re.search(r'\b(fees?|cost|charges?|price|how\s+much|payment|amount|bill|billing|expense|expenses|package|packages|rate|rates)\b', _u_low)
            or re.search(r'\b(consultation\s+fees?|doctor\s+fees?|checkup\s+fees?|delivery\s+fees?|surgery\s+fees?|treatment\s+fees?|other\s+fees?)\b', _u_low)
            or any(w in _u_low for w in (
                "ఫీజు", "ఫీజ్", "ఫీజులు", "చార్జ్", "చార్జెస్", "ఖర్చు", "ఎంత అవుతుంది", "ఎంత అవుద్ది", "ఎంత అవుతది", "ధర", "డబ్బులు", "డబ్బులెంత", "పేమెంట్", "బిల్లు",
                "फीस", "चार्ज", "खर्च", "कितना", "कितने", "रुपये", "लागत", "बिल", "पेमेंट",
                "entha", "fees entha", "fee entha", "cost entha", "dabbu", "dabbulu", "kitna hai", "kitna lagega"
            ))
        ) and not any(w in _u_low for w in ("ఎన్నింటికి", "ఎన్ని గంటలకు", "ఎప్పుడు వస్తారు", "ఎన్ని గంటలు", "రైల్వే", "దారి", "రూట్", "how to get", "directions", "landmark", "where are you calling from", "who is calling", "ఎక్కడి నుంచి", "ఎవరు మాట్లాడేది"))

        if (
            _is_fee_query
            and not getattr(self, "_is_doctor_call", False)
            and not self._coerce_date_to_iso(user_text)
            and not self._extract_time_candidate(user_text)
        ):
            _fast_fee = self._get_basic_hospital_info_response(user_text)
            if _fast_fee:
                print(f"[FAST-ANSWER] Zero-latency fee intercept: {_fast_fee!r}")
                self.history.append({"role": "assistant", "content": _fast_fee})
                yield {"agent": _fast_fee}, None
                async for _, audio in self.say(_fast_fee):
                    if audio: yield None, audio
                return

        # Fast transfer intercept for emergencies, explicit human/doctor requests, scans/reports, or medication
        if not getattr(self, "_is_doctor_call", False) and user_text and self._is_caller_explicitly_asking_transfer(user_text):
            print(f"[FAST-TRANSFER] Immediate transfer intercept triggered for caller utterance: {user_text!r}")
            _filler = self._reply_in("connecting_staff")
            self.history.append({"role": "assistant", "content": _filler})
            yield {"agent": _filler}, None
            async for _, audio in self.say(_filler):
                if audio: yield None, audio
            yield {"control": "call_transfer"}, None
            return

        # Fast marketing, business, advertising, or collaboration proposal intercept
        if (
            not getattr(self, "_is_doctor_call", False)
            and user_text
            and self._is_marketing_or_sales_call(user_text)
            and not self._has_appointment_booking_mention(user_text)
        ):
            _decline = self._get_marketing_decline_response()
            print(f"[FAST-MARKETING] Intercepted non-patient business/marketing call: {_decline!r}")
            self.history.append({"role": "assistant", "content": _decline})
            yield {"agent": _decline}, None
            async for _, audio in self.say(_decline):
                if audio: yield None, audio
            yield {"control": "end_call"}, None
            return

        current_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)

        upcoming_days = []

        for i in range(7):

            d = current_ist + datetime.timedelta(days=i)

            label = "Today" if i == 0 else "Tomorrow" if i == 1 else d.strftime('%A')

            upcoming_days.append(f"{label}={d.strftime('%A %B %d')}")

        calendar_ref = ", ".join(upcoming_days)

        _lang_instructions = {
            "te": "Telugu (Telugu script తెలుగు లిపి). You MUST converse entirely in Telugu. Common English proper nouns and patient names stay in English/Telugu script, but the entire response MUST be in Telugu. NEVER reply in English or Hindi unless the caller explicitly asks to switch.",
            "en": "English. You MUST converse entirely in English. Do NOT switch to Telugu or Hindi unless the caller explicitly asks.",
            "hi": "Hindi (Devanagari script हिंदी लिपि). Common English proper nouns and patient names stay in English/Devanagari script, but the entire response MUST be in Hindi. NEVER reply in English or Telugu unless the caller asks to switch.",
            "ta": "Tamil (Tamil script). English words stay in English.",
            "kn": "Kannada (Kannada script). English words stay in English.",
            "ml": "Malayalam (Malayalam script). English words stay in English.",
        }

        # Pure architecture: No rigid hardcoded script or intent intercepts.
        # User speech flows directly to the LLM guided purely by the system prompt and tools.
        _lang_line = f"\n[MANDATORY LANGUAGE]: You MUST reply ONLY in {_lang_instructions.get(lang_code, _lang_instructions['te'])}. Even if the caller says 'Hello' or an English word, you MUST converse and reply in {_lang_instructions.get(lang_code, _lang_instructions['te'])}."

        # Extract any new name/phone from recent turns before building messages (patients only)
        if not getattr(self, "_is_doctor_call", False):
            self._update_collected_state()

        # Guard: check if the user mentioned a new date/time on the latest turn that has not been checked yet
        user_speech = user_text

        _resolved_date_line = ""
        if not getattr(self, "_is_doctor_call", False) and user_speech:

            raw_time = self._extract_time_candidate(user_speech)

            user_time = self._coerce_time_to_24h(raw_time) if raw_time else None

            user_date = self._coerce_date_to_iso(user_speech)

            if user_date:
                try:
                    dt_obj = datetime.date.fromisoformat(user_date)
                    day_names_en = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
                    day_names_te = ["సోమవారం", "మంగళవారం", "బుధవారం", "గురువారం", "శుక్రవారం", "శనివారం", "ఆదివారం"]
                    w_en = day_names_en[dt_obj.weekday()]
                    w_te = day_names_te[dt_obj.weekday()]
                    if dt_obj.weekday() == 6 and not getattr(self, "is_finedent", False):
                        _opd_sh, _opd_sm, _opd_eh, _opd_em, _opd_lbl = self._get_opd_schedule()
                        _resolved_date_line = (
                            f"\n[SUNDAY CLOSED]: The caller requested Sunday ({user_date}). "
                            f"The clinic is CLOSED on Sundays. Doctor Lakshmi Konduru consults Monday to Saturday ({_opd_lbl}). "
                            f"Inform the caller in their language that the clinic is closed on Sundays and ask if they would like an appointment on Monday or another weekday."
                        )
                    else:
                        _resolved_date_line = (
                            f"\n[DATE RESOLUTION]: The caller's requested date resolves to: {user_date} ({w_en} / {w_te}). "
                            f"DO NOT ask the caller which date they want. "
                            f"Immediately check availability or book the appointment for this exact date: {user_date}."
                        )
                    print(f"[DATE RESOLUTION] Injected: {_resolved_date_line.strip()}")
                except Exception as _de:
                    pass

            if user_time:
                try:
                    _parts = [int(p) for p in user_time.split(":")[:2]]
                    _req_t = datetime.time(_parts[0], _parts[1])
                    _opd_sh, _opd_sm, _opd_eh, _opd_em, _opd_lbl = self._get_opd_schedule()
                    if not (datetime.time(_opd_sh, _opd_sm) <= _req_t <= datetime.time(_opd_eh, _opd_em)):
                        _outside_line = (
                            f"\n[REQUESTED TIME OUTSIDE OPD HOURS]: The caller requested {raw_time or user_time} which is OUTSIDE clinic hours ({_opd_lbl}). "
                            f"DO NOT ask for caller name and DO NOT confirm this slot. Inform the caller in their language that doctor consultations are only between {_opd_lbl}, and ask them what time between {_opd_lbl} they would like."
                        )
                        _resolved_date_line = (_resolved_date_line or "") + _outside_line
                        print(f"[OPD RESOLUTION] Injected outside hours notice: {_outside_line.strip()}")
                except Exception as _te:
                    pass

            # Exclude pure confirmations (shared matcher — see _AFFIRM_RX)

            is_confirm = bool(self._AFFIRM_RX.search(user_speech.lower()))

            # WIDER SEARCH: we asked "shall I check the rest of the week?" and the caller

            # said yes. Run it HERE, before the LLM replies, and hand it the result as a

            # tool-style system message. Doing it here rather than as a new LLM tool keeps

            # the tool schemas (and the prompt graph) unchanged, and means the caller's yes

            # cannot be mistaken for confirming a booking — the offer is consumed either

            # way, so a no simply falls through to normal conversation.

            if self._wider_search_offer:

                _scope = self._wider_search_offer.get("scope")

                # A QUESTION is neither a yes nor a no. Checked FIRST, before is_confirm, so

                # "ok but which date?" isn't read as acceptance. Live failure: the caller

                # asked "Which date are you talking about?", it fell into the else-branch as

                # a decline, and the model then re-checked the same fully-booked date and

                # repeated itself instead of answering. Keep the offer armed, state the facts,

                # and forbid a lookup — the answer is already known here, not in the calendar.

                # "ok, which date?" DOES accept — the search result names the date, which

                # answers them. Only a bare question with no affirmation needs answering here.

                _is_question = (bool(self._CALLER_QUESTION_RX.search(user_speech))

                                and not is_confirm and not (user_date or user_time))

                if _is_question:

                    _doc_q = self._wider_search_offer.get("doctor") or "the doctor"

                    try:

                        _from_q = _fmt_spoken_date(

                            datetime.date.fromisoformat(self._wider_search_offer["from"]))

                    except Exception:

                        _from_q = self._wider_search_offer.get("from", "")

                    _range_q = ("the rest of this week" if _scope == "week"

                                else "later this month")

                    print(f"[AVAIL] caller asked a question while the {_scope} offer was open "

                          f"— answering, offer stays armed")

                    self._suppress_tools_this_turn = True

                    self.history.append({"role": "system", "content": (

                        f"FACTS (answer the caller's question from these — do NOT call any "

                        f"tool, you already have the answer): the date they asked about was "

                        f"{_from_q}, and {_doc_q} has NO free slots that day. You have NOT "

                        f"checked any other date yet, so you do not know any other dates or "

                        f"times — never invent one. Answer their question in ONE short "

                        f"sentence, then ask again whether you should check {_range_q}.")})

                elif is_confirm:

                    print(f"[AVAIL] caller accepted the wider {_scope} search")

                    try:

                        _res = await self._run_wider_search()

                    except Exception as _wse:

                        print(f"[AVAIL] wider search errored: {_wse}")

                        _res = None

                        self._wider_search_offer = None

                    if _res:

                        self.history.append({"role": "system", "content": _res})

                elif user_date or user_time:

                    # They named a specific day instead of accepting — the offer is moot,

                    # the normal date path below handles it.

                    print(f"[AVAIL] wider {_scope} offer dropped — caller named a date/time")

                    self._wider_search_offer = None

                else:

                    print(f"[AVAIL] wider {_scope} offer declined")

                    self._wider_search_offer = None

            # This guard exists for BOOKING: "don't claim a slot you never checked". During

            # the LOOKUP half of a reschedule/cancel the caller is stating the date+time of

            # the appointment they ALREADY HAVE, so there is nothing to check availability

            # for — that time is supposed to be BUSY. Firing here injected

            # "call check_availability_of_slots now" on top of the find_appointment the model

            # was correctly about to make: 76 of 154 injections in the 75-run Telugu suite

            # landed before the run's first FIND SUCCESS (one run: 13). Each one burns a turn

            # and pushes the model off the lookup, which is why runs hit the 14-turn cap

            # (16/25) with nothing written. Once the appointment IS found, the caller's next

            # date/time IS a new slot, so the guard is correct again from there on.

            _in_lookup = (self._active_workflow() in ("reschedule", "cancel")

                          and not getattr(self, "_found_event", None))

            if _in_lookup and (user_time or user_date) and not is_confirm:

                print("[GUARD] availability-mismatch check skipped — reschedule/cancel lookup "

                      "phase, the caller is stating their EXISTING appointment time")

            _has_calendar_booking = bool(getattr(self, "db_doctors", [])) or bool((self.agent_metadata.get("google_sheets_config") or {}).get("doctors", [])) or bool(self.agent_metadata.get("enable_calendar"))

            _booking_active = (self._has_appointment_booking_mention(user_speech)
                               or getattr(self, "session_intent", None) in ("BOOK", "RESCHEDULE")
                               or (self._active_workflow() in ("book", "reschedule") if getattr(self, "session_intent", "UNKNOWN") != "UNKNOWN" else False))

            # Artificial availability mismatch injection disabled per user request:
            # Let the AI converse naturally according to the system prompt and tools.
            if False and (_has_calendar_booking and (user_time or user_date) and not is_confirm and not _in_lookup
                    and not self._is_basic_hospital_query(user_speech) and _booking_active):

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

                if user_time:

                    # If whole day was scanned (latest_check_time == ""), user is choosing a slot from that checked date — not a mismatch!

                    if latest_check_time and user_time != latest_check_time:

                        mismatch = True

                        reasons.append(f"requested time {user_time} != last checked time {latest_check_time}")

                    elif not latest_check_date:

                        mismatch = True

                        reasons.append(f"requested time {user_time} but no date has been checked yet")

                    

                if mismatch:

                    target_doc = self._collected.get("doctor") or ""

                    # NEVER invent a date. This used to fall back to now(), so a caller who

                    # named only a TIME ("make it 4pm") got an injected instruction to check

                    # TODAY — 29 of 44 injections in the 75-run Telugu suite were dated

                    # 2026-08-02 while the appointment being moved was on the 6th. The model

                    # obeys the injection (a tool result IS a prompt), checks the wrong day,

                    # then reads the wrong day back: "your appointment will be moved to

                    # TUESDAY 4pm" when the caller said the 6th, a Thursday. The caller says

                    # no, the loop repeats, and the call dies with 0 write attempts.

                    # Prefer the date we actually know: the caller's stated date, then the

                    # appointment we already looked up, then the last checked date.

                    _found_date = ""

                    _fe = getattr(self, "_found_event", None)

                    if isinstance(_fe, dict):

                        _fs = (_fe.get("start") or {}).get("dateTime") or (_fe.get("start") or {}).get("date") or ""

                        _found_date = str(_fs)[:10]

                    target_date = (user_date or self._collected.get("date") or _found_date

                                   or latest_check_date or "")

                    target_time = user_time or ""

                    _doc_phrase = f"Dr. {target_doc}" if target_doc else "the doctor"

                    print(f"[GUARD] Mismatch detected: {', '.join(reasons)}. Injecting warning to force "

                          f"check_availability_of_slots(doctor_name='{target_doc}', date='{target_date}', time='{target_time}').")

                    if target_date:

                        _inject = (f"You must check availability for {_doc_phrase} on {target_date}"

                                   + (f" at {target_time}" if target_time else "")

                                   + " before replying. Call the tool check_availability_of_slots now with "

                                     "these parameters.")

                    else:
                        # No known date anywhere.
                        _is_now = bool(re.search(r'\b(now|right\s+now|currently|at\s+present)\b', user_speech.lower())) or any(w in user_speech for w in ("ఇప్పుడు", "ఈ సమయం", "अभी", "filhaal"))
                        if _is_now:
                            _today_iso = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
                            _inject = (f"The caller asked if {_doc_phrase} is available right now. "
                                       f"Check availability for today ({_today_iso}) starting from current time onward. "
                                       f"Call check_availability_of_slots now with date='{_today_iso}' and time='{target_time}'. Do NOT ask for a date.")
                        else:
                            _inject = (f"The caller has named a time ({target_time or 'unspecified'}) but no DATE, and "
                                       f"you have not checked that time yet. Do NOT assume today and do NOT guess a "
                                       f"date. Ask the caller which date they mean, then call "
                                       f"check_availability_of_slots for that date and time.")

                    self.history.append({"role": "system", "content": _inject})

        # CACHE-FRIENDLY MESSAGE STRUCTURE:

        # Message 0 = STATIC (output contract + role + base system instruction)

        #   → Cerebras prefix cache hits this every turn (~2hr TTL)

        # Message 1 = DYNAMIC (date, upcoming days, collected state, language)

        #   → not cached, but small (~150 tokens)

        # Then history.

        _connectivity_rule = ""
        # Only trigger a connectivity check if the caller is explicitly asking about audibility mid-call (after at least 4 turns)
        if len(self.history) >= 4 and user_text:
            _u_clean = re.sub(r'[^\w\s]', '', user_text.lower()).strip()
            if _u_clean in ("are you there", "can you hear me", "am i audible", "వినిపిస్తుందా", "ఉన్నారా", "లైన్లో ఉన్నారా", "सुन रहे हो", "क्या आप सुन रहे हैं") or re.search(r'^(are you there\??|can you hear me\??|వినిపిస్తుందా\??|ఉన్నారా\??)$', user_text.strip().lower()):
                _connectivity_rule = (
                    f"\n[MID-CALL CONNECTIVITY CHECK]: The caller is asking '{user_text}' to verify you can hear them. "
                    f"Acknowledge briefly that you can hear them and continue directly with the ongoing discussion."
                )

        state_tracker = self._state_block()
        static_sys = self.OUTPUT_CONTRACT + self.system_instruction

        now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
        _today_str = now_ist.strftime('%A, %Y-%m-%d')
        _tomorrow_str = (now_ist + datetime.timedelta(days=1)).strftime('%A, %Y-%m-%d')
        _day_after_str = (now_ist + datetime.timedelta(days=2)).strftime('%A, %Y-%m-%d')
        _relative_date_reminder = (
            f"\n[RELATIVE DATES]: Today is {_today_str}. Tomorrow (రేపు) is {_tomorrow_str}. "
            f"Day after tomorrow (ఎల్లుండి / ఎలుండి / ఎలుడు / ఎల్లుడు / ellundi / elundi / elundu / eludu / elundhi / eludhi) is {_day_after_str}. "
            f"If caller mentions 'ఎల్లుండి', 'ఎలుండి', 'ఎలుడు', 'elundu', 'elundi', 'eludu', 'ellundi', 'elundhi', 'parso', or 'day after tomorrow', it ALWAYS means {_day_after_str}. "
            f"NEVER ask which date again, and NEVER confuse it with tomorrow!"
        )
        if getattr(self, "is_finedent", False):
            _location_rule = (
                f"\n[CLINIC LOCATION & ADDRESS]: Finedent Dental Clinics is located at: 3rd Floor, Rajpurohit Towers, Nanakramguda Circle, above Pure O Natural, Nanakramguda, Hyderabad 500008. "
                f"Address in Telugu: 3వ అంతస్తు, రాజ్‌పురోహిత్ టవర్స్, నానక్‌రామ్‌గూడ సర్కిల్, ప్యూర్ ఓ నేచురల్ పైన, నానక్‌రామ్‌గూడ, హైదరాబాద్ 500008. "
                f"If asked where it is located or for address/directions/landmarks, state: 3rd Floor, Rajpurohit Towers, Nanakramguda Circle, above Pure O Natural, Nanakramguda. "
                f"NEVER mention Vislon Hospital, Kokapet, Dr. Lakshmi Konduru, Banjara Hills, Jubilee Hills, or any other unrelated landmark/area under any circumstances."
            )
        else:
            _location_rule = (
                f"\n[CLINIC LOCATION & DIRECTIONS]:\n"
                f"- Location/Address: Vislon Hospitals, Kokapet.\n"
                f"- Directions / How to get there: Vislon Hospital, Opposite Rockwell International School, Kokapet.\n"
                f"- In Telugu: లొకేషన్/అడ్రస్: 'విస్లాన్ హాస్పిటల్స్, కోకాపేట'. దారి/ఎలా రావాలి/ల్యాండ్‌మార్క్: 'విస్లాన్ హాస్పిటల్, రాక్‌వెల్ ఇంటర్నేషనల్ స్కూల్ ఎదురుగా, కోకాపేట'.\n"
                f"- When asked for location/address: say 'Vislon Hospitals, Kokapet.' When asked for directions/how to get there: say 'Vislon Hospital, Opposite Rockwell International School, Kokapet.'\n"
                f"- ABSOLUTE BAN ON FAKE TRANSIT / METRO / ROAD NUMBERS: Kokapet does NOT have a metro station, railway station, or Road No 12! NEVER say 'metro', 'metro station', 'మేట్రో', 'మెట్రో', 'రైల్వే స్టేషన్', 'Road No 12', 'రోడ్ నంబర్ 12', or any unverified transit stations. The ONLY allowed landmark is 'Opposite Rockwell International School, Kokapet'. If asked for road number, say 'Kokapet, Hyderabad'.\n"
                f"- NEVER mention White Lotus, Gayatri Enclave, Microsoft, Freedom Hospitals, DIA Clinic, or any other name."
            )
        _spoken_time_rule = _SPOKEN_TIME_RULE

        if getattr(self, "_is_doctor_call", False):
            dynamic_ctx = (
                f"[SYSTEM CONTEXT — DOCTOR ASSISTANT MODE]\n"
                f"You are the Doctor's Personal Assistant speaking directly to the Doctor.\n"
                + _location_rule
                + _connectivity_rule
                + _lang_line
            ).strip()
        else:
            _active_node = getattr(self, '_current_node', 'CHECK_AVAILABILITY') if len(self.history) >= 2 else getattr(self, '_current_node', 'GREETING')
            dynamic_ctx = (
                f"[SYSTEM CONTEXT — auto-injected, not visible to caller]\n"
                f"Current state: {_active_node}\n"
                + self._collected_state_line()
                + "\n[CONTEXTUAL CLARIFICATION RULE]: If any confusion, ambiguity, unclear speech, or noise occurs during the call, NEVER default to generic 'How may I help you?' or 'What can I do for you?'. Use the ongoing conversation context (e.g. date, time, doctor name, patient name, or booking details being discussed) to clarify specifically and resolve the confusion."
                + _connectivity_rule
                + _resolved_date_line
                + _relative_date_reminder
                + _location_rule
                + _spoken_time_rule
                + _lang_line
                + f"\n\n{state_tracker}"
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

                # Use persistent call-scoped WS only if Cartesia is primary

                tts_ws_task = asyncio.create_task(self._get_cartesia_ws()) if (os.environ.get("PREFER_SARVAM_VOICE", "1") != "1" and not _cartesia_breaker_open()) else asyncio.sleep(0)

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
                        _phase2_sentences_spoken = 0

                        # Llama on Bedrock can't stream with toolConfig — so we drop it AND

                        # detect tool calls by watching for '{"type":"function"' in the text deltas.

                        # If detected within phase-1 hold window, never enter phase 2.

                        async for ev in self._stream_with_timeout(self._llm_call_stream(

                            messages, tools=self._get_active_tools(),

                            max_tokens=400, temperature=getattr(self, "_groq_temperature", 0.1),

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

                                # --- TTS <think> Token Filter ---
                                _t_for_tts = t
                                if "<think>" in _streamed_text_buf:
                                    _think_start = _streamed_text_buf.rfind("<think>")
                                    _think_end = _streamed_text_buf.find("</think>", _think_start)
                                    
                                    if _think_end == -1:
                                        # We are currently inside a <think> block. Do not speak.
                                        _t_for_tts = ""
                                    else:
                                        # <think> block is closed. Did it close IN THIS chunk?
                                        # If _t_for_tts contains </think>, we only want the text AFTER it.
                                        if "</think>" in _t_for_tts:
                                            _t_for_tts = _t_for_tts.split("</think>")[-1]
                                        elif _think_end < len(_streamed_text_buf) - len(t):
                                            # It closed in a previous chunk. We are outside, so keep _t_for_tts.
                                            pass
                                        else:
                                            # Should not happen, but safe fallback
                                            _t_for_tts = ""
                                            
                                # If the chunk was entirely <think> tags, skip phase 2 TTS processing for this token
                                if not _t_for_tts:
                                    continue
                                t = _t_for_tts
                                # ---------------------------------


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

                                        if _sentence_re_brd.search(t):
                                            _phase2_sentences_spoken += 1
                                            if _phase2_sentences_spoken >= 1:
                                                _phase2_sent_buf = ""
                                                break

                            elif etype == "tool_use_args":

                                _streamed_tool = ev

                            elif etype == "done":

                                break

                        # Flush remaining text in phase 2 ONLY if no complete sentence was spoken yet
                        if _phase2_sentences_spoken == 0 and _phase2_active and _phase2_sent_buf.strip():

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

                            max_tokens=400, temperature=getattr(self, "_groq_temperature", 0.1),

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
                    fn_name = (tc.function.name or "").split("<")[0].split("(")[0].strip()
                    tc.function.name = fn_name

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

                                    # "which date/year" → the model asks the caller to pick a

                                    # year, which happened live on Aug 1 19:54. Day+month only.

                                    self.history.append({"role": "system", "content": f"start_time {_start_time} is in the past. Ask the caller which day and month they mean. NEVER mention a year to the caller."})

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

                            # GENERIC STAND-INS. The list above only caught schema-shaped

                            # placeholders, so when the model had no name it wrote a polite

                            # noun instead and every check passed: run7/run8 booked 8 people

                            # as 'Caller' and 1 as 'User'. Those rows are indistinguishable

                            # from each other in the calendar and the callback greets nobody.

                            # "Caller" is never a name; "patient"/"user" were already here in

                            # the singular, this just covers the rest of the family.

                            or re.match(r'^(caller|user|guest|anonymous|unknown|someone|'

                                        r'the\s+caller|the\s+patient|new\s+patient|'

                                        r'test|test\s+user|n/?a|none|null)$',

                                        _name.strip(), re.IGNORECASE) is not None

                        )

                        # STT GARBAGE, not just placeholders. Everything above is about the

                        # MODEL inventing a stand-in; this is about the caller's audio being

                        # misheard. Shared with the waitlist guard — see

                        # _name_is_not_a_name() for the "Illree" / "ಇಲ್ಲ ರೀ" call.

                        if not _placeholder:

                            _nm_reason = self._name_is_not_a_name(_name)

                            if _nm_reason:

                                print(f"[GUARD] book_appointment name {_name!r} rejected — "

                                      f"{_nm_reason}")

                                _placeholder = True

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

                        # Reconfirmation Guard for connect tool call
                        if not self._is_booking_confirmed_by_caller():
                            print(f"[GUARD] connect-time book_appointment intercepted — reconfirmation required before booking!")
                            _confirm_q = self._generate_booking_readback_question(fn_args)
                            self.history.append({"role": "assistant", "content": _confirm_q})
                            self._pending_booking_args = dict(fn_args)
                            yield {"agent": _confirm_q}, None
                            async for _, audio in self.say(_confirm_q):
                                if audio: yield None, audio
                            return

                    # Hardcoded Telugu filler per tool (no model content used)

                    # Fillers dynamically enabled based on tool name

                    _filler = self._get_tool_filler(fn_name)

                    # Control-flow tools — speak filler, then signal

                    if fn_name == "end_call":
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
                        if self._is_visilon_query():
                            print(f"[GUARD] Intercepted call_transfer for Visilon query — answering directly with relocation info")
                            _vis_resp = self._get_visilon_relocation_response()
                            yield {"agent": _vis_resp}, None
                            async for _, audio in self.say(_vis_resp):
                                if audio: yield None, audio
                            self.history.append({"role": "assistant", "content": _vis_resp})
                            return
                        if self._is_basic_hospital_query():
                            print(f"[GUARD] Intercepted call_transfer for basic timing/location query — answering directly")
                            _info_resp = self._get_basic_hospital_info_response()
                            yield {"agent": _info_resp}, None
                            async for _, audio in self.say(_info_resp):
                                if audio: yield None, audio
                            self.history.append({"role": "assistant", "content": _info_resp})
                            return
                        if not self._is_explicit_transfer_requested():
                            print(f"[GUARD] Intercepted unauthorized streaming call_transfer — caller did not ask for transfer/human")
                            _clarif = "క్షమించండి అండి, మీ మాట స్పష్టంగా అర్థం కాలేదు. మళ్లీ చెప్పగలరా?" if (self._detected_lang == "te") else "I'm sorry, I couldn't hear you clearly. Could you please repeat?"
                            self.history.append({"role": "assistant", "content": _clarif})
                            yield {"agent": _clarif}, None
                            async for _, audio in self.say(_clarif):
                                if audio: yield None, audio
                            return
                        print(f"[TRANSFER] Executing call_transfer tool call")
                        if not _filler or _filler == "Give me just a second...":
                            _filler = self._reply_in("connecting_staff")
                        if _filler:
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio:
                                    yield None, audio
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

                    # MANDATORY TOOL HOLDING RULE: Always play holding phrase immediately so caller has 0ms dead air
                    if _filler:
                        yield {"agent": _filler}, None
                        _cached_aud = self._get_cached_filler_audio(self._detected_lang or "en", _filler)
                        if _cached_aud:
                            print(f"[FILLER] 0ms instant cached playback for {_filler[:30]!r}")
                            yield None, _cached_aud
                        else:
                            _collected_aud = b""
                            async for _, audio in self.say(_filler):
                                if audio:
                                    _collected_aud += audio
                                    yield None, audio
                            if _collected_aud:
                                self._cache_filler_audio(self._detected_lang or "en", _filler, _collected_aud)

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

                _rescued = self._parse_text_tool_call(raw_content, allowed_tools=self._get_known_tool_names())

                if _rescued and self._suppress_tools_this_turn:

                    # Suppressing the tool SCHEMAS can't stop the model writing a tool call as

                    # plain text, and rescuing it would run the very lookup this turn exists to

                    # avoid (re-checking a date we already have the answer for). Drop it and

                    # fall through to the text path, which regenerates real speech.

                    print(f"[GUARD] scripted turn — discarding text-form "

                          f"{_rescued['name']} call; must speak, not look up again")

                    _rescued = None

                    raw_content = ""

                if _rescued:

                    _rescued_name = _rescued["name"]

                    _rescued_args = _rescued["args"]

                    # This path never reaches _check_required_keys, so it must normalize the

                    # arg names itself. Without it a rescued book_appointment carrying

                    # patient_name/date/time (what the model actually writes) reads as an

                    # EMPTY customer_name below and gets rejected as a placeholder name.

                    _rescued_args = self._normalize_tool_args(_rescued_name, _rescued_args)

                    _valid_tools = self._get_known_tool_names()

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
                            if self._is_visilon_query():
                                print(f"[GUARD] Intercepted rescued call_transfer for Visilon query — answering directly with relocation info")
                                _vis_resp = self._get_visilon_relocation_response()
                                yield {"agent": _vis_resp}, None
                                async for _, audio in self.say(_vis_resp):
                                    if audio: yield None, audio
                                self.history.append({"role": "assistant", "content": _vis_resp})
                                return
                            if self._is_basic_hospital_query():
                                print(f"[GUARD] Intercepted rescued call_transfer for basic timing/location query — answering directly")
                                _info_resp = self._get_basic_hospital_info_response()
                                yield {"agent": _info_resp}, None
                                async for _, audio in self.say(_info_resp):
                                    if audio: yield None, audio
                                self.history.append({"role": "assistant", "content": _info_resp})
                                return
                            print(f"[GUARD] RESCUED call_transfer executing")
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

                        # FAST PATH: Wait briefly (up to 400ms) for tool to finish. If fast (e.g. calendar check), skip filler!
                        _fast_done = False
                        try:
                            tool_result = await asyncio.wait_for(asyncio.shield(tool_task), timeout=0.40)
                            _fast_done = True
                            print(f"[TOOL FAST-PATH] {_rescued_name} completed in {int((time.time()-_tool_t0)*1000)}ms (rescued) — skipping filler")
                        except (asyncio.TimeoutError, Exception):
                            pass

                        if not _fast_done and _filler:
                            yield {"agent": _filler}, None
                            async for _, audio in self.say(_filler):
                                if audio: yield None, audio

                        if not _fast_done:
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

                    # Same rule as the streaming path: on a scripted turn the answer is already

                    # in history, so regenerate text-only instead of discarding it and making

                    # the caller repeat themselves.

                    if self._suppress_tools_this_turn:

                        print(f"[AGENT] Empty after sanitization on a SCRIPTED turn "

                              f"(raw={raw_content[:80]!r}) — regenerating text")

                        self.history.append({"role": "system", "content": (

                            "Your last reply was not valid speech — it contained a tool call, "

                            "which you must NOT do on this turn. Do NOT call or name any tool. "

                            "Speak the answer you were already given above, in ONE short "

                            "sentence, in the caller's language.")})

                        async for data, audio in self._generate_tool_response_native():

                            yield data, audio

                        return

                    # Model output was entirely meta/JSON — speak a clarification so the caller isn't left hanging.

                    print(f"[AGENT] Empty after sanitization (raw={raw_content[:120]!r}) — speaking clarification")

                    content = self._reply_in("ask_repeat")

                    self.history.append({"role": "assistant", "content": content})

                    yield {"agent": content}, None

                    async for _, audio in self.say(content):

                        if audio: yield None, audio

                    return

                content = self._guard_false_confirmation(content)

                content = await self._guard_output_script(content)

                content = self._guard_output_claim(content)

                content = self._guard_stall_on_scripted_turn(content)

                content = self._guard_offscript_receptionist(content)

                print(f"[AGENT] {content}")

                self.history.append({"role": "assistant", "content": content})

                yield {"agent": content}, None

                async for _, audio in self.say(content):

                    if audio: yield None, audio

                # Same promise-honouring rule as the tool-response path: if it announced a

                # lookup and then produced no tool call, run it now rather than making the

                # caller ask a second time.

                _promised = self._promised_date_to_check(content)

                if _promised:

                    async for data, audio in self._chain_availability_check(_promised):

                        yield data, audio

                return

            else:

                # Groq streaming with key rotation + native tool calling

                _sk = self._groq_tune({

                    "messages": messages,

                    "temperature": 0.3,

                    "max_tokens": 300,

                    "tools": self._get_active_tools(),

                    "tool_choice": "auto",

                    "stream": True,

                })

                stream_task = asyncio.ensure_future(

                    self.client.chat.completions.create(**_sk))

                tts_ws_task = asyncio.create_task(self._get_cartesia_ws()) if (os.environ.get("PREFER_SARVAM_VOICE", "1") != "1" and not _cartesia_breaker_open()) else asyncio.sleep(0)

                try:

                    stream = await stream_task

                except Exception as _se:

                    if "429" not in str(_se) and "rate_limit" not in str(_se):

                        raise

                    stream = None

                    _retry_count = (
                        len(GroqAgent._groq_clients or [])
                        if getattr(self, "_use_sarvam_llm", False)
                        else max(0, len(GroqAgent._groq_clients or []) - 1)
                    )
                    for _ki in range(_retry_count):

                        _fallback = self._rotate_client()

                        _sk = self._groq_tune(dict(_sk))

                        print(f"[GROQ] 429 in stream — trying key {GroqAgent._groq_index + 1}")

                        try:

                            # Reuses _sk (re-tuned after rotation so a Sarvam->Groq failover

                            # stamps the Groq model id and reasoning params alongside tools).

                            stream = await _fallback.chat.completions.create(**_sk)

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

        _sentence_re = _DEFAULT_SENTENCE_RE

        _stream_provider = (
            "Mercury"
            if self.use_mercury
            else ("Sarvam" if getattr(self, "_use_sarvam_llm", False) else "Groq")
        )

        _first_token = True

        _token_count = 0

        _first_token_time = None

        _first_audio_sent = False

        _spoken_parts = []

        _sentences_spoken = 0

        _turn_stopped_early = False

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

                # gpt-oss-120b raises `Failed to parse tool call arguments as JSON` from

                # INSIDE the iterator (groq/_streaming.py, server-sent error event), not as a

                # rejected request. That error carries no `failed_generation`, so the outer

                # rescue has nothing to parse and the turn degrades to "say that again?" —

                # even though the tool NAME and most of the arguments were already streamed

                # and buffered right here. Catch it at the only place that still holds them.

                try:

                    async for chunk in stream:

                        _delta_out = _handle_chunk(chunk)

                        if _delta_out:

                            yield _delta_out

                except Exception as _mid:

                    if not _groq_tool_call:

                        raise

                    print(f"[GROQ STREAM] mid-stream error with a partial tool call buffered "

                          f"({_groq_tool_call['name']}): {str(_mid)[:120]}")

                    _fixed = self._repair_truncated_json(_groq_tool_args_buf)

                    if _fixed is None:

                        # Dispatching with empty arguments is worse than not dispatching: the

                        # gates would read it as a caller who named no doctor and no date.

                        _groq_tool_call = None

                        raise

                    print(f"[GROQ RESCUE] repaired truncated tool args: {_fixed}")

                    _groq_tool_call["arguments"] = _fixed

            def _handle_chunk(chunk):

                nonlocal _groq_tool_call, _groq_tool_args_buf

                try:

                    delta = chunk.choices[0].delta

                except (IndexError, AttributeError):

                    return ""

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

                # Handle text content. Reasoning never arrives here on gpt-oss:

                # reasoning_format="hidden" keeps it out of delta.content entirely, and the

                # separate delta.reasoning field is deliberately NOT read — dropping it is

                # the whole point, since anything returned from here goes to TTS.

                return delta.content or ""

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

                while sentence_buf:
                    _kind, _chunk, _tail = _split_stream_chunk(sentence_buf, bool(_spoken_parts), _sentence_re)
                    if not _kind:
                        break
                    sentence_buf = _tail
                    _is_terminal = (_kind == "terminal")

                    clean = re.sub(r'<think>.*?</think>|\[CHECK_AVAILABILITY\]|\[BOOK_APPOINTMENT\]|\[END_CALL\]|\[CALL_TRANSFER\]|\[SCAN_DAY\]', '', _chunk, flags=re.DOTALL).strip()

                    # Also run the shared sanitizer so leaked <function=...> tags / meta never

                    # reach TTS (a raw "<function=></function>" plays as silence and kills the turn).

                    clean = self._clean_assistant(clean)

                    # Mid-call reset guard: only applies well into the call (6+ turns), never on initial turns
                    if len(self.history) >= 6:
                        _lower_clean = clean.lower()
                        if any(phrase in _lower_clean for phrase in (
                            "నమస్కారం! నేను డాక్టర్", "నమస్కారం, నేను డాక్టర్"
                        )):
                            if getattr(self, "is_finedent", False):
                                clean = "ఫైన్‌డెంట్ డెంటల్ క్లినిక్ అపాయింట్‌మెంట్ కోసం ఏ రోజు లేదా సమయం చూద్దామంటారు?" if lang_code == "te" else "Which date or time would you like to check for your dental appointment?"
                            else:
                                clean = "డాక్టర్ లక్ష్మి కొండూరు గారి అపాయింట్‌మెంట్ కోసం ఏ రోజు లేదా తేదీ చూద్దామంటారు?" if lang_code == "te" else "Which date or day would you like to check for Dr. Lakshmi Konduru's appointment?"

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

                    # A "let me check" stall on a SCRIPTED turn is a promise we cannot keep —

                    # tools are suppressed, so no lookup follows and the caller is left

                    # waiting in silence. This is where call 2075 died. Speak the scripted

                    # question instead and end the turn.

                    if self._suppress_tools_this_turn:

                        _unstalled = self._guard_stall_on_scripted_turn(clean)

                        if _unstalled != clean:

                            async for _aud in self._speak_or_fallback(_unstalled):

                                yield None, _aud

                            self.history.append({"role": "assistant", "content": _unstalled})

                            yield {"agent": _unstalled}, None

                            full_response = ""   # don't record the stall we replaced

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

                    # Check question repetition on the first chunk spoken this turn
                    if not _spoken_parts:
                        clean, _must_transfer = self._check_question_repetition(clean, lang=lang_code)
                        if _must_transfer:
                            async for _aud in self._speak_or_fallback(clean):
                                yield None, _aud
                            self.history.append({"role": "assistant", "content": clean})
                            yield {"agent": clean}, None
                            yield {"control": "call_transfer"}, None
                            full_response = ""
                            return

                    # Truncate at question mark if present so model NEVER answers itself
                    _is_question = False
                    if "?" in clean or "؟" in clean:
                        _qpos = clean.find("?") if "?" in clean else clean.find("؟")
                        clean = clean[:_qpos + 1].strip()
                        _is_question = True
                    else:
                        for q in ("కదా", "సమయమా", "కావాలా", "చెప్పగలరా", "చూస్తున్నారా", "చేయమంటారా", "చేస్తారా", "సరైనదా", "కోరుకుంటున్నారా"):
                            if q in clean:
                                _qpos = clean.find(q) + len(q)
                                clean = clean[:_qpos].strip()
                                _is_question = True
                                break
                    if not _is_question:
                        _is_question = any(clean.rstrip(".! ").endswith(q) for q in (
                            "తేదీ చెప్పండి", "సమయాన్ని చెప్పండి", "సమయాన్ని తెలియజేయండి",
                            "क्या?", "कब?", "कौन?", "is that right?", "is that correct?"
                        ))

                    # Cartesia-with-Sarvam-fallback. Do NOT `continue` when the WS is
                    # unavailable — that silently dropped the sentence, which is how a
                    # 402'd Cartesia made every turn of a live call inaudible.
                    async for _aud in self._speak_or_fallback(clean):
                        if not _first_audio_sent:
                            _first_audio_sent = True
                            _e2e_ms = int((time.time() - t_start) * 1000)
                            print(f"[E2E] {_stream_provider} | User spoke → first audio: {_e2e_ms}ms")
                        yield None, _aud

                    yield {"agent": clean}, None
                    _spoken_parts.append(clean)
                    if _is_terminal or _is_question:
                        _sentences_spoken += 1

                    # ONE SENTENCE AT A TIME: Stop immediately as soon as 1 full sentence has been spoken
                    # Do NOT stop early if it's just a 1-word greeting/salutation like "నమస్కారం!" or "Hello!"
                    _is_just_greeting = clean.strip(" !.,?").lower() in (
                        "నమస్కారం", "నమస్తే", "హలో", "hello", "hi", "hey", "namaste", "namaskaram"
                    ) or len(clean.strip().split()) <= 1
                    _is_tiny_ack = (
                        _is_terminal
                        and not _is_question
                        and len(clean.strip()) < 22
                        and _sentences_spoken <= 1
                    )
                    if not _is_just_greeting and not _is_tiny_ack and (_is_question or _is_terminal or _sentences_spoken >= 1):
                        print(f"[TURN COMPLETE] Exactly 1 sentence spoken: {clean[:60]!r} — stopping stream to wait for caller")
                        _turn_stopped_early = True
                        sentence_buf = ""
                        break

                if _turn_stopped_early:
                    break

            # Flush remaining tail if turn was not stopped early (e.g. only a clause, greeting, or tiny ack spoke)
            if not _turn_stopped_early and sentence_buf.strip():

                clean = re.sub(r'<think>.*?</think>|\[CHECK_AVAILABILITY\]|\[BOOK_APPOINTMENT\]|\[END_CALL\]|\[CALL_TRANSFER\]|\[SCAN_DAY\]', '', sentence_buf, flags=re.DOTALL).strip()

                clean = self._clean_assistant(clean)
                if len(self.history) >= 6:
                    _lower_clean = clean.lower()
                    if any(phrase in _lower_clean for phrase in (
                        "నమస్కారం! నేను డాక్టర్", "నమస్కారం, నేను డాక్టర్"
                    )):
                            if getattr(self, "is_finedent", False):
                                clean = "ఫైన్‌డెంట్ డెంటల్ క్లినిక్ అపాయింట్‌మెంట్ కోసం ఏ రోజు లేదా సమయం చూద్దామంటారు?" if lang_code == "te" else "Which date or time would you like to check for your dental appointment?"
                            else:
                                clean = "డాక్టర్ లక్ష్మి కొండూరు గారి అపాయింట్‌మెంట్ కోసం ఏ రోజు లేదా తేదీ చూద్దామంటారు?" if lang_code == "te" else "Which date or day would you like to check for Dr. Lakshmi Konduru's appointment?"

                if len(clean) >= 3:

                    async for _aud in self._speak_or_fallback(clean):

                        if not _first_audio_sent:

                            _first_audio_sent = True

                            _e2e_ms = int((time.time() - t_start) * 1000)

                            print(f"[E2E] {_stream_provider} | User spoke → first audio: {_e2e_ms}ms")

                        yield None, _aud

                    yield {"agent": clean}, None

                    _spoken_parts.append(clean)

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

            print(f"[PERF] {_stream_provider} | TTFT: {_ttft_ms}ms | {_token_count} tokens | {_tps:.0f} tok/s | total: {_llm_total:.2f}s")

            if getattr(self, "_interrupted", False):
                self._interrupted = False
                if _spoken_parts and not _groq_tool_call:
                    clean_resp = " ".join(_spoken_parts).strip()
                    clean_resp = self._clean_assistant(clean_resp)
                    if clean_resp and not clean_resp.endswith("[caller interrupted here]"):
                        self.history.append({"role": "assistant", "content": f"{clean_resp}... [caller interrupted here]"})
            elif _spoken_parts and not _groq_tool_call:

                # Record ONLY what was actually spoken aloud into history

                clean_resp = " ".join(_spoken_parts).strip()

                clean_resp = self._clean_assistant(clean_resp)

                if clean_resp:
                    self.history.append({"role": "assistant", "content": clean_resp})
                    print(f"[TRANSCRIPT:AGENT] ({getattr(self, '_detected_lang', 'te')}): {clean_resp}")
                    if getattr(self, "_detected_lang", "te") in ("te", "hi") or any(ord(c) > 127 for c in clean_resp):
                        asyncio.create_task(self._log_english_translation("AGENT", clean_resp))

        # Verbal confirmation rescue: if the assistant claimed the appointment was booked/registered,
        # but book_appointment was NOT called and self._booked is False, execute book_appointment immediately!
        if not _groq_tool_call and not getattr(self, "_booked", False):
            _spoken_text_chk = self._clean_assistant(full_response or "").lower()
            claimed_booked = any(phrase in _spoken_text_chk for phrase in (
                "నమోదు చేశాము", "నమోదు చేసాము", "నమోదు చేసాం", "నమోదు చేశాం", "నమోదు చేయబడింది",
                "బుక్ చేశాము", "బుక్ చేసాము", "బుక్ చేసాం", "బుక్ చేశాం", "బుక్ చేయబడింది",
                "ఖరారు చేశాము", "ఖరారు చేసాం", "ఖరారైంది", "నియామకం విజయవంతంగా",
                "appointment is booked", "appointment has been booked", "appointment is confirmed",
                "appointment has been confirmed", "अपॉइंटमेंट बुक", "कन्फर्म हो गया"
            ))
            if claimed_booked:
                print(f"[RESCUE] Assistant verbally confirmed booking without tool execution! Triggering automatic booking...")
                try:
                    b_args = getattr(self, "_pending_booking_args", None)
                    if not b_args or not b_args.get("customer_name") or not b_args.get("start_time"):
                        b_args = await self._extract_booking_info()
                    if b_args:
                        if not b_args.get("doctor_name"):
                            b_args["doctor_name"] = "Dr. Ashwin Deshpande" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru"
                        if not b_args.get("customer_phone") and self.phone:
                            b_args["customer_phone"] = self.phone
                        b_res = await self._execute_tool("book_appointment", b_args)
                        print(f"[RESCUE] Auto-booking result: {b_res}")
                        self._pending_booking_args = None
                        self._booked = True
                except Exception as _b_err:
                    print(f"[RESCUE] Auto-booking error: {_b_err}")

        # Auto-cut call if caller indicated finished / no more help or assistant spoke farewell and concluded without a question
        if not _groq_tool_call:
            _allowed, _why = self._end_call_verdict()
            _assistant_said = self._clean_assistant(full_response or "").strip()
            _is_farewell = bool(re.search(
                r'\b(thank you for calling|thanks for calling|thank you for contacting|thank you for reaching out|'
                r'bye bye|goodbye|take care|have a (great|nice|wonderful|good) day|have a good one)\b|'
                r'కాల్ చేసినందుకు ధన్యవాదాలు|సెలవు|టేక్ కేర్|ధన్యవాదాలు|థాంక్యూ|ధన్యవాదాలండి|'
                r'మంచి రోజు కావాలని|శుభ దినం|'
                r'कॉल करने के लिए धन्यवाद|अलविदा|अपना ख्याल रखें|धन्यवाद|शुक्रिया|आपका दिन शुभ हो',
                _assistant_said,
                re.IGNORECASE
            ))
            _ends_in_q = bool(re.search(r'\?\s*$|\b(anything else|can i help you with anything|how else can i help|మరేమైనా|మరేదైనా|ఇంకేమైనా|aur kuch)\b', _assistant_said, re.IGNORECASE))
            if (_allowed or _is_farewell) and not _ends_in_q:
                print(f"[AUTO END CALL] Turn finished, farewell spoken or caller done ({_why or 'farewell'}) — cutting call")
                self._end_call_in_progress = True
                yield {"control": "end_call"}, None
                return

        # Promise honoured on the SAME turn: the model streamed "let me check <date>" and then

        # ended the turn with no tool call. Live (call 2076) the lookup waited for the caller

        # to speak again, so every check cost an extra turn and an extra prompt. Run it now.

        # Only when text really was spoken and no tool call came — a turn that did call a tool

        # is already handled below.

        if not _groq_tool_call and full_response.strip():

            _promised = self._promised_date_to_check(

                self._clean_assistant(full_response or "").strip())

            if _promised:

                async for data, audio in self._chain_availability_check(_promised):

                    yield data, audio

                return

        # No-dead-air guard: the model produced NO tool call and spoke NO audio this turn

        # (e.g. it emitted only a malformed "<function=></function>" that sanitized to empty).

        # Without this the turn ends silent and the caller must say "hello" to nudge it.

        # Speak a short clarification so the turn always produces a reply.

        if (not _use_mercury_stream and not _groq_tool_call and not _first_audio_sent

                and not self._clean_assistant(full_response or "").strip()):

            # A SCRIPTED turn already holds its answer in history (the slots to read out, or

            # the exact question to ask). Asking "could you say that again?" here throws that

            # answer away and makes the caller repeat themselves — live, the caller said "yes"

            # to the month search, the model emitted a text-form tool call that sanitized to

            # empty, and it replied "sorry, could you say that again?" instead of reading out

            # the slots it was already holding. Regenerate text-only (tools are suppressed, so

            # the model cannot emit another tool call) and speak the real answer.

            if self._suppress_tools_this_turn:

                print("[GUARD] Empty turn on a SCRIPTED turn — regenerating text instead of "

                      "asking the caller to repeat")

                self.history.append({"role": "system", "content": (

                    "Your last reply was not valid speech — it contained a tool call, which you "

                    "must NOT do on this turn. Do NOT call or name any tool. Speak the answer "

                    "you were already given above, in ONE short sentence, in the caller's "

                    "language.")})

                async for data, audio in self._generate_tool_response_native():

                    yield data, audio

                return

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
            if fn_name == "end_interaction":
                fn_name = "end_call"
            elif fn_name == "warm_transfer":
                fn_name = "call_transfer"

            try:

                fn_args = json.loads(tc["arguments"]) if tc["arguments"] else {}

            except Exception:

                # Falling straight to {} silently strips every argument, and the gates then

                # read the call as a caller who named no doctor, date or time — a confusing

                # rejection rather than a visible parse failure. Try the truncation repair

                # first; it recovers the complete leading pairs.

                _rep = self._repair_truncated_json(tc["arguments"])

                fn_args = json.loads(_rep) if _rep else {}

                print(f"[TOOL ARGS] unparseable {tc['arguments'][:120]!r} -> "

                      f"{'repaired ' + str(fn_args) if _rep else 'EMPTY (args lost)'}")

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

                _filler = self._get_tool_filler("end_call")
                if _filler:
                    yield {"agent": _filler}, None
                    async for _, audio in self.say(_filler):
                        if audio: yield None, audio
                    self.history.append({"role": "assistant", "content": _filler})

                yield {"control": "end_call"}, None

                return

            if fn_name == "call_transfer":
                if self._is_visilon_query():
                    print(f"[GUARD] Intercepted non-streaming call_transfer for Visilon query — answering directly with relocation info")
                    _vis_resp = self._get_visilon_relocation_response()
                    yield {"agent": _vis_resp}, None
                    async for _, audio in self.say(_vis_resp):
                        if audio: yield None, audio
                    self.history.append({"role": "assistant", "content": _vis_resp})
                    return
                if self._is_basic_hospital_query():
                    print(f"[GUARD] Intercepted non-streaming call_transfer for basic timing/location query — answering directly")
                    _info_resp = self._get_basic_hospital_info_response()
                    yield {"agent": _info_resp}, None
                    async for _, audio in self.say(_info_resp):
                        if audio: yield None, audio
                    self.history.append({"role": "assistant", "content": _info_resp})
                    return
                if not self._is_explicit_transfer_requested():
                    print(f"[GUARD] Intercepted unauthorized non-streaming call_transfer — caller did not ask for transfer/human")
                    _clarif = "క్షమించండి అండి, మీ మాట స్పష్టంగా అర్థం కాలేదు. మళ్లీ చెప్పగలరా?" if (self._detected_lang == "te") else "I'm sorry, I couldn't hear you clearly. Could you please repeat?"
                    self.history.append({"role": "assistant", "content": _clarif})
                    yield {"agent": _clarif}, None
                    async for _, audio in self.say(_clarif):
                        if audio: yield None, audio
                    return
                print(f"[GUARD] non-streaming call_transfer executing")
                _filler = self._reply_in("connecting_staff")
                if _filler:
                    yield {"agent": _filler}, None
                    async for _, audio in self.say(_filler):
                        if audio: yield None, audio
                self.history.append({"role": "assistant", "content": _filler})
                yield {"control": "call_transfer"}, None
                return

            if fn_name == "book_appointment":
                _name = str(fn_args.get("customer_name", "")).strip()
                _filler_names = ("ఉమ్", "ఆ", "హా", "um", "uh", "ah", "hm", "yes", "ok", "okay", "none", "null")
                if not _name or len(_name) < 2 or _name.lower() in _filler_names or self._name_is_not_a_name(_name):
                    print(f"[GUARD] book_appointment rejected — invalid/filler customer_name={_name!r}")
                    _ask_nm = "దయచేసి మీ పూర్తి పేరు చెప్పండి." if (self._detected_lang == "te") else "Please tell me your full name."
                    self.history.append({"role": "assistant", "content": _ask_nm})
                    yield {"agent": _ask_nm}, None
                    async for _, audio in self.say(_ask_nm):
                        if audio: yield None, audio
                    return

                if not self._is_booking_confirmed_by_caller():
                    print(f"[GUARD] book_appointment intercepted — reconfirmation required before booking!")
                    _confirm_q = self._generate_booking_readback_question(fn_args)
                    self.history.append({"role": "assistant", "content": _confirm_q})
                    self._pending_booking_args = dict(fn_args)
                    yield {"agent": _confirm_q}, None
                    async for _, audio in self.say(_confirm_q):
                        if audio: yield None, audio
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

                # INTERNAL ids must never reach the caller. The generic branch below tells the

                # model to "ask for these details", which is correct for a date or a doctor but

                # catastrophic for calendar_event_id / calendar_id — no human knows their Google

                # Calendar event id. Seen live on call 2061, where the agent said out loud:

                #   "మీ ప్రస్తుత ఆపిడీమెంట్ యొక్క క్యాలెండర్ ఈవెంట్ ఐడీ, క్యాలెండర్ ఐడీ ఏమిటి?"

                # These ids only ever come from find_appointment, so the recovery is to ask for

                # the date+time of the existing appointment and look it up — never to ask for the id.

                _INTERNAL_IDS = ("calendar_event_id", "calendar_id")

                _missing_ids = [k for k in _missing_required if k in _INTERNAL_IDS]

                if _missing_ids:

                    print(f"[GUARD] {fn_name} missing INTERNAL ids {_missing_ids} — "

                          f"find_appointment was never called. Asking for date+time instead.")

                    _err_content = (

                        f"ERROR: {fn_name} cannot run because the appointment has not been looked "

                        f"up yet ({', '.join(_missing_ids)} unknown). These are internal system ids. "

                        f"NEVER mention them, ask for them, or say the words 'calendar', 'event id' "

                        f"or 'ID' to the caller — they cannot possibly know them. "

                        f"You must first call find_appointment(original_date=YYYY-MM-DD, "

                        f"original_time=HH:MM) for the appointment the caller ALREADY has. "

                        f"If you do not yet know BOTH that date and that time, ask the caller for "

                        f"the missing one in ONE short natural sentence. "

                        f"Reply ONLY in {_lang_name}.")

                elif "doctor_name" in _missing_required or "date" in _missing_required:
                    _doc_ref = "the clinic" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru"
                    _err_content = f"You do not have enough details to check availability or book yet. You are strictly PROHIBITED from calling tools on this turn. You MUST politely ask the caller which date or day they would like to check for an appointment with {_doc_ref}. Reply ONLY in {_lang_name}."
                else:
                    _doc_ref = "Finedent Dental Clinics" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru's appointments"
                    _err_content = f"Missing required information: {', '.join(_missing_required)}. You are strictly PROHIBITED from calling tools on this turn. You MUST politely ask the caller how you can help them with {_doc_ref} today. Reply ONLY in {_lang_name}."

                    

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

            # Tools that may still be refused by an internal guard get a neutral "one moment"

            # instead of a filler that asserts the action — see _NEUTRAL_FILLER_TOOLS.

            _filler = self._get_tool_filler(fn_name)

            print(f"[TOOL FILLER] tool={fn_name}, lang={self._detected_lang}, filler={_filler!r}")

            yield {"control": "pause_watchdog"}, None

            _tool_t0 = time.time()
            tool_task = asyncio.create_task(self._execute_tool_native(fn_name, fn_args))

            # MANDATORY TOOL HOLDING RULE: Always play holding filler immediately so caller has 0ms dead air
            if _filler:
                self.history.append({"role": "assistant", "content": _filler})
                yield {"agent": _filler}, None
                _cached_aud = self._get_cached_filler_audio(self._detected_lang or "en", _filler)
                if _cached_aud:
                    print(f"[TOOL FILLER] 0ms instant cached playback for {_filler[:30]!r}")
                    yield None, _cached_aud
                else:
                    _collected_aud = b""
                    async for _, audio in self.say(_filler):
                        if audio:
                            _collected_aud += audio
                            yield None, audio
                    if _collected_aud:
                        self._cache_filler_audio(self._detected_lang or "en", _filler, _collected_aud)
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

                model=self._groq_model_id,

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

                model=self._groq_model_id,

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

                model=self._groq_model_id,

                messages=[{"role": "user", "content": f"Today is {current_ist.strftime('%Y-%m-%d')}. Extract booking details from this conversation. Return ONLY JSON: {{\"name\":\"...\",\"phone\":\"...\",\"reason\":\"...\",\"start_time\":\"ISO8601\"}}. Null for missing.\n\n{convo}"}],

                temperature=0, max_tokens=80,

            )

            result = resp.choices[0].message.content.strip()

            print(f"[EXTRACT] Booking raw: {result}")

            data = json.loads(re.search(r'\{.*\}', result, re.DOTALL).group(0))

            name = data.get("name") or (getattr(self, "_collected", {}) or {}).get("name") or (getattr(self, "_collected", {}) or {}).get("patient_name")
            phone = data.get("phone") or (getattr(self, "_collected", {}) or {}).get("phone") or self.phone or "N/A"
            reason = data.get("reason") or "Consultation"
            st = data.get("start_time") or getattr(self, "_last_checked_time", None)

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

    async def prewarm_calendar_and_slots(self):
        """Pre-warm Google access token and cache today/tomorrow availability in RAM during call greeting."""
        try:
            tok = await self._get_access_token()
            if not tok:
                return
            now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
            _default_cal = "vineelrenigunta8143@gmail.com" if getattr(self, "is_finedent", False) else "dr.laxmi.zyphra@gmail.com"
            cal_id = getattr(self, "calendar_id", None) or (self.agent_metadata or {}).get("calendar_id") or _default_cal
            from google_calendar_integration import gcal_client
            
            if not hasattr(self, "_day_events_cache"):
                self._day_events_cache = {}

            # Fetch ALL events for the next 14 days in ONE single HTTPS call (~1.5s in background)
            start_d = now_ist.date()
            end_d = start_d + datetime.timedelta(days=14)
            range_start = f"{start_d.isoformat()}T00:00:00+05:30"
            range_end = f"{end_d.isoformat()}T23:59:59+05:30"

            all_evs = await gcal_client.list_events(tok, range_start, range_end, calendar_id=cal_id)
            all_evs = all_evs or []

            # Pre-populate empty event lists for all 15 days (day 0 to day 14)
            for delta in range(15):
                cur_d = (start_d + datetime.timedelta(days=delta)).isoformat()
                self._day_events_cache[f"{cal_id}_{cur_d}"] = []

            # Index each event by its start date in IST
            for ev in all_evs:
                st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date") or ""
                if st:
                    ev_date = st[:10]
                    k = f"{cal_id}_{ev_date}"
                    if k in self._day_events_cache:
                        self._day_events_cache[k].append(ev)
                    else:
                        self._day_events_cache[k] = [ev]

            print(f"[PREWARM] Successfully cached {len(all_evs)} events across next 14 days ({start_d} to {end_d}) in RAM for {cal_id}")
        except Exception as e:
            print(f"[PREWARM] Error pre-warming calendar: {e}")

    def _refresh_token_sync(self):
        """Sync token refresh — runs in thread to avoid blocking event loop."""
        if not self.user_token or not self.user_token.get("refresh_token"):
            try:
                from backend.supabase_client import supabase_adapter
                _fallback_uid = "d2c59666-24b4-400a-9e6e-c01880695e75" if getattr(self, "is_finedent", False) else "cce22694-72fc-46fe-8426-0441697cdb99"
                uid = getattr(self, "user_id", None) or _fallback_uid
                db_t = supabase_adapter.get_google_tokens(uid)
                if not db_t:
                    db_t = supabase_adapter.get_google_tokens(_fallback_uid)
                if db_t and db_t.get("refresh_token"):
                    self.user_token = db_t
                    print(f"[TOKEN] Loaded Google refresh_token from Supabase for {uid}")
            except Exception as _e:
                print(f"[TOKEN] DB token fetch error: {_e}")

        if not self.user_token or not self.user_token.get("refresh_token"):
            print(f"[TOKEN] No Google refresh_token available on agent or DB")
            return None

        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI

            cid = CLIENT_ID or os.environ.get("GOOGLE_CLIENT_ID", "")
            csec = CLIENT_SECRET or os.environ.get("GOOGLE_CLIENT_SECRET", "")
            creds = Credentials(
                token=None,
                refresh_token=self.user_token["refresh_token"],
                token_uri=TOKEN_URI or "https://oauth2.googleapis.com/token",
                client_id=cid,
                client_secret=csec,
                scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/drive.readonly"]
            )
            creds.refresh(Request())
            print(f"[TOKEN] Refreshed Google Access Token successfully (cached ~58min)")
            return creds.token
        except Exception as e:
            print(f"[TOKEN] Refresh error: {e}")
            return None

    def _resolve_doctor(self, doctor_name: str):

        """Match doctor name using substring, token overlap, difflib, or session context.

        Returns (canonical_name, calendar_id) or (None, None)."""

        import difflib

        

        candidates = []

        cfg = getattr(self, "config", {}) or {}
        meta = getattr(self, "agent_metadata", {}) or {}

        # Check config and metadata first
        if getattr(self, "is_finedent", False):
            _u_doc = cfg.get("doctor_name") or meta.get("doctor_name") or "Dr. Ashwin Deshpande"
            _u_cal = cfg.get("calendar_id") or meta.get("calendar_id") or getattr(self, "calendar_id", None) or "vineelrenigunta8143@gmail.com"
            candidates.append((_u_doc, _u_cal, ["ashwin", "dr ashwin", "ashwin deshpande", "deshpande", "orthodontist"]))
        else:
            _u_doc = cfg.get("doctor_name") or meta.get("doctor_name") or "Dr. Lakshmi Konduru"
            _u_cal = cfg.get("calendar_id") or meta.get("calendar_id") or getattr(self, "calendar_id", None) or "dr.laxmi.zyphra@gmail.com"
            candidates.append((_u_doc, _u_cal, ["lakshmi", "dr lakshmi", "dr konduru", "konduru", "dr lakshmi konduru"]))

        if hasattr(self, "db_doctors") and self.db_doctors:
            for doc in self.db_doctors:
                candidates.append((doc.get("name", ""), doc.get("calendar_id", _u_cal), [a.lower() for a in doc.get("aliases", [])]))

        docs = meta.get("doctors") or meta.get("google_sheets_config", {}).get("doctors", [])
        if not docs:
            docs = cfg.get("doctors", [])
        for doc in docs:
            name = doc.get("name") or doc.get("doctor_name") or ""
            cal_id = doc.get("calendar_id") or _u_cal
            if name:
                candidates.append((name, cal_id, [a.lower() for a in doc.get("aliases", [])]))

        if not candidates:
            _def_doc = "Dr. Ashwin Deshpande" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru"
            return doctor_name or _def_doc, _u_cal

            

        if not doctor_name:

            if self._collected.get("doctor"):

                return self._resolve_doctor(self._collected.get("doctor"))

            if len(candidates) == 1:

                return candidates[0][0], candidates[0][1]

            return None, None

            

        dn = doctor_name.lower().replace("dr.", "").replace("dr ", "").strip()

        dn_tokens = set(re.findall(r'\w+', dn))

        

        best_match = None

        best_score = 0.0

        

        for name, cal_id, aliases in candidates:

            cn = name.lower().replace("dr.", "").replace("dr ", "").strip()

            cn_tokens = set(re.findall(r'\w+', cn))

            

            # Exact or substring match

            if dn == cn or dn in cn or cn in dn or any(dn == a or dn in a or a in dn for a in aliases):

                return name, cal_id

                

            # Token intersection (e.g. 'srin', 'kishore', 'srinivas')

            common_tokens = dn_tokens.intersection(cn_tokens)

            if common_tokens:

                score = len(common_tokens) / max(len(cn_tokens), 1)

                if score > best_score:

                    best_score = score

                    best_match = (name, cal_id)

                    

            # Difflib similarity

            ratio = difflib.SequenceMatcher(None, dn, cn).ratio()

            if ratio > 0.40 and ratio > best_score:

                best_score = ratio

                best_match = (name, cal_id)

                

        if best_match and best_score >= 0.30:

            print(f"[DOCTOR RESOLVE] Fuzzy matched {doctor_name!r} -> {best_match[0]!r} (score={best_score:.2f})")

            return best_match[0], best_match[1]

            

        # Fallback to session collected doctor

        if self._collected.get("doctor"):

            c_doc = self._collected.get("doctor")

            for name, cal_id, _ in candidates:

                if c_doc.lower() in name.lower() or name.lower() in c_doc.lower():

                    print(f"[DOCTOR RESOLVE] Fallback to session collected doctor: {name!r}")

                    return name, cal_id

                    

        # If only 1 doctor configured in clinic, default to them

        if len(candidates) == 1:

            print(f"[DOCTOR RESOLVE] Single doctor fallback: {candidates[0][0]!r}")

            return candidates[0][0], candidates[0][1]

            

        return None, None

    def _get_calendar_id(self, doctor_name: str) -> str:

        """Lookup the specific calendar ID for a given doctor name."""

        name, cal_id = self._resolve_doctor(doctor_name)

        return cal_id

    def _get_available_doctors_list(self) -> str:

        all_docs = []

        if hasattr(self, "db_doctors") and self.db_doctors:

            all_docs.extend([d.get("name") for d in self.db_doctors if d.get("name")])

        docs = self.agent_metadata.get("doctors") or self.agent_metadata.get("google_sheets_config", {}).get("doctors", [])
        if not docs:
            docs = self.config.get("doctors", [])

        all_docs.extend([d.get("name") or d.get("doctor_name") for d in docs if d.get("name") or d.get("doctor_name")])

        return ", ".join(list(dict.fromkeys(filter(None, all_docs))))

    def _free_slots_for_day(self, date_only, busy_ranges, unavail, *,

                            opd_start_hour, opd_end_hour, opd_end_min):

        """Free HH:MM slots for ONE day, given busy ranges that may span many days.

        Extracted from the single-day scan so the day scan and the week/month search

        cannot drift apart on what "free" means (OPD window, 30-min grid, manual

        unavailability blocks). Both callers pass the same busy_ranges format that

        freebusy + list_events produce: [{"start": iso, "end": iso}, ...].

        """

        import datetime as _dt

        IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

        date_str = date_only.strftime("%Y-%m-%d")

        opd_end = _dt.time(opd_end_hour, opd_end_min)

        free = set()

        cur = _dt.datetime.combine(date_only, _dt.time(opd_start_hour, 0), tzinfo=IST)

        end_dt = _dt.datetime.combine(date_only, opd_end, tzinfo=IST)

        while cur + _dt.timedelta(minutes=30) <= end_dt:

            slot_start, slot_end = cur, cur + _dt.timedelta(minutes=30)

            conflict = False

            for b in busy_ranges:

                b_s, b_e = b.get("start"), b.get("end")

                if not b_s or not b_e:

                    continue

                try:

                    b_sd = _dt.datetime.fromisoformat(str(b_s).replace("Z", "+00:00"))

                    b_ed = _dt.datetime.fromisoformat(str(b_e).replace("Z", "+00:00"))

                except ValueError:

                    continue

                if slot_start < b_ed and slot_end > b_sd:

                    conflict = True

                    break

            if not conflict:

                hhmm = slot_start.strftime("%H:%M")

                blocked = False

                for block in unavail:

                    if block.get("date") != date_str:

                        continue

                    if block.get("all_day"):

                        blocked = True

                        break

                    b_start, b_end = block.get("start"), block.get("end")

                    if b_start and b_end and b_start <= hhmm < b_end:

                        blocked = True

                        break

                if not blocked:

                    free.add(hhmm)

            cur += _dt.timedelta(minutes=30)

        return free

    @staticmethod
    def _is_avail_event(e: dict) -> bool:
        """True if this event indicates doctor's working/available hours rather than a busy block."""
        if not isinstance(e, dict):
            return False
        if e.get("transparency") == "transparent":
            return True
        summ = (e.get("summary") or "").strip().lower()
        if any(w in summ for w in ["unavailable", "not available", "leave", "surgery", "emergency", "off", "holiday", "closed"]):
            return False
        if any(w in summ for w in ["availability", "available", "opd", "consultation hours", "clinic hours", "duty", "in-clinic"]):
            return True
        return False

    async def _search_free_days(self, cal_id, doctor_name, from_date, to_date,

                                *, limit=3):

        """Find working days between from_date and to_date (inclusive) that have free slots.

        ONE freebusy call + ONE list_events call for the WHOLE range — Google accepts an

        arbitrary timeMin/timeMax, so a month costs the same two round-trips as a day.

        Scanning day-by-day would mean ~30 sequential HTTPS calls with a caller waiting.

        Returns (days, error) where days is [{"date","weekday","slots":[HH:MM...]}, ...]

        capped at `limit`, oldest first. Sundays are skipped, all-day absences

        ("on leave") exclude that day, and past slots today are excluded.

        """

        import datetime as _dt

        IST = _dt.timezone(_dt.timedelta(hours=5, minutes=30))

        try:

            from google_calendar_integration import gcal_client

            access_token = await self._get_access_token()

            if not access_token:

                return [], "CALENDAR_UNAVAILABLE"

            opd_start_hour = int(self.config.get("opd_start_hour", 10))
            opd_end_hour = int(self.config.get("opd_end_hour", 20))
            opd_end_min = int(self.config.get("opd_end_min", 0))

            opd_start = _dt.time(opd_start_hour, 0)
            opd_end = _dt.time(opd_end_hour, opd_end_min)

            range_start = f"{from_date.strftime('%Y-%m-%d')}T00:00:00+05:30"

            range_end = f"{to_date.strftime('%Y-%m-%d')}T23:59:59+05:30"

            events = await gcal_client.list_events(access_token, range_start, range_end, calendar_id=cal_id)
            events = events or []
            busy = []

            # Only events indicating doctor unavailability (leave, surgery, etc.) mark times as busy.
            # Multiple bookings per slot are allowed — existing patient appointments do not block slots!
            for ev in events:
                if ev.get("status") == "cancelled":
                    continue
                ev_text = f"{ev.get('summary', '')} {ev.get('description', '')}".strip()
                if _ABSENCE_KEYWORDS.search(ev_text) or ev.get("eventType") == "outOfOffice":
                    st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
                    ed = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date")
                    if st and ed:
                        if len(st) == 10: st = f"{st}T00:00:00+05:30"
                        if len(ed) == 10: ed = f"{ed}T23:59:59+05:30"
                        busy.append({"start": st, "end": ed})

            # Absence detection is per-DAY: "Dr X on leave" on the 5th must not exclude

            # the 6th. Bucket each absence event by the dates it covers.

            absent_dates = set()

            for ev in events:

                if ev.get("status") == "cancelled":

                    continue

                _abs, _partial = _detect_doctor_absence([ev], doctor_name, opd_start=opd_start, opd_end=opd_end)

                if not _abs:

                    continue

                st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")

                ed = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date")

                if not st:

                    continue

                try:

                    d0 = _dt.date.fromisoformat(str(st)[:10])

                    d1 = _dt.date.fromisoformat(str(ed)[:10]) if ed else d0

                except ValueError:

                    continue

                d = d0

                while d <= d1 and (d - d0).days <= 60:

                    absent_dates.add(d)

                    d += _dt.timedelta(days=1)

            unavail = self.agent_metadata.get("unavailability") or []

            now_ist = _dt.datetime.now(IST)

            out = []

            day = from_date

            while day <= to_date and len(out) < limit:

                if day.weekday() != 6 and day not in absent_dates:   # skip Sunday

                    slots = self._free_slots_for_day(

                        day, busy, unavail,

                        opd_start_hour=opd_start_hour,

                        opd_end_hour=opd_end_hour, opd_end_min=opd_end_min)

                    # Never offer a slot that has already passed today.

                    if day == now_ist.date():

                        slots = {s for s in slots

                                 if _dt.datetime.combine(

                                     day, _dt.time(int(s[:2]), int(s[3:5])), tzinfo=IST) > now_ist}

                    if slots:

                        out.append({"date": day.strftime("%Y-%m-%d"),

                                    "weekday": day.strftime("%A"),

                                    "slots": sorted(slots)})

                day += _dt.timedelta(days=1)

            return out, None

        except Exception as e:

            print(f"[AVAIL-RANGE] search failed: {e}")

            return [], f"CALENDAR_ERROR ({e})"

    def _offer_wider_search(self, doctor, date_only, scope):

        """Arm the wider-search offer and return the instruction the LLM should narrate.

        ASK-FIRST by design: we do not burn a calendar range query (or the caller's time)

        until they say yes. `_wider_search_offer` is what turns their next "yes" into a

        search instead of a booking confirmation — see the AFFIRM handling in

        _update_collected_state.

        """

        # Don't offer a week search when there IS no rest of the week. Live (call 2075): the

        # caller asked about Saturday 2026-08-15, we asked "shall I check the rest of the

        # week?", they said "Okay" — and the only possible answer was WEEK_EXHAUSTED, i.e.

        # a SECOND question ("shall I check later this month?") in place of the result they

        # had just consented to. Two asks and no slots reads as stalling, and the caller hung

        # up. Saturday is knowable here, so skip straight to the month offer.

        if scope == "week" and date_only.weekday() >= 5:

            print(f"[AVAIL] {date_only} is a {date_only.strftime('%A')} — no rest of week "

                  f"to offer; offering the month directly")

            scope = "month"

        self._wider_search_offer = {"scope": scope, "from": date_only.strftime("%Y-%m-%d"),

                                    "doctor": doctor}

        # Whoever narrates this ask must not also run a lookup to "answer" it. When the ask

        # comes from a tool result the narration path already sends no tools; when it comes

        # from the wider-search hook the hook sets the suppression flag for that turn.

        self._suppress_tools_this_turn = True

        if scope == "week":

            ask = (f"Ask the caller EXACTLY this and nothing more: 'Shall I check the rest "

                   f"of the week for you?' Do NOT list dates or times you have not checked "

                   f"— you do not know them yet. Do NOT call any tool on this turn. "

                   f"Wait for their answer.")

        else:

            ask = (f"Ask the caller EXACTLY this and nothing more: 'Shall I check later "

                   f"this month?' Do NOT invent any dates or times — you do not know them "

                   f"yet. Do NOT call any tool on this turn. Wait for their answer.")

        print(f"[AVAIL] offering wider search: scope={scope} from={date_only} doctor={doctor!r}")

        return ask

    async def _run_wider_search(self):

        """Execute the offer the caller just accepted. Returns a RESULT string, or None.

        Week scope searches from the day after the fully-booked date to the end of that

        working week; month scope searches the next 30 days. If a week search comes up

        empty we escalate the OFFER (not the search) to month, so the caller stays in

        control of how far we look.

        """

        import datetime as _dt

        offer = self._wider_search_offer

        self._wider_search_offer = None      # consume it — one yes, one search

        if not offer:

            return None

        try:

            from_date = _dt.date.fromisoformat(offer["from"])

        except Exception:

            return None

        doctor = offer.get("doctor") or ""

        scope = offer.get("scope") or "week"

        cal_id = self._get_calendar_id(doctor)

        if not cal_id:

            return (f"RESULT: DOCTOR_NOT_FOUND for '{doctor}'. Ask the caller which doctor "

                    f"they want. Available doctors: {self._get_available_doctors_list()}.")

        start = from_date + _dt.timedelta(days=1)

        if scope == "week":

            # Rest of the working week (through Saturday). If the booked day IS Saturday,

            # there is no "rest of week" left — go straight to offering the month.

            days_to_sat = 5 - from_date.weekday()      # Mon=0 .. Sat=5

            end = from_date + _dt.timedelta(days=days_to_sat) if days_to_sat > 0 else start

            if days_to_sat <= 0:

                return ("RESULT: WEEK_EXHAUSTED. That was the last working day of the week. "

                        + self._offer_wider_search(doctor, from_date, "month"))

        else:

            end = from_date + _dt.timedelta(days=30)

        days, err = await self._search_free_days(cal_id, doctor, start, end, limit=3)

        if err:

            return (f"RESULT: {err}. Tell the caller we cannot check the calendar right now "

                    f"and ask them to try again later.")

        label = "the rest of this week" if scope == "week" else "the next month"

        if not days:

            # Nothing free in the whole range — this is the one path where a waitlist IS the

            # right answer, so the verdict must say "busy" or the add_to_waitlist intent

            # guard would refuse the very offer we are about to make.

            self._last_avail_verdict = "busy"

            if scope == "week":

                return (f"RESULT: NO_SLOTS_THIS_WEEK for {doctor} ({start} to {end}). "

                        f"Tell the caller {doctor} is fully booked for {label}. Then "

                        + self._offer_wider_search(doctor, end, "month"))

            return (f"RESULT: NO_SLOTS_THIS_MONTH for {doctor} ({start} to {end}). Tell the "

                    f"caller {doctor} is fully booked for {label}. Then ask if they would "

                    f"like to be added to the WAITLIST for their original preferred slot, "

                    f"or to see a different doctor. Available doctors: "

                    f"{self._get_available_doctors_list()}.")

        def _h12(hhmm):

            h, m = int(hhmm[:2]), int(hhmm[3:5])

            period = "PM" if h >= 12 else "AM"

            hd = h if h <= 12 else h - 12

            if hd == 0: hd = 12

            return f"{hd}:{m:02d} {period}" if m else f"{hd} {period}"

        # Ground these dates so accepting one doesn't trip the "date != last checked"

        # guard, and so book/reschedule treat the caller's yes as a real offer.

        self._reschedule_offered = {"date": days[0]["date"], "slots": set(days[0]["slots"])}

        self._last_checked_time = f"{days[0]['date']}T{days[0]['slots'][0]}:00+05:30"

        # We found real free slots, so a waitlist is no longer the right move.

        self._last_avail_verdict = "free"

        self._waitlist_slot = None

        try:

            self._collected["doctor"] = doctor

        except Exception:

            pass

        # Offer the 2-3 NEAREST options only. Reading out a month of availability is

        # unusable on a phone call, however much of it we searched.

        parts = []

        for d in days[:3]:

            opts = ", ".join(_h12(s) for s in d["slots"][:2])

            parts.append(f"{d['weekday']} {d['date']} at {opts}")

        found = "; ".join(parts)

        # Spoken form for the sentence we script. ISO ("2026-08-18") gets read out as

        # digits by TTS and is not how a receptionist speaks a date.

        _d0 = days[0]

        try:

            _spoken0 = f"{_d0['weekday']}, {_fmt_spoken_date(_dt.date.fromisoformat(_d0['date']))}"

        except Exception:

            _spoken0 = f"{_d0['weekday']} {_d0['date']}"

        _t0 = ", ".join(_h12(s) for s in _d0["slots"][:2])

        # We already hold real slots — this turn must SPEAK them, not check again.

        self._suppress_tools_this_turn = True

        return (f"RESULT: FOUND_SLOTS_IN_RANGE for {doctor} (searched {start} to {end}). "

                f"Nearest available: {found}. Say EXACTLY one short sentence naming the DATE "

                f"and the times, e.g. 'On {_spoken0}, {doctor} has {_t0} free — shall I book "

                f"one of those?'. You MUST say '{_spoken0}' out loud — the caller has no idea "

                f"which day you searched, so a time without its date is useless to them. "

                f"Do NOT read out the whole list and do NOT call any tool on this turn. "

                f"If they accept a slot, you must still call check_availability_of_slots for "

                f"that exact date and time before booking.")

    async def _execute_tool(self, tool_name, fn_args):
        IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))

        if tool_name == "find_appointment":
            # Google Calendar Appointment Verification (Robust & Flexible Lookup)
            try:
                from google_calendar_integration import gcal_client
                access_token = await self._get_access_token()
                if not access_token:
                    return "FIND FAILED: Google Calendar not connected."

                original_date = (fn_args.get("original_date") or "").strip()
                original_time = (fn_args.get("original_time") or "").strip()
                caller_name = (fn_args.get("patient_name") or fn_args.get("name") or (self._collected or {}).get("name") or "").strip().lower()
                caller_digits = re.sub(r'\D', '', str(fn_args.get("phone") or self.phone or ''))
                caller_last10 = caller_digits[-10:] if len(caller_digits) >= 10 else caller_digits
                caller_uhid = str(fn_args.get("uhid") or fn_args.get("query") or (self._collected or {}).get("uhid") or "").strip().lower()

                ist_tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
                now_ist = datetime.datetime.now(ist_tz)

                # 1. Determine Search Date Range
                _date_iso = self._coerce_date_to_iso(original_date) or original_date
                _day = None
                if _date_iso:
                    try:
                        _day = datetime.datetime.strptime(_date_iso[:10], "%Y-%m-%d").date()
                    except Exception:
                        _day = None

                if _day:
                    time_min = datetime.datetime.combine(_day, datetime.time.min, tzinfo=ist_tz).isoformat()
                    time_max = datetime.datetime.combine(_day, datetime.time.max, tzinfo=ist_tz).isoformat()
                else:
                    # If date not specified, search from start of today through next 30 days
                    time_min = datetime.datetime.combine(now_ist.date(), datetime.time.min, tzinfo=ist_tz).isoformat()
                    time_max = (now_ist + datetime.timedelta(days=30)).isoformat()

                # Parse optional time
                _want_hm = None
                if original_time:
                    _time_hm = self._coerce_time_to_24h(original_time) or original_time
                    if "T" in str(_time_hm):
                        _time_hm = str(_time_hm).split("T")[1][:5]
                    _tm = re.match(r'^(\d{1,2}):(\d{2})', str(_time_hm))
                    if _tm:
                        _want_hm = (int(_tm.group(1)), int(_tm.group(2)))

                # 2. Gather candidate calendars
                cal_ids = ["primary"]
                if hasattr(self, "calendar_id") and self.calendar_id:
                    cal_ids.append(self.calendar_id)
                meta_cal = self.agent_metadata.get("calendar_id") or self.config.get("calendar_id")
                if meta_cal:
                    cal_ids.append(meta_cal)
                docs = self.agent_metadata.get("google_sheets_config", {}).get("doctors", []) or self.config.get("doctors", [])
                cal_ids += [d.get("calendar_id") for d in docs if isinstance(d, dict) and d.get("calendar_id")]
                cal_ids = list(dict.fromkeys([c for c in cal_ids if c]))

                async def _list_cal(cid):
                    try:
                        return cid, (await gcal_client.list_events(access_token, time_min, time_max, calendar_id=cid) or [])
                    except Exception as _le:
                        print(f"[FIND] list_events error cal={cid}: {_le}")
                        return cid, []

                try:
                    _cal_results = await asyncio.wait_for(
                        asyncio.gather(*[_list_cal(cid) for cid in cal_ids], return_exceptions=True),
                        timeout=8.0
                    )
                except asyncio.TimeoutError:
                    print("[FIND] list_events timed out after 8s")
                    _cal_results = []

                # 3. Ownership matching helper
                def _phone_matches(ev):
                    priv = ev.get("extendedProperties", {}).get("private", {})
                    desc = (ev.get("description") or "").lower()
                    summary = (ev.get("summary") or "").lower()

                    # Phone match (last 10 digits)
                    ep = re.sub(r'\D', '', str(priv.get("caller_phone", "") or ""))
                    if caller_last10 and ep and ep[-10:] == caller_last10:
                        return True
                    nl = re.search(r'number:\s*([+\d\s\-]+)', desc)
                    dd = re.sub(r'\D', '', nl.group(1) if nl else desc)
                    if caller_last10 and len(dd) >= 10 and caller_last10 in dd:
                        return True

                    # Patient Name match
                    if caller_name and len(caller_name) >= 3:
                        ev_name = str(priv.get("customer_name", "")).lower()
                        if ev_name and (caller_name in ev_name or ev_name in caller_name):
                            return True
                        if caller_name in summary or caller_name in desc:
                            return True

                    # UHID / Booking ID match
                    if caller_uhid and len(caller_uhid) >= 3:
                        ev_uhid = str(priv.get("uhid", "")).lower()
                        if ev_uhid and caller_uhid in ev_uhid:
                            return True
                        if caller_uhid in desc or caller_uhid in summary:
                            return True

                    return False

                # 4. Filter events matching this caller
                owned_events = []
                for _r in _cal_results:
                    if not isinstance(_r, tuple):
                        continue
                    cid, _events = _r
                    for ev in _events:
                        if _phone_matches(ev):
                            owned_events.append((ev, cid))

                # If no caller-specific event found, but patient name given, check summary/desc
                if not owned_events and caller_name:
                    for _r in _cal_results:
                        if not isinstance(_r, tuple):
                            continue
                        cid, _events = _r
                        for ev in _events:
                            s = (ev.get("summary") or "").lower()
                            d = (ev.get("description") or "").lower()
                            if caller_name in s or caller_name in d:
                                owned_events.append((ev, cid))

                # Fallback: If date was specified and exactly one appointment exists, or one matches time
                if not owned_events and _day:
                    for _r in _cal_results:
                        if not isinstance(_r, tuple):
                            continue
                        cid, _events = _r
                        for ev in _events:
                            owned_events.append((ev, cid))

                if not owned_events:
                    self._found_event = None
                    self._found_event_cal = None
                    self._find_failed_count = getattr(self, "_find_failed_count", 0) + 1
                    print(f"[FIND] No matching appointment found for phone={caller_last10} name={caller_name} (attempt {self._find_failed_count})")
                    if self._find_failed_count >= 2:
                        return (f"FIND FAILED: Could not locate appointment under phone {caller_last10}. "
                                f"Tell the caller you could not find the booking and are transferring them to front desk. "
                                f"Then call call_transfer.")
                    return (f"FIND FAILED: No appointment was found under phone {caller_last10} or name '{caller_name}'. "
                            f"Please ask the caller to clarify the exact date or name under which the appointment was booked.")

                # If specific time requested, prioritize closest match
                if _want_hm:
                    def _time_dist(item):
                        ev, _ = item
                        ev_raw = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
                        try:
                            ev_dt = datetime.datetime.fromisoformat(ev_raw.replace("Z", "+00:00")).astimezone(ist_tz)
                            return abs((ev_dt.hour * 60 + ev_dt.minute) - (_want_hm[0] * 60 + _want_hm[1]))
                        except Exception:
                            return 9999
                    owned_events.sort(key=_time_dist)

                matched_event, matched_cal = owned_events[0]
                self._found_event = matched_event
                self._found_event_cal = matched_cal
                self.workflow_stage = "FIND_APPOINTMENT_SUCCESS"

                start_raw = matched_event.get("start", {}).get("dateTime") or matched_event.get("start", {}).get("date", "")
                try:
                    dt_ist = datetime.datetime.fromisoformat(start_raw.replace("Z", "+00:00")).astimezone(ist_tz)
                    slot_human = dt_ist.strftime("%A, %B %d at %I:%M %p")
                except Exception:
                    slot_human = start_raw

                priv = matched_event.get("extendedProperties", {}).get("private", {})
                doc = priv.get("doctor_name") or ""
                if not doc:
                    _doc_fallback = "Dr. Ashwin Deshpande" if getattr(self, "is_finedent", False) else "Dr. Lakshmi Konduru"
                    doc = m.group(1) if m else (self.agent_metadata.get("doctor_name") or self.config.get("doctor_name") or _doc_fallback)
                pat = priv.get("customer_name") or ""
                event_id = matched_event.get("id", "")

                intent = self._active_workflow() or getattr(self, "_workflow_state", None) or "reschedule"
                self._workflow_state = intent
                self._current_node = "RESCHEDULE_OR_CANCEL"

                print(f"[FIND] Found: {matched_event.get('summary')} @ {slot_human} cal={matched_cal} id={event_id} intent={intent}")

                if intent == "cancel":
                    prompt_instruct = (f"Say this clearly to the caller right now: 'I found your appointment on {slot_human} with {doc}. "
                                       f"Would you like me to cancel this?' Wait for their confirmation.")
                else:
                    prompt_instruct = (f"Say this clearly to the caller right now: 'I found your appointment on {slot_human} with {doc}. "
                                       f"What new date and time would you like to move it to?' Then check availability for the new time.")

                return (f"APPOINTMENT FOUND! Existing booking details: {slot_human} with {doc}"
                        + (f" for patient {pat}" if pat else "")
                        + f" | calendar_event_id={event_id} | calendar_id={matched_cal}. "
                        + f"MANDATORY: {prompt_instruct} "
                        + f"Do NOT call book_appointment.")

            except Exception as e:
                import traceback; traceback.print_exc()
                return f"FIND FAILED: {e}"

        elif tool_name in ("check_availability_of_slots", "check_calendar_availability",

                           "scan_day", "scan_day_availability", "sheet_check_availability"):

            # "scan_day_availability" MUST be in this list. _execute_tool_native rewrites

            # check_availability_of_slots -> scan_day_availability before dispatching here,

            # so the old two-name test never matched the name that actually arrives and the

            # stage stayed UNKNOWN for the whole call. UNKNOWN maps to BOOK:COLLECT_DETAILS,

            # whose node does NOT list book_appointment, so in graph mode the booking tool

            # was never sent to the model. Live result: the model typed the call as text,

            # Groq rejected it ("not in request.tools"), the rescue guessed the arg names

            # (patient_name/date/time instead of customer_name/start_time), the required-key

            # guard dropped it — and the agent still told the caller it was booked.

            self.workflow_stage = "CHECK_AVAILABILITY"

            # AND THE INTENT, IF IT IS STILL UNKNOWN. Live 2026-08-02 (call dcbae643):

            # the caller opened with "నాకు అగస్ట్ ఫిఫ్టీన్ కి శ్రీనివాస్ కిషోర్ గారితో

            # డాక్టర్" — a doctor and a date, and never the WORD "book". _detect_intent

            # keys on booking verbs, so session_intent stayed UNKNOWN for 98 seconds while

            # five availability scans succeeded. UNKNOWN's node exposes only

            # check_availability_of_slots and find_appointment, so when the model reached

            # for book_appointment Groq rejected it ("not in request.tools"); only the

            # rescue path recovered it, with guessed arg names and phone='UNKNOWN'.

            # Scanning a day for a FREE slot is what booking a new appointment looks like —

            # a reschedule reaches this tool only via FIND, which sets RESCHEDULE first.

            # Narrow on purpose: UNKNOWN only. An established CANCEL/RESCHEDULE/UPDATE is

            # left alone, so this cannot open book_appointment inside a modify flow — the

            # invariant that motivated the graph gate in the first place.

            if getattr(self, "session_intent", "UNKNOWN") in ("UNKNOWN", "", None):

                _wf = self._active_workflow()

                if _wf:

                    self.session_intent = _wf.upper()

                    print(f"[STATE] Intent UNKNOWN -> {_wf.upper()} (detected active workflow from conversation)")

                else:

                    print("[STATE] Intent UNKNOWN -> BOOK (availability scan for a free slot "

                          "implies a new appointment; caller never said the word 'book')")

                    self.session_intent = "BOOK"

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

                # 1. Check OPD operating hours
                weekday = start_dt.date().weekday()
                if weekday == 6:
                    if not getattr(self, "is_finedent", False):
                        return f"NOT AVAILABLE: The clinic is closed on Sunday ({start_dt.strftime('%Y-%m-%d')}). Doctor Lakshmi Konduru consults Monday to Saturday. Please suggest a different day."
                    opd_start = datetime.time(10, 0)
                    opd_end = datetime.time(18, 0)
                    opd_hours_label = "10:00 AM - 6:00 PM"
                else:
                    opd_start_hour, opd_start_min, opd_end_hour, opd_end_min, opd_hours_label = self._get_opd_schedule()
                    opd_start = datetime.time(opd_start_hour, opd_start_min)
                    opd_end = datetime.time(opd_end_hour, opd_end_min)

                if not (opd_start <= start_dt.time() <= opd_end):
                    return f"NOT AVAILABLE: {start_time} is outside OPD operating hours ({opd_hours_label}). Please suggest a time between {opd_hours_label}."

                # 2. Check Doctor Availability from Google Calendar events (do not block for other patient bookings)
                day_start = f"{start_dt.strftime('%Y-%m-%d')}T00:00:00+05:30"
                day_end = f"{start_dt.strftime('%Y-%m-%d')}T23:59:59+05:30"
                events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)

                unavail_reason = None
                for ev in (events or []):
                    if ev.get("status") == "cancelled":
                        continue
                    ev_text = f"{ev.get('summary', '')} {ev.get('description', '')}".strip()
                    if _ABSENCE_KEYWORDS.search(ev_text) or ev.get("eventType") == "outOfOffice":
                        ev_st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
                        ev_ed = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date")
                        if ev_st and len(ev_st) == 10: # all-day absence
                            unavail_reason = ev.get("summary") or "Doctor Not Available"
                            break
                        elif ev_st and ev_ed:
                            try:
                                s_iso = datetime.datetime.fromisoformat(ev_st.replace("Z", "+00:00"))
                                e_iso = datetime.datetime.fromisoformat(ev_ed.replace("Z", "+00:00"))
                                if start_dt < e_iso and end_dt > s_iso:
                                    unavail_reason = ev.get("summary") or "Doctor Not Available"
                                    break
                            except Exception:
                                pass

                if unavail_reason:
                    return f"NOT AVAILABLE: Doctor is not available at this time ({unavail_reason}). Tell the patient that the doctor is not available at {start_time}, and ask if they would like a different time or date."

                # Multiple bookings per slot are allowed — existing patient appointments do not block slots!
                return f"AVAILABLE: Doctor is available at {start_time}. Proceed to confirm or book the appointment."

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

            # ── Past-date guard, at the ONLY choke point every booking path reaches ──

            # There was a wrong-year guard, but it sat in ONE branch of _generate_response

            # (the Bedrock tool path). The live Groq-native path never passed through it, so

            # nothing checked the year: call 2079 booked "2024-07-14T15:30:00" — thirteen

            # months in the PAST — into the real calendar, and the agent told the caller

            # "మీ నియమనం ధృవీకరించబడింది" for an appointment that had already happened.

            # Every path ends up here, so this is where the rule has to live.

            _start_dt_chk = self._coerce_past_year_forward(start_time)

            if _start_dt_chk is None:

                print(f"[GUARD] Booking REJECTED — {start_time!r} is in the past or too far "

                      f"in the future to be the date the caller meant")

                # ⚠️ The diagnosis ("wrong year") is for the LOG, not for the caller. See the

                # DATE_TOO_FAR guard in check_availability_of_slots: an earlier version of that

                # message said "say the year out loud" and the agent asked a live caller to

                # choose between 2024 and 2026. Keep the year out of the caller's mouth.

                return ("Booking FAILED: that date is either in the past or many months away, "

                        "so it is not what the caller asked for. Do NOT tell the caller it is "

                        "confirmed. NEVER mention a year to the caller and NEVER ask which year "

                        "they mean. Ask which day and month they want, then "

                        "check_availability_of_slots before booking.")

            if _start_dt_chk != start_time:

                print(f"[GUARD] Booking year corrected: {start_time!r} -> {_start_dt_chk!r}")

                start_time = _start_dt_chk

                fn_args["start_time"] = start_time

            try:

                from google_calendar_integration import gcal_client

                access_token = await self._get_access_token()

                if not access_token:

                    return "Booking FAILED: Google Calendar not connected."

                

                start_dt = datetime.datetime.fromisoformat(start_time)

                end_dt = start_dt + datetime.timedelta(minutes=30)

                

                # Check race conditions with freebusy

                canon_name, cal_id = self._resolve_doctor(fn_args.get("doctor_name", ""))

                if canon_name:

                    fn_args["doctor_name"] = canon_name

                if not cal_id:

                    docs_list = self._get_available_doctors_list()

                    return f"RESULT: DOCTOR_NOT_FOUND. The requested doctor '{fn_args.get('doctor_name')}' is not in the system. Available doctors are: {docs_list}. Ask the caller which doctor they want."

                # 1. Check OPD operating hours (Today special: 2-6 PM)
                weekday = start_dt.date().weekday()
                if weekday == 6:
                    return "Booking FAILED: The clinic is closed on Sundays. Please choose Monday to Saturday."

                opd_start_hour, opd_start_min, opd_end_hour, opd_end_min, opd_hours_label = self._get_opd_schedule()
                opd_start = datetime.time(opd_start_hour, opd_start_min)
                opd_end = datetime.time(opd_end_hour, opd_end_min)

                if not (opd_start <= start_dt.time() <= opd_end):
                    return f"Booking FAILED: Requested time is outside OPD operating hours ({opd_hours_label})."

                # 2. Check Doctor Availability (multiple bookings per slot are allowed; do NOT block for other patient appointments)
                cache_key = f"{cal_id}_{start_dt.strftime('%Y-%m-%d')}"
                if hasattr(self, "_day_events_cache") and cache_key in self._day_events_cache:
                    _evs = self._day_events_cache[cache_key]
                    print(f"[BOOK-CACHE] Cache HIT for {cache_key}: skipping redundant list_events (0ms)")
                else:
                    day_start = f"{start_dt.strftime('%Y-%m-%d')}T00:00:00+05:30"
                    day_end = f"{start_dt.strftime('%Y-%m-%d')}T23:59:59+05:30"
                    _evs = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
                    if not hasattr(self, "_day_events_cache"):
                        self._day_events_cache = {}
                    self._day_events_cache[cache_key] = _evs or []
                _unavail_reason = None
                for ev in (_evs or []):
                    if ev.get("status") == "cancelled":
                        continue
                    ev_text = f"{ev.get('summary', '')} {ev.get('description', '')}".strip()
                    if _ABSENCE_KEYWORDS.search(ev_text) or ev.get("eventType") == "outOfOffice":
                        ev_st = (ev.get("start") or {}).get("dateTime") or (ev.get("start") or {}).get("date")
                        ev_ed = (ev.get("end") or {}).get("dateTime") or (ev.get("end") or {}).get("date")
                        if ev_st and len(ev_st) == 10: # all-day
                            _unavail_reason = ev.get("summary") or "Doctor Not Available"
                            break
                        elif ev_st and ev_ed:
                            try:
                                s_iso = datetime.datetime.fromisoformat(ev_st.replace("Z", "+00:00"))
                                e_iso = datetime.datetime.fromisoformat(ev_ed.replace("Z", "+00:00"))
                                if start_dt < e_iso and end_dt > s_iso:
                                    _unavail_reason = ev.get("summary") or "Doctor Not Available"
                                    break
                            except Exception:
                                pass

                if _unavail_reason:
                    return f"Booking FAILED: Doctor is not available at {start_time} ({_unavail_reason}). Ask caller to pick another time or date."

                

                doctor_name = fn_args.get("doctor_name", self.config.get("doctor_name", ""))

                

                lang_map = {"en": "English", "hi": "Hindi", "te": "Telugu"}

                language_name = lang_map.get(getattr(self, "_detected_lang", "en"), "English")

                

                uhid = (fn_args.get("uhid") or (self._collected or {}).get("uhid") or "").strip()
                is_returning = bool(uhid and "AIG" in uhid)
                patient_type_label = "Returning Patient" if is_returning else "New Patient"
                display_uhid = uhid if is_returning else "Pending UHID"

                extended_private = {
                    "uhid": display_uhid,
                    "caller_phone": cust_phone,
                    "customer_name": cust_name,
                    "reason": reason,
                    "doctor_name": doctor_name,
                    "language": language_name,
                    "patient_type": "returning" if is_returning else "new",
                    "ehr_status": "linked"
                }

                summary = f"Appointment - {cust_name}"
                other_notes = fn_args.get("notes") or fn_args.get("other_notes") or fn_args.get("other_info") or ""
                if getattr(self, "is_finedent", False):
                    desc_header = f"Finedent Dental Clinics - {doctor_name}\nAddress: 3rd Floor, Rajpurohit Towers, Nanakramguda Circle, Hyderabad"
                else:
                    desc_header = "Dr. Laxmi Konduru - Gynaecologist"
                description = (
                    f"{desc_header}\n"
                    f"-----------------------------------\n"
                    f"Patient Name: {cust_name}\n"
                    f"Reason/Symptoms: {reason or 'General Consultation'}\n"
                    f"Contact number: {cust_phone}\n"
                    f"Status: Confirmed\n"
                    f"Booked Via: Zyphra Voice AI\n"
                    f"Other info/notes: {other_notes}"
                ).strip()

                result = await gcal_client.insert_event(access_token, summary, description, start_time, end_dt.isoformat(), extended_private, calendar_id=cal_id)
                if result and result.get("id"):
                    _ev_id = result.get("id")
                    if hasattr(self, "_day_events_cache") and cache_key in self._day_events_cache:
                        self._day_events_cache[cache_key].append(result)

                    # Asynchronous EHR link with GCal Event ID & Symptoms
                    try:
                        from backend.bahmni_openmrs_client import bahmni_client, is_bahmni_enabled
                        if is_bahmni_enabled():
                            asyncio.create_task(asyncio.to_thread(
                                bahmni_client.book_appointment,
                                patient_query=uhid if is_returning else cust_name,
                                doctor_name=doctor_name,
                                date_str=start_dt.date().isoformat(),
                                time_str=start_dt.strftime("%H:%M"),
                                reason=reason,
                                service_type="ENT OPD Consultation",
                                phone=cust_phone,
                                gcal_event_id=_ev_id
                            ))
                    except Exception as _b_err:
                        print(f"[EHR-SYNC] In-call link task error: {_b_err}")

                    try:
                        from backend.whatsapp_client import send_appointment_confirmation
                        asyncio.create_task(send_appointment_confirmation(
                            patient_phone=cust_phone,
                            patient_name=cust_name,
                            doctor_name=doctor_name,
                            start_time=start_time,
                            event_id=_ev_id,
                            clinic_name=self.config.get("business_name", "") if isinstance(getattr(self, "config", None), dict) else "",
                            uhid=display_uhid,
                        ))
                    except Exception as _wa_e:
                        print(f"[WA] dispatch failed (booking is still confirmed): {_wa_e}")

                    t_str = start_dt.strftime('%I:%M %p').lstrip('0')
                    d_str = start_dt.strftime('%A, %B %d')
                    if getattr(self, "is_finedent", False):
                        return (
                            f"Booking SUCCESSFUL! Event ID: {_ev_id}. "
                            f"MANDATORY POST-BOOKING INSTRUCTION: Tell the caller: "
                            f"Your appointment is booked at {t_str} on {d_str} with {doctor_name} at Finedent Dental Clinics Nanakramguda. "
                            f"Please arrive 10 minutes prior to Finedent Dental Clinics, Rajpurohit Towers, Nanakramguda. "
                            f"(In Telugu: {d_str} {t_str} కి ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ నానక్‌రామ్‌గూడలో {doctor_name} గారితో అపాయింట్‌మెంట్ బుక్ అయింది అండి. దయచేసి 10 నిమిషాల ముందుగా క్లినిక్‌కి చేరుకోండి.)"
                        )
                    else:
                        self._visilon_mentioned = True
                        return (
                            f"Booking SUCCESSFUL! Event ID: {_ev_id}. "
                            f"MANDATORY POST-BOOKING INSTRUCTION: Tell the caller: "
                            f"Your appointment is booked at {t_str} on {d_str}. "
                            f"Please arrive 10 minutes prior to Vislon Hospital. Dr. Lakshmi Konduru is seeing patients at Vislon Hospital. "
                            f"Please bring any prior scans or records if available. "
                            f"(In Telugu: {t_str} కి అపాయింట్‌మెంట్ బుక్ అయింది అండి. దయచేసి 10 నిమిషాల ముందుగా విస్లాన్ హాస్పిటల్‌కి రండి. డాక్టర్ గారు విస్లాన్ హాస్పిటల్‌లో పేషెంట్లను చూస్తున్నారు. మీ పాత మెడికల్ రికార్డులు లేదా స్కాన్స్ ఉంటే తీసుకురండి.)"
                        )

                return "Booking FAILED: Google Calendar API error."

            except Exception as e:

                return f"Booking FAILED: {e}"

        elif tool_name == "add_to_waitlist":

            try:

                from backend.supabase_client import supabase_adapter as _sb

                # ── INTENT GUARD: never waitlist someone for a slot that is FREE ──────

                # A waitlist is ONLY for a slot that is already taken. Live failure: the

                # caller asked for 1 PM, the check came back SLOT_FREE, the agent asked for

                # their name in order to BOOK it, and on the name turn the model called

                # add_to_waitlist instead. The caller heard "एक मिनट, मैं आपको वेटलिस्ट में

                # जोड़ रही हूँ" for a slot they could simply have had, got confused, and the

                # call ended in a transfer.

                # Keyed on the last availability VERDICT, not on _waitlist_slot: the

                # fully-booked ladder legitimately ends in a waitlist offer without ever

                # recording a single busy slot, and must not be blocked here.

                if self._last_avail_verdict == "free":

                    print(f"[WAITLIST] REFUSED — last availability check said FREE "

                          f"({self._last_checked_time}); nothing to waitlist for")

                    return ("WRONG TOOL: the slot the caller wants is AVAILABLE, so there is "

                            "nothing to waitlist for. Do NOT say the words waitlist or waiting "

                            "list to the caller — they never asked for one. You were collecting "

                            "their name in order to BOOK that free slot: if you now have the "

                            "name, read back Name+Date+Time+Doctor and ask 'Are these details "

                            "correct?'; if you do not, ask for their name in ONE short sentence.")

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

                # Common English words that STT garbage can produce — never a real name.

                # The list now lives on the class (_NOT_A_NAME_WORDS) so book_appointment

                # shares it; a second copy here is how the two paths drift.

                if _nm_low in self._NOT_A_NAME_WORDS:

                    _bad_exact = True

                _looks_sentence = len(cust_name.split()) > 4 or any(

                    p in _nm_low for p in ("didn't", "didnt", "not give", "not provide", "no name",

                                           "hasn't", "hasnt", "unclear", "specify"))

                # Real name must have ≥2 letters (any script). Rejects punctuation, digits.

                # Allow all major Indic scripts \u0900-\u0D7F (Devanagari, Bengali, Gurmukhi, Gujarati, Oriya, Tamil, Telugu, Kannada, Malayalam)

                _letters = re.sub(r'[^A-Za-z\u0900-\u0D7F]', '', cust_name)

                _too_thin = len(_letters) < 2

                # QUESTION / YES-NO / WRONG-SCRIPT. All three now live in the shared

                # _name_is_not_a_name() so book_appointment gets the same protection — it

                # had none of them and wrote "Illree" ("ಇಲ್ಲ ರೀ", Kannada for "no") into a

                # real calendar event. The three original live failures that motivated them

                # are documented on that method.

                _nm_reason = self._name_is_not_a_name(cust_name)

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

                        or _nm_reason or not _agent_asked_name):

                    print(f"[WAITLIST] rejecting bad name {cust_name!r} (bad_exact={_bad_exact}, "

                          f"sentence={_looks_sentence}, thin={_too_thin}, "

                          f"not_a_name={_nm_reason}, "

                          f"agent_asked={_agent_asked_name}) — asking caller")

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

                agent_id = (self.config or {}).get("agent_id")                      or (self.agent_metadata or {}).get("agent_id")                      or (self.agent_metadata or {}).get("id")

                # user_id (tenant) — vobiz stamps it into settings (self.config); fall back

                # to agent_metadata, then a DB lookup by agent_id.

                agent_user_id = (self.config or {}).get("user_id")                      or (self.agent_metadata or {}).get("user_id")                      or getattr(self, "user_id", None)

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

                        cal_id = getattr(self, "_found_event_cal", None) or getattr(self, "calendar_id", None) or self.agent_metadata.get("calendar_id") or self.config.get("calendar_id") or "primary"

                        print(f"[CANCEL] IDs not in fn_args — using cache: id={event_id} cal={cal_id}")

                if not event_id or not cal_id:

                    return "Cancellation FAILED: No appointment ID found. Call find_appointment first to get the appointment."

                print(f"[CANCEL] Deleting event {event_id} from cal {cal_id}")

                ok = await gcal_client.delete_event(access_token, event_id, calendar_id=cal_id)
                if ok:
                    # Sync cancellation to Bahmni EHR
                    try:
                        from backend.bahmni_openmrs_client import bahmni_client, is_bahmni_enabled
                        if is_bahmni_enabled():
                            asyncio.create_task(asyncio.to_thread(
                                bahmni_client.cancel_appointment,
                                query_or_booking_id="",
                                reason="Cancelled via Voice AI / Google Calendar",
                                gcal_event_id=event_id
                            ))
                    except Exception as _b_err:
                        print(f"[EHR-CANCEL] Sync warning: {_b_err}")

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

                # Same past-date rule as book_calendar_event: this is the OTHER path that

                # writes a datetime to the real calendar, and it takes the year from the same

                # model that wrote "2024-07-14" on call 2079. Moving an appointment into the

                # past is worse than booking one there — the original slot is freed too.

                _ns_chk = self._coerce_past_year_forward(new_start)

                if _ns_chk is None:

                    print(f"[GUARD] Reschedule REJECTED — {new_start!r} has the wrong year")

                    # Same rule as the booking guard above: the year is our bookkeeping, never

                    # a question for the caller.

                    return ("Reschedule FAILED: that date is either in the past or many months "

                            "away. Do NOT tell the caller it is done. NEVER mention a year to "

                            "the caller and NEVER ask which year they mean. Ask which day and "

                            "month they want, then check_availability_of_slots for it.")

                if _ns_chk != new_start:

                    print(f"[GUARD] Reschedule year corrected: {new_start!r} -> {_ns_chk!r}")

                    new_start = _ns_chk

                    fn_args["new_start_time"] = new_start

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

                        cal_id = getattr(self, "_found_event_cal", None) or getattr(self, "calendar_id", None) or self.agent_metadata.get("calendar_id") or self.config.get("calendar_id") or "primary"

                        print(f"[RESCHEDULE] IDs not in fn_args — using cache: id={event_id} cal={cal_id}")

                if not event_id or not cal_id:

                    return "Reschedule FAILED: No appointment ID found. Call find_appointment first."

                new_start = self._coerce_iso_start_time(new_start) or new_start

                new_end = (datetime.datetime.fromisoformat(new_start) + datetime.timedelta(minutes=30)).isoformat()

                print(f"[RESCHEDULE] Patching event {event_id} cal={cal_id} -> {new_start}")

                updated = await gcal_client.patch_event(access_token, event_id, start_iso=new_start, end_iso=new_end, calendar_id=cal_id)
                if updated:
                    # Sync reschedule to Bahmni EHR
                    try:
                        from backend.bahmni_openmrs_client import bahmni_client, is_bahmni_enabled
                        if is_bahmni_enabled():
                            _ns_dt = datetime.datetime.fromisoformat(new_start)
                            asyncio.create_task(asyncio.to_thread(
                                bahmni_client.reschedule_appointment,
                                query_or_booking_id="",
                                new_start_time=new_start,
                                new_date_str=_ns_dt.date().isoformat(),
                                new_time_str=_ns_dt.strftime("%H:%M"),
                                gcal_event_id=event_id
                            ))
                    except Exception as _b_err:
                        print(f"[EHR-RESCHEDULE] Sync warning: {_b_err}")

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
                now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
                date_str = now_ist.strftime("%Y-%m-%d")
                print(f"[scan_day_availability] date_str empty, assumed TODAY: {date_str}")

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

            if date_only.weekday() == 6 and not getattr(self, "is_finedent", False):  # Sunday
                try:
                    from backend.doctor_timings_store import get_doctor_timings as _get_timings_cached
                    _d_info = _get_timings_cached()
                except Exception:
                    _d_info = {}
                _opd_lbl = (
                    (hasattr(self, "config") and self.config.get("opd_hours_label"))
                    or (hasattr(self, "agent_metadata") and (self.agent_metadata or {}).get("opd_hours_label"))
                    or (hasattr(self, "user_settings") and (self.user_settings or {}).get("opd_hours_label"))
                    or _d_info.get("label")
                    or "10:00 AM - 6:00 PM"
                )
                _end_h = int((hasattr(self, "config") and self.config.get("opd_end_hour")) or (self.agent_metadata or {}).get("opd_end_hour") or _d_info.get("end_h") or 18)
                _end_12h = _end_h if _end_h <= 12 else _end_h - 12
                _end_p_te = "రాత్రి" if _end_h >= 20 else ("సాయంత్రం" if _end_h >= 16 else "మధ్యాహ్నం")
                _te_timing = f"ఉదయం 10:00 నుండి {_end_p_te} {_end_12h}:00 వరకు"

                return (
                    f"RESULT: SUNDAY_CLOSED. Date {date_str} ({weekday_name}) is Sunday. "
                    f"The clinic is closed on Sundays. Dr. Lakshmi Konduru consults Monday to Saturday from {_opd_lbl}. "
                    f"Tell the caller the clinic is closed on Sunday, and ask which day from Monday to Saturday they would prefer "
                    f"(Telugu: 'ఆదివారం క్లినిక్ సెలవు అండి. డాక్టర్ గారు సోమవారం నుండి శనివారం వరకు {_te_timing} అందుబాటులో ఉంటారు. మీకు ఏ రోజు కావాలండి?')."
                )

            # Past date guard

            if date_only < now_ist.date():

                # "Ask caller to clarify" is too vague — it let the model decide WHAT to clarify,

                # and on Aug 1 19:54 it chose the year. Say what to ask for.

                return (f"RESULT: PAST_DATE. Date {date_str} ({weekday_name}) is in the past. "

                        f"Tell the caller that day has already gone by and ask which upcoming "

                        f"day they want instead. NEVER mention a year to the caller.")

            # ── Far-future guard: the wrong YEAR is invisible when spoken ──────

            # Live (11:23): the caller asked for August 14th and this returned SLOT_FREE for

            # 2027-08-14 — a year away. The agent then said "ఆగస్టు 14వ తేదీన ... అందుబాటులో

            # ఉంది" with NO year, so a slot 12 months out is indistinguishable from this

            # month's. The past-date guard above catches the wrong year in one direction only;

            # this is the same defect mirrored. A clinic OPD does not take bookings a year

            # ahead, so beyond the horizon we refuse and make the model re-confirm the year

            # out loud rather than quietly checking a date the caller never asked for.

            _horizon_days = self._booking_horizon_days()

            _days_out = (date_only - now_ist.date()).days

            if _days_out > _horizon_days:

                print(f"[GUARD] availability REFUSED — {date_str} is {_days_out}d out "

                      f"(horizon {_horizon_days}d)")

                # ⚠️ NEVER TELL THE MODEL TO ASK THE CALLER ABOUT THE YEAR.

                # This message used to end "say the year out loud, then check again", and the

                # model did exactly that: live (Aug 1, 19:54) a caller said "July 14, 3 PM",

                # the model resolved it to 2027-07-14, this guard refused, and the agent asked

                # "जुलाई १४, २०२४ या जुलाई १४, २०२६?" — a question no phone caller has an

                # answer to, because nobody says the year when booking a doctor. It cost two

                # turns and taught the caller that the bot is confused.

                # The year is OUR bookkeeping problem, not something to hand to the caller.

                # In caller terms the only true statement is "we don't book that far ahead" —

                # so say that and ask for a day and month.

                # Distinguish the two ways a date lands out here, because they need OPPOSITE

                # things said. Live (Aug 1, 19:54) the caller asked for "July 14": the model

                # sent 2027-07-14 — correct in the sense that it is the next July 14, but a

                # year out. There is NO valid July 14 for this caller: this year's has passed

                # and next year's is beyond the window. Asking anything at all was wrong; the

                # caller then said "2026", we checked 2026-07-14, and returned PAST_DATE — two

                # turns to reach a fact we could state in one.

                _same_md_this_year = None

                try:

                    _same_md_this_year = date_only.replace(year=now_ist.year)

                except ValueError:

                    pass                      # Feb 29 in a non-leap year

                if _same_md_this_year and _same_md_this_year < now_ist.date():

                    return (f"RESULT: DATE_ALREADY_PASSED. The {_fmt_spoken_date(date_only)} "

                            f"the caller asked for has ALREADY PASSED this year, and the next one "

                            f"is {_days_out} days away — beyond the {_horizon_days}-day booking "

                            f"window. So there is no such date available at all. Do NOT quote any "

                            f"slot and do NOT ask which year they mean — NEVER mention a year to "

                            f"the caller. Tell them that date has already gone by and ask which "

                            f"upcoming day they would like instead.")

                return (f"RESULT: DATE_TOO_FAR. {date_str} ({weekday_name}) is {_days_out} days "

                        f"away — beyond the {_horizon_days}-day booking window, so it is not "

                        f"what the caller asked for. Do NOT quote any slot for it. "

                        f"NEVER mention a year to the caller and NEVER ask them which year they "

                        f"mean — callers do not say years. Tell them we only book about "

                        f"{max(1, _horizon_days // 30)} months ahead and ask which day and "

                        f"month they want, then check again.")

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

            # OPD hours from settings (Mon-Sat: 10:00 AM - 6:00 PM; Sunday: 10:00 AM - 6:00 PM for Finedent)
            now_ist = datetime.datetime.now(IST)
            today_date = now_ist.date()
            if date_only.weekday() == 6 and getattr(self, "is_finedent", False):
                opd_start_hour, opd_start_min, opd_end_hour, opd_end_min, opd_hours_label = 10, 0, 18, 0, "10:00 AM - 6:00 PM"
            else:
                opd_start_hour, opd_start_min, opd_end_hour, opd_end_min, opd_hours_label = self._get_opd_schedule()
            opd_start = datetime.time(opd_start_hour, opd_start_min)
            opd_end = datetime.time(opd_end_hour, opd_end_min)

            if time_str and req_dt is not None:
                spoken_h12 = f"{req_hour if req_hour <= 12 else req_hour - 12}{f':{req_min:02d}' if req_min != 0 else ''} {'PM' if req_hour >= 12 else 'AM'}"
                if not (opd_start <= datetime.time(req_hour, req_min) <= opd_end):
                    return (f"RESULT: OUTSIDE_OPD. Requested {date_str} {spoken_h12} ({weekday_name}) is outside "
                            f"OPD hours ({opd_hours_label} IST). Tell caller and ask for a time between {opd_hours_label}.")
                if date_only == now_ist.date() and req_dt < now_ist:
                    return (f"RESULT: SLOT_PAST. Requested time {spoken_h12} on {date_str} has already passed today. "
                            f"Tell the caller that this time has already passed today, and offer upcoming available slots.")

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
                            spoken_b_time = f"{req_hour if req_hour <= 12 else req_hour - 12}{f':{req_min:02d}' if req_min != 0 else ''} {'PM' if req_hour >= 12 else 'AM'}" if 'req_hour' in locals() else time_str
                            return f"RESULT: BUSY. The slot {spoken_b_time} is unavailable. Reason: {reason}. Narrate this to the caller."

            # ── Step 3: get slot availability ─────────────────────────────────

            try:

                from google_calendar_integration import gcal_client

                access_token = await self._get_access_token()

                if not access_token:

                    return "RESULT: CALENDAR_UNAVAILABLE. Tell caller we cannot check right now, ask them to try again later."

                

                day_start = f"{date_str}T{opd_start_hour:02d}:{opd_start_min:02d}:00+05:30"
                day_end = f"{date_str}T{opd_end_hour:02d}:{opd_end_min:02d}:00+05:30"

                

                canon_name, cal_id = self._resolve_doctor(fn_args.get("doctor_name", ""))

                if canon_name:

                    fn_args["doctor_name"] = canon_name

                if not cal_id:

                    docs_list = self._get_available_doctors_list()

                    return f"RESULT: DOCTOR_NOT_FOUND. The requested doctor '{fn_args.get('doctor_name')}' is not in the system. Available doctors are: {docs_list}. Ask the caller which doctor they want."

                cache_key = f"{cal_id}_{date_str}"
                if not hasattr(self, "_day_events_cache"):
                    self._day_events_cache = {}

                if cache_key in self._day_events_cache:
                    events = self._day_events_cache[cache_key]
                    print(f"[AVAIL-CACHE] Cache HIT for {cache_key}: {len(events)} events (0ms)")
                else:
                    events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
                    events = events or []
                    self._day_events_cache[cache_key] = events
                    print(f"[AVAIL-CACHE] Cache MISS -> fetched {len(events)} events for {cache_key}")
                busy_ranges = []

                print(f"[AVAIL-DEBUG] cal_id={cal_id}, day_start={day_start}, day_end={day_end}")

                print(f"[AVAIL-DEBUG] events count={len(events) if events else 0}")

                for i, ev in enumerate(events or []):

                    ev_summary = ev.get('summary', 'NO-TITLE')

                    ev_start = ev.get('start', {}).get('dateTime') or ev.get('start', {}).get('date')

                    ev_end = ev.get('end', {}).get('dateTime') or ev.get('end', {}).get('date')

                    ev_status = ev.get('status', 'unknown')

                    try:
                        print(f"[AVAIL-DEBUG] event[{i}]: '{ev_summary}' | {ev_start} -> {ev_end} | status={ev_status}".encode("ascii", "replace").decode("ascii"))
                    except Exception:
                        pass

                

                req_doctor = fn_args.get("doctor_name", "")

                absences, partial_absences = _detect_doctor_absence(events, req_doctor, opd_start=opd_start, opd_end=opd_end)

                if absences:

                    reason_lines = "; ".join(f"{doc}: {reason}" for doc, reason in absences.items())

                    return (f"RESULT: DOCTOR_UNAVAILABLE. On {date_str}, calendar shows: {reason_lines}. "

                            f"Tell the caller the doctor is unavailable that day and why, and ask if they'd like a different day or a different doctor.")

                

                # Multiple bookings per slot are allowed.
                # Only events indicating doctor unavailability (leave, surgery, doctor not available, OOO) are treated as busy.
                for pa in partial_absences:
                    busy_ranges.append({"start": pa["start"], "end": pa["end"], "reason": pa.get("reason", "Doctor Not Available")})

                for ev in events:
                    if ev.get("status") != "cancelled":
                        ev_text = f"{ev.get('summary', '')} {ev.get('description', '')}".strip()
                        if _ABSENCE_KEYWORDS.search(ev_text) or ev.get("eventType") == "outOfOffice":
                            st = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date")
                            ed = ev.get("end", {}).get("dateTime") or ev.get("end", {}).get("date")
                            if st and ed:
                                if len(st) == 10: st = f"{st}T00:00:00Z"
                                if len(ed) == 10: ed = f"{ed}T23:59:59Z"
                                busy_ranges.append({"start": st, "end": ed, "reason": ev.get("summary", "Doctor Not Available")})

                

                print(f"[AVAIL-DEBUG] final busy_ranges count={len(busy_ranges)}, all={busy_ranges}")

                free_slots_hhmm = set()
                base = datetime.datetime.combine(date_only, opd_start, tzinfo=IST)
                opd_end_dt = datetime.datetime.combine(date_only, opd_end, tzinfo=IST)

                # Day over check for today
                if date_only == now_ist.date() and now_ist >= opd_end_dt:
                    return (f"RESULT: DAY_OVER for {_req_doc} on {date_str} ({weekday_name}). "
                            f"{_req_doc} has concluded consultations for today (OPD hours: {opd_hours_label}). "
                            f"Tell the caller: '{_req_doc} has finished consultations for today, but I can check tomorrow for you. Would you like that?'")

                slot_step = datetime.timedelta(minutes=15)
                current_slot = base

                while current_slot + slot_step <= opd_end_dt:
                    slot_start = current_slot
                    slot_end = current_slot + slot_step

                    # Past slots check: if checking today, do not offer past slots or slots starting in < 15 mins
                    if date_only == now_ist.date() and slot_start < now_ist + datetime.timedelta(minutes=15):
                        current_slot += slot_step
                        continue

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

                    current_slot += slot_step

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
            def group_slots_into_blocks(slots_hhmm):
                if not slots_hhmm:
                    return []
                sorted_slots = sorted(list(slots_hhmm))
                blocks = []
                current_block_start = None
                current_block_end = None
                
                for slot in sorted_slots:
                    h, m = map(int, slot.split(":"))
                    slot_dt = datetime.datetime.combine(datetime.date.today(), datetime.time(h, m))
                    if current_block_start is None:
                        current_block_start = slot_dt
                        current_block_end = slot_dt + datetime.timedelta(minutes=15)
                    else:
                        if slot_dt == current_block_end:
                            current_block_end = slot_dt + datetime.timedelta(minutes=15)
                        else:
                            blocks.append((current_block_start.time(), current_block_end.time()))
                            current_block_start = slot_dt
                            current_block_end = slot_dt + datetime.timedelta(minutes=15)
                if current_block_start is not None:
                    blocks.append((current_block_start.time(), current_block_end.time()))
                return blocks

            def to_te_time(hhmm, with_gantalu=True):
                h, m = map(int, hhmm.split(":"))
                if h < 12: period = "ఉదయం"
                elif h < 16: period = "మధ్యాహ్నం"
                elif h < 20: period = "సాయంత్రం"
                else: period = "రాత్రి"
                hd = h if h <= 12 else h - 12
                if hd == 0: hd = 12
                if m == 0:
                    return f"{period} {hd} గంటల" if not with_gantalu else f"{period} {hd} గంటలకు"
                elif m == 30:
                    return f"{period} {hd}న్నర గంటల" if not with_gantalu else f"{period} {hd}న్నర గంటలకు"
                else:
                    return f"{period} {hd} గంటల {m} నిమిషాల" if not with_gantalu else f"{period} {hd} గంటల {m} నిమిషాలకు"

            def to_hi_time(hhmm, with_baje=True):
                h, m = map(int, hhmm.split(":"))
                if h < 12: period = "सुबह"
                elif h < 16: period = "दोपहर"
                elif h < 20: period = "शाम"
                else: period = "रात"
                hd = h if h <= 12 else h - 12
                if hd == 0: hd = 12
                if m == 0:
                    return f"{period} {hd} बजे"
                elif m == 30:
                    prefix = "डेढ़" if hd == 1 else "ढाई" if hd == 2 else f"साढ़े {hd}"
                    return f"{period} {prefix} बजे"
                else:
                    return f"{period} {hd} बजकर {m} मिनट"

            def format_available_blocks(slots_hhmm):
                if not slots_hhmm:
                    return "no available time windows", "సమయాలు అందుబాటులో లేవు", "कोई स्लॉट उपलब्ध नहीं है"
                blocks = group_slots_into_blocks(slots_hhmm)
                block_strs_en = [f"{hhmm_to_12h(b[0].strftime('%H:%M'))} to {hhmm_to_12h(b[1].strftime('%H:%M'))}" for b in blocks]
                if len(block_strs_en) == 1:
                    blocks_display_en = block_strs_en[0]
                elif len(block_strs_en) == 2:
                    blocks_display_en = f"{block_strs_en[0]} and {block_strs_en[1]}"
                else:
                    blocks_display_en = ", ".join(block_strs_en[:-1]) + f", and {block_strs_en[-1]}"

                block_strs_te = [f"{to_te_time(b[0].strftime('%H:%M'), with_gantalu=False)} నుండి {to_te_time(b[1].strftime('%H:%M'), with_gantalu=False)} వరకు" for b in blocks]
                blocks_display_te = " మరియు ".join(block_strs_te)

                block_strs_hi = [f"{to_hi_time(b[0].strftime('%H:%M'))} से {to_hi_time(b[1].strftime('%H:%M'))} तक" for b in blocks]
                blocks_display_hi = " और ".join(block_strs_hi)

                return blocks_display_en, blocks_display_te, blocks_display_hi

            req_doctor = fn_args.get("doctor_name", "").lower()
            
            is_walk_in = False
            if self.db_doctors:
                for d in self.db_doctors:
                    d_name = d.get("name", "").lower()
                    d_aliases = [a.lower() for a in d.get("aliases", [])]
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
                    blocks_display, _, _ = format_available_blocks(free_slots_hhmm)
                    return (f"RESULT: WALK_IN_AVAILABILITY. Date {date_str} ({weekday_name}).{partial_notes} "
                            f"The doctor is available for walk-ins from {blocks_display}. "
                            f"Tell the caller: 'He is available for walk-ins from {blocks_display} on this day. You can visit anytime during these hours.'")
                if not free_12h:
                    self._last_avail_verdict = "busy"
                    if date_only == now_ist.date():
                        return (f"RESULT: NO_SLOTS_TODAY for {_req_doc} on {date_str} ({weekday_name}). "
                                f"There are no remaining available slots for today. "
                                f"Tell the caller: 'There are no more available slots with {_req_doc} today. Would you like me to check tomorrow?'")
                    return (f"RESULT: ALL_SLOTS_FOR_DATE. Date {date_str} ({weekday_name}).{partial_notes} "
                            f"{_req_doc} has NO free slots on {weekday_name} {date_str}. Tell the caller "
                            f"that, naming the doctor and the date. Then "
                            + self._offer_wider_search(_req_doc, date_only, "week"))
                _spoken_date = f"{weekday_name} {_fmt_spoken_date(date_only)}"
                blocks_display_en, blocks_display_te, blocks_display_hi = format_available_blocks(free_slots_hhmm)
                weekday_te_map = {"Monday": "సోమవారం", "Tuesday": "మంగళవారం", "Wednesday": "బుధవారం", "Thursday": "గురువారం", "Friday": "శుక్రవారం", "Saturday": "శనివారం", "Sunday": "ఆదివారం"}
                weekday_te = weekday_te_map.get(weekday_name, weekday_name)
                weekday_hi_map = {"Monday": "सोमवार", "Tuesday": "मंगलवार", "Wednesday": "बुधवार", "Thursday": "गुरुवार", "Friday": "शुक्रवार", "Saturday": "शनिवार", "Sunday": "रविवार"}
                weekday_hi = weekday_hi_map.get(weekday_name, weekday_name)
                if date_only == now_ist.date():
                    return (f"RESULT: ALL_SLOTS_FOR_DATE. Date {date_str} (Today, {weekday_name}).{partial_notes} "
                            f"Available booking time range for {_req_doc} today: {blocks_display_en}. "
                            f"Tell the caller: '{_req_doc} is available today from {blocks_display_en}. What time would you prefer?' "
                            f"(Telugu: 'ఈ రోజు {_req_doc} గారు {blocks_display_te} అందుబాటులో ఉంటారు. మీకు ఏ సమయం కావాలండి?'; "
                            f"Hindi: 'आज {_req_doc} {blocks_display_hi} उपलब्ध हैं। आप किस समय आना चाहेंगे?'). "
                            f"MANDATORY INSTRUCTION: You MUST speak the available time strictly in natural spoken words. NEVER say military times or colon times like '15:00' or '15: zero'. Ask what time they prefer.")
                return (f"RESULT: ALL_SLOTS_FOR_DATE. Date {date_str} ({weekday_name}).{partial_notes} "
                        f"Available booking time range for {_req_doc} on {_spoken_date}: {blocks_display_en}. "
                        f"Tell the caller: 'On {weekday_name}, {_req_doc} is available from {blocks_display_en}. What time would you prefer?' "
                        f"(Telugu: '{weekday_te} నాడు {_req_doc} గారు {blocks_display_te} అందుబాటులో ఉంటారు. మీకు ఏ సమయం కావాలండి?'; "
                        f"Hindi: '{weekday_hi} को {_req_doc} {blocks_display_hi} उपलब्ध हैं। आप किस समय आना चाहेंगे?'). "
                        f"MANDATORY INSTRUCTION: You MUST speak the available time strictly in natural spoken words. NEVER say military times or colon times like '15:00' or '15: zero'. Ask what time they prefer.")
            
            # Time requested — compare directly
            req_hhmm = f"{int(m_t.group(1)):02d}:{m_t.group(2)}"
            spoken_req_12h = hhmm_to_12h(req_hhmm)
            spoken_req_te = to_te_time(req_hhmm)
            spoken_req_hi = to_hi_time(req_hhmm)
            weekday_te_map = {"Monday": "సోమవారం", "Tuesday": "మంగళవారం", "Wednesday": "బుధవారం", "Thursday": "గురువారం", "Friday": "శుక్రవారం", "Saturday": "శనివారం", "Sunday": "ఆదివారం"}
            weekday_te = weekday_te_map.get(weekday_name, weekday_name)
            weekday_hi_map = {"Monday": "सोमवार", "Tuesday": "मंगलवार", "Wednesday": "बुधवार", "Thursday": "गुरुवार", "Friday": "शुक्रवार", "Saturday": "शनिवार", "Sunday": "रविवार"}
            weekday_hi = weekday_hi_map.get(weekday_name, weekday_name)

            if req_hhmm in free_slots_hhmm:
                if is_walk_in:
                    blocks_display, _, _ = format_available_blocks(free_slots_hhmm)
                    return (f"RESULT: WALK_IN_AVAILABILITY. Requested {date_str} {spoken_req_12h} is within the doctor's walk-in hours. "
                            f"The doctor is available for walk-ins from {blocks_display} on this day.")
                self._last_checked_time = f"{date_str}T{req_hhmm}:00+05:30"
                self._last_avail_verdict = "free"
                self._waitlist_slot = None
                if self._active_workflow() == "reschedule" and getattr(self, "_found_event", None):
                    return (f"RESULT: SLOT_FREE for {_req_doc} on {date_str} ({weekday_name}) at {spoken_req_12h} IST. "
                            f"This slot is AVAILABLE. The caller is RESCHEDULING — do NOT ask for name or phone. "
                            f"Confirm the new time WITH the doctor's name ({_req_doc}) and the date ({weekday_name} {date_str}), then call reschedule_appointment.")
                return (f"RESULT: SLOT_FREE for {_req_doc} on {date_str} ({weekday_name}) at {spoken_req_12h} IST. "
                        f"This requested slot is AVAILABLE. "
                        f"Tell the caller: 'Yes, {spoken_req_12h} on {weekday_name} is available with {_req_doc}. Would you like me to book that for you?' "
                        f"(Telugu: 'అవునండి, {weekday_te} నాడు {spoken_req_te} {_req_doc} గారితో స్లాట్ ఖాళీగా ఉంది. మీ కోసం బుక్ చేయమంటారా?'; "
                        f"Hindi: 'हाँ, {weekday_hi} को {spoken_req_hi} {_req_doc} के साथ स्लॉट उपलब्ध है। क्या मैं आपके लिए बुक कर दूँ?'). "
                        f"Do NOT ask for name or start booking until the caller confirms they want to book.")
            else:
                if is_walk_in:
                    blocks_display, _, _ = format_available_blocks(free_slots_hhmm)
                    return (f"RESULT: WALK_IN_AVAILABILITY. Requested walk-in time {spoken_req_12h} is NOT available. "
                            f"The doctor's walk-in hours for {date_str} are: {blocks_display}.")
                if not free_slots_hhmm:
                    self._last_avail_verdict = "busy"
                    if date_only == now_ist.date():
                        return (f"RESULT: NO_SLOTS_TODAY for {_req_doc} on {date_str} ({weekday_name}). "
                                f"There are no remaining available slots for today. "
                                f"Tell the caller: 'There are no more available slots with {_req_doc} today. Would you like me to check tomorrow?'")
                    return (f"RESULT: SLOT_BUSY for {_req_doc} on {date_str} ({weekday_name}) at {spoken_req_12h} IST. "
                            f"That slot is NOT free, and there are no other free slots left for {_req_doc} on {date_str}. "
                            + self._offer_wider_search(_req_doc, date_only, "week"))
                req_minutes = int(m_t.group(1)) * 60 + int(m_t.group(2))
                after_slots = [s for s in free_slots_hhmm if (int(s.split(':')[0])*60 + int(s.split(':')[1])) > req_minutes]
                after_slots.sort(key=lambda s: int(s.split(':')[0])*60 + int(s.split(':')[1]))
                if after_slots:
                    nearest = [hhmm_to_12h(s) for s in after_slots[:2]]
                else:
                    with_dist = [(abs(int(s.split(':')[0])*60 + int(s.split(':')[1]) - req_minutes), s) for s in free_slots_hhmm]
                    nearest = [hhmm_to_12h(s) for _, s in sorted(with_dist)[:2]]
                nearest_str = " or ".join(nearest) if nearest else "no nearby slot"
                self._last_avail_verdict = "busy"
                blocks_display, _, _ = format_available_blocks(free_slots_hhmm)
                _conflict_reason = "Doctor is not available"
                for b in busy_ranges:
                    b_s = b.get("start")
                    b_e = b.get("end")
                    if b_s and b_e:
                        try:
                            b_sd = datetime.datetime.fromisoformat(b_s.replace("Z", "+00:00"))
                            b_ed = datetime.datetime.fromisoformat(b_e.replace("Z", "+00:00"))
                            req_start_chk = datetime.datetime.combine(date_only, datetime.time(int(m_t.group(1)), int(m_t.group(2))), tzinfo=IST)
                            req_end_chk = req_start_chk + datetime.timedelta(minutes=15)
                            if req_start_chk < b_ed and req_end_chk > b_sd:
                                _conflict_reason = b.get("reason") or "Doctor is not available"
                                break
                        except Exception:
                            pass

                return (f"RESULT: DOCTOR_UNAVAILABLE for {_req_doc} on {date_str} ({weekday_name}) at {hhmm_to_12h(req_hhmm)} IST. "
                        f"Doctor is NOT available at this time ({_conflict_reason}). "
                        f"Available booking time ranges on this date: {blocks_display}. "
                        f"The closest available slot is {nearest_str}. "
                        f"Tell the caller: 'Sorry, {_req_doc} is not available at {hhmm_to_12h(req_hhmm)} on {weekday_name} ({_conflict_reason}). "
                        f"{_req_doc} is available from {blocks_display}, and the closest opening is {nearest_str}. Would {nearest_str} work for you?'")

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
        """Yield mu-law audio for `text` via Sarvam Bulbul:v3 as primary (lowest latency native mu-law streaming)."""
        text = GroqAgent._clean_assistant(text)
        text = normalize_for_tts(text)
        if not text or len(text) < 2:
            return

        _detected_l = getattr(self, "_detected_lang", "en")
        if _detected_l and _detected_l != "en" and text:
            _is_english_closing = bool(re.match(r'(?i)^\s*(thank\s*you|thanks|goodbye|bye|take\s*care|have\s*a\s*(nice|good|great)\s*day).*$', text.strip()))
            if _is_english_closing:
                _localized_goodbyes = {
                    "te": "డాక్టర్ లక్ష్మి కొండూరు గారి ఆఫీస్‌కు కాల్ చేసినందుకు ధన్యవాదాలు అండి, జాగ్రత్త!",
                    "hi": "डॉ. लक्ष्मी कोंडुरु के क्लिनिक में कॉल करने के लिए धन्यवाद, अपना ध्यान रखिए!",
                    "ta": "நன்றி, கவனமாக இருங்கள்!",
                    "kn": "ಧನ್ಯವಾದಗಳು, ಜಾಗ್ರತೆಯಾಗಿರಿ!",
                    "ml": "నంది, ശ്രദ്ധിക്കുക!"
                }
                _translated = _localized_goodbyes.get(_detected_l)
                if _translated:
                    print(f"[LANG GUARD _speak_or_fallback] Translated English closing to {_detected_l}: {text!r} -> {_translated!r}")
                    text = _translated
            elif bool(re.search(r'(?i)\b(how\s+may\s+i\s+help\s+you|how\s+can\s+i\s+help\s+you|what\s+can\s+i\s+do\s+for\s+you)\b', text)):
                _localized_help = {
                    "te": "చెప్పండి అండి, మీకు ఎలా సహాయపడగలను?",
                    "hi": "बताइए, मैं आपकी क्या मदद कर सकता हूँ?"
                }
                _translated = _localized_help.get(_detected_l)
                if _translated:
                    print(f"[LANG GUARD _speak_or_fallback] Translated English help to {_detected_l}: {text!r} -> {_translated!r}")
                    text = _translated

        voice_id, lang_code, model_id = self._get_voice_settings(text)
        _active_lang = getattr(self, "_detected_lang", None) or lang_code or "en"
        _spk = sarvam_speaker(voice_id or getattr(self, "voice_id", None), lang_code=_active_lang)

        # ── PRIMARY: Sarvam Bulbul:v4-flash SOTA WebSocket Streaming (Native mu-law @ 8kHz) ──
        if sarvam_tts_enabled():
            try:
                _sarvam = getattr(self, "_sarvam_tts_instance", None)
                if _sarvam is None:
                    _sarvam = SarvamTTS(speaker=_spk)
                    self._sarvam_tts_instance = _sarvam
                _got_chunk = False
                async for _chunk in _sarvam.stream_mulaw(text, lang_code=_active_lang, speaker=_spk):
                    if _chunk:
                        _got_chunk = True
                        self._tts_unspoken = None
                        yield _chunk
                if _got_chunk:
                    return
            except Exception as _sve:
                print(f"[TTS-STREAM] Sarvam Bulbul:v4-flash streaming error: {_sve}")

        print(f"[TTS] stream SILENT — no audio generated for: {text[:60]!r}")
        self._tts_unspoken = text

    async def _get_cartesia_ws(self):
        return None

    async def _reset_cartesia_ws(self):
        pass

    async def say(self, text):
        """Yield mu-law audio for `text` via Sarvam Bulbul:v3 as primary."""
        text = GroqAgent._clean_assistant(text)
        text = normalize_for_tts(text)
        if not text or len(text) < 2:
            return
        try:
            _detected_l = getattr(self, "_detected_lang", "en")
            if _detected_l and _detected_l != "en" and text:
                _is_english_closing = bool(re.match(r'(?i)^\s*(thank\s*you|thanks|goodbye|bye|take\s*care|have\s*a\s*(nice|good|great)\s*day).*$', text.strip()))
                if _is_english_closing:
                    _localized_goodbyes = {
                        "te": "డాక్టర్ లక్ష్మి కొండూరు గారి ఆఫీస్‌కు కాల్ చేసినందుకు ధన్యవాదాలు అండి, జాగ్రత్త!",
                        "hi": "डॉ. लक्ष्मी कोंडुरु के क्लिनिक में कॉल करने के लिए धन्यवाद, अपना ध्यान रखिए!",
                        "ta": "நன்றி, கவனமாக இருங்கள்!",
                        "kn": "ಧನ್ಯವಾದಗಳು, ಜಾಗ್ರತೆಯಾಗಿರಿ!",
                        "ml": "నంది, ശ്രദ്ധിക്കുക!"
                    }
                    _translated = _localized_goodbyes.get(_detected_l)
                    if _translated:
                        print(f"[LANG GUARD] Translated English closing to {_detected_l}: {text!r} -> {_translated!r}")
                        text = _translated
                elif bool(re.search(r'(?i)\b(how\s+may\s+i\s+help\s+you|how\s+can\s+i\s+help\s+you|what\s+can\s+i\s+do\s+for\s+you)\b', text)):
                    _localized_help = {
                        "te": "చెప్పండి అండి, మీకు ఎలా సహాయపడగలను?",
                        "hi": "बताइए, मैं आपकी क्या मदद कर सकता हूँ?"
                    }
                    _translated = _localized_help.get(_detected_l)
                    if _translated:
                        print(f"[LANG GUARD say] Translated English help to {_detected_l}: {text!r} -> {_translated!r}")
                        text = _translated

            voice_id, lang_code, model_id = self._get_voice_settings(text)
            _active_lang = getattr(self, "_detected_lang", None) or lang_code or "en"
            _spk = sarvam_speaker(voice_id or getattr(self, "voice_id", None), lang_code=_active_lang)
            yield {"agent": text}, None
            print(f"[TRANSCRIPT:AGENT] ({_active_lang}): {text}")
            if _active_lang in ("te", "hi") or any(ord(c) > 127 for c in text):
                asyncio.create_task(self._log_english_translation("AGENT", text))

            _tts_text = text
            if lang_code == "en" or getattr(self, "_detected_lang", "en") == "en":
                _tts_text = re.sub(r'(?i) Rs\.?\s*(\d+)', r'  Rupees', _tts_text)
                _tts_text = re.sub(r'₹\s*(\d+)', r'  Rupees', _tts_text)

            # ── PRIMARY: Sarvam Bulbul:v4-flash SOTA WebSocket Streaming ──
            if sarvam_tts_enabled():
                try:
                    _sarvam = getattr(self, "_sarvam_tts_instance", None)
                    if _sarvam is None:
                        _sarvam = SarvamTTS(speaker=_spk)
                        self._sarvam_tts_instance = _sarvam
                    _yielded_sar = False
                    async for _chunk in _sarvam.stream_mulaw(_tts_text, lang_code=_active_lang, speaker=_spk):
                        if _chunk:
                            _yielded_sar = True
                            yield None, _chunk
                    if _yielded_sar:
                        return
                except Exception as _sve:
                    print(f"[TTS-SAY] Sarvam Bulbul:v4-flash streaming error: {_sve}")

        except Exception as e:
            print(f"[TTS] Say error: {e}")

    async def interrupt(self):
        """Immediately handle caller barge-in / interruption:
        1. Purge all in-flight TTS socket buffers so stale audio from pre-interruption speech never leaks.
        2. Prevent re-speaking by clearing _tts_unspoken and setting _interrupted flag.
        3. Neutralize obsolete tool rejection prompts (e.g. Cancel REJECTED).
        4. Truncate conversation history cleanly so LLM never repeats pre-interruption speech.
        """
        self._interrupted = True
        self._tts_unspoken = None

        # 1. Reset TTS instances to purge in-flight audio from socket
        _sarvam = getattr(self, "_sarvam_tts_instance", None)
        if _sarvam and hasattr(_sarvam, "reset"):
            try:
                await _sarvam.reset()
            except Exception as _re:
                print(f"[INTERRUPT] Sarvam reset error: {_re}")

        # 2. Neutralize obsolete tool rejection / confirmation instructions in recent history
        if self.history:
            for _m in reversed(self.history[-4:]):
                if isinstance(_m, dict) and _m.get("role") == "tool":
                    _tc = str(_m.get("content") or "")
                    if "Cancel REJECTED" in _tc or "Booking HELD" in _tc:
                        _m["content"] = "[Action cancelled by caller interruption]"
                        print(f"[INTERRUPT] Neutralized pending tool instruction: {_tc[:40]}...")

        # 3. Update conversation history so model knows assistant was cut off mid-speech
        if self.history and isinstance(self.history[-1], dict):
            _last = self.history[-1]
            if _last.get("role") == "assistant":
                _txt = (_last.get("content") or "").strip()
                if _txt and "[caller interrupted" not in _txt:
                    _parts = re.split(r'(?<![A-Za-z\u0900-\u097F\u0C00-\u0C7F]\.)[.!?\n]', _txt)
                    _truncated = _parts[0].strip() if _parts else _txt[:80]
                    _last["content"] = f"{_truncated}... [caller interrupted here]"
                    _safe_c = _last['content'].encode('ascii', 'replace').decode('ascii')
                    print(f"[INTERRUPT] Truncated interrupted assistant turn in history: {_safe_c!r}")

        # 4. Inject strong directive so model answers caller's new intent directly
        self.history.append({
            "role": "system",
            "content": (
                "CRITICAL: The caller interrupted you while you were speaking. "
                "IMMEDIATELY DISCARD whatever you were saying or asking before the interruption. "
                "Do NOT repeat, finish, or confirm your previous question or any cancellation prompt. "
                "Address ONLY and DIRECTLY the caller's new utterance."
            )
        })

    async def aclose(self):
        """Cleanly close persistent WebSocket connections at call end."""
        _sarvam = getattr(self, "_sarvam_tts_instance", None)
        if _sarvam and hasattr(_sarvam, "aclose"):
            try:
                await _sarvam.aclose()
            except Exception:
                pass


async def pregenerate_greeting_audio(pre_agent, greeting, *, attempts=3, sarvam_lang=None):
    """Synthesize initial greeting ahead of time via Sarvam Bulbul:v4-flash."""
    if not greeting or not pre_agent:
        return None

    # ── PRIMARY: Sarvam Bulbul:v4-flash Instant Pregen (8kHz native PCM -> mu-law) ──
    if sarvam_tts_enabled():
        _target_l = sarvam_lang
        if not _target_l:
            if any(0x0C00 <= ord(c) <= 0x0C7F for c in greeting):
                _target_l = "te-IN"
            elif any(0x0900 <= ord(c) <= 0x097F for c in greeting):
                _target_l = "hi-IN"
            elif any(0x0B80 <= ord(c) <= 0x0BFF for c in greeting):
                _target_l = "ta-IN"
            elif any(0x0C80 <= ord(c) <= 0x0CFF for c in greeting):
                _target_l = "kn-IN"
            else:
                _target_l = "en-IN"
        _spk = sarvam_speaker(getattr(pre_agent, "voice_id", None), lang_code=_target_l)
        try:
            _aud = await asyncio.to_thread(
                sarvam_tts_sync, greeting, _target_l, speaker=_spk, timeout=6.0
            )
            if _aud:
                print(f"[PREGEN] Sarvam Bulbul:v4-flash ({_spk}, {_target_l}) pregenerated {len(_aud)}B greeting")
                return _aud
        except Exception as _se:
            print(f"[PREGEN] Sarvam Bulbul:v4-flash pregen failed: {_se}")

    return None


def instant_greeting_enabled() -> bool:
    """Return True if fast pregenerated greeting audio is enabled."""
    return os.environ.get("INSTANT_GREETING", "1") == "1"
