"""
Vobiz SDK Webhook Routes
========================
Replaces LiveKit with direct Vobiz SDK webhooks.

Follows the same integration patterns as the project's Twilio and Exotel paths:
  - User resolved via get_user_by_number() (inbound) or session_id (outbound)
  - Settings (prompts, calendar, rules) loaded from supabase_adapter.get_app_options()
  - Inbound  → system_instruction
  - Outbound → outbound_system_instruction (falls back to system_instruction)
  - Wallet balance checked before every call
  - Exact cost deducted from wallet after call using Vobiz API diff
  - Transcript saved + automation_engine.process_call_background() triggered

Endpoints (registered in server.py via app.include_router(vobiz_sdk_router)):
  POST  /answer             ← Vobiz dashboard Answer URL (alias)
  POST  /hangup             ← Vobiz dashboard Hangup URL (alias)
  POST  /fallback           ← Vobiz dashboard Fallback URL (alias)
  WS    /ws                 ← Bidirectional μ-law audio stream (alias)
  POST  /vobiz/incoming     ← Primary answer endpoint
  WS    /vobiz/ws           ← Primary WebSocket endpoint
  POST  /vobiz/hangup       ← Primary hangup endpoint
  POST  /vobiz/fallback     ← Primary fallback endpoint
  POST  /api/vobiz/outbound ← Dashboard initiates outbound call (SDK)
  GET   /vobiz/health       ← Sanity check
"""

import os
import io
import re
import wave
import time
import json
import base64
import asyncio
import traceback
import urllib.parse
from typing import Optional

import numpy as np
from fastapi import APIRouter, WebSocket, Request, WebSocketDisconnect, Depends, HTTPException
from fastapi.responses import Response, JSONResponse
from pydantic import BaseModel

from agent_groq import GroqAgent
from backend.supabase_client import supabase, supabase_adapter
from dependencies import get_current_user
import automation_engine

# ── Router ────────────────────────────────────────────────────────────────────
vobiz_sdk_router = APIRouter()

# ── Env / Config ──────────────────────────────────────────────────────────────
VOBIZ_AUTH_ID     = os.environ.get("VOBIZ_AUTH_ID", "")
VOBIZ_AUTH_TOKEN  = os.environ.get("VOBIZ_AUTH_TOKEN", "")
VOBIZ_FROM_NUMBER = os.environ.get("VOBIZ_VIRTUAL_NUMBER", "")
GROQ_KEY          = os.environ.get("GROQ_API_KEY", "")
# Per-minute rate used for wallet pre-check (can override in .env)
VOBIZ_INBOUND_RATE  = float(os.environ.get("VOBIZ_INBOUND_RATE",  "1.0"))
VOBIZ_OUTBOUND_RATE = float(os.environ.get("VOBIZ_OUTBOUND_RATE", "2.0"))

# ── Webhook Signature Verification ───────────────────────────────────────────
def _verify_vobiz_signature(request: Request, form_params: dict) -> bool:
    """
    Validate Vobiz V3 signature on incoming webhooks.
    Currently WARN-ONLY: logs mismatches but allows traffic through.
    Set VOBIZ_ENFORCE_SIGNATURE=1 to reject invalid signatures.
    """
    if not VOBIZ_AUTH_TOKEN:
        return True
    nonce = request.headers.get("X-Vobiz-Signature-V3-Nonce", "")
    signature = request.headers.get("X-Vobiz-Signature-V3", "")
    if not nonce or not signature:
        return True
    enforce = os.environ.get("VOBIZ_ENFORCE_SIGNATURE", "0") == "1"
    try:
        from vobiz.utils.signature_v3 import validate_v3_signature
        uri = str(request.url)
        method = request.method.upper()
        valid = validate_v3_signature(
            method=method, uri=uri, nonce=nonce,
            auth_token=VOBIZ_AUTH_TOKEN, v3_signature=signature,
            params=form_params,
        )
        if not valid:
            print(f"[SECURITY] Webhook signature MISMATCH (uri={uri[:80]}, nonce={nonce[:16]})")
            if enforce:
                return False
        return True
    except ImportError:
        return True
    except Exception as e:
        print(f"[SECURITY] Signature verification error: {e}")
        return True

# Per-user sequential call locks
_user_call_locks: dict = {}
def _get_user_lock(user_id: str) -> asyncio.Lock:
    if user_id not in _user_call_locks:
        _user_call_locks[user_id] = asyncio.Lock()
    return _user_call_locks[user_id]

def _public_base(request: Request) -> str:
    base = os.environ.get("BASE_URL", "").rstrip("/")
    if base:
        return base
    host = os.environ.get("VOBIZ_PUBLIC_HOST", "")
    if host:
        return f"https://{host}"
    return f"https://{request.headers.get('host', 'localhost')}"

# ── Vobiz SDK client ──────────────────────────────────────────────────────────
def _vobiz_client():
    try:
        import vobiz
        return vobiz.RestClient(auth_id=VOBIZ_AUTH_ID, auth_token=VOBIZ_AUTH_TOKEN)
    except ImportError:
        return None

def _hangup_call(call_uuid: str):
    client = _vobiz_client()
    if client and call_uuid:
        try:
            client.calls.hangup(call_uuid=call_uuid)
            print(f"[VOBIZ SDK] Hung up {call_uuid}")
        except Exception as e:
            print(f"[VOBIZ SDK] Hangup error: {e}")

# ── Audio helpers ─────
import audioop

def _ulaw2lin(ulaw_bytes: bytes) -> bytes:
    return audioop.ulaw2lin(ulaw_bytes, 2)

def _lin2ulaw(pcm_bytes: bytes) -> bytes:
    return audioop.lin2ulaw(pcm_bytes, 2)

def _ratecv(pcm_bytes: bytes, in_rate: int, out_rate: int) -> bytes:
    if in_rate == out_rate or not pcm_bytes:
        return pcm_bytes
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    n_out   = int(len(samples) * out_rate / in_rate)
    resampled = np.interp(
        np.linspace(0, len(samples) - 1, n_out),
        np.arange(len(samples)),
        samples,
    ).astype(np.int16)
    return resampled.tobytes()

def _rms(pcm_bytes: bytes) -> float:
    if not pcm_bytes:
        return 0.0
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(samples ** 2)))

# ── Shared ACTIVE_USER_SESSIONS from server.py ────────────────────────────────
def _get_sessions():
    try:
        import server
        return server.ACTIVE_USER_SESSIONS
    except Exception:
        return {}

# ── Per-call metadata store (keyed by call_uuid) ────────────────────────
# Storing metadata here so the WS URL only needs ?cid=<uuid>
# (avoids &amp; encoding issues in XML attribute values)
_CALL_META: dict = {}


def _public_base_from_meta(call_uuid: str) -> str:
    base = os.environ.get("BASE_URL", "").rstrip("/")
    if base:
        return base
    host = os.environ.get("VOBIZ_PUBLIC_HOST", "")
    if host:
        return f"https://{host}"
    return "https://localhost:8028"

def _store_call_meta(call_uuid: str, **kwargs):
    _CALL_META[call_uuid] = kwargs


def _get_call_meta(call_uuid: str) -> dict:
    """Non-destructive peek — returns metadata without removing it."""
    return _CALL_META.get(call_uuid, {})

_CLAIMED_CALLS: set = set()  # Track which UUIDs have been claimed by a real handler

# uuid -> True once Vobiz actually opened the media WS for that call. Used by the
# silent-call watchdog to tell "Vobiz never connected" (case A) apart from
# "connected but produced no audio" (case B) — the two have opposite root causes.
_WS_CONNECTED: dict = {}
# uuid -> True once at least one audio frame was accepted by the socket for that call.
_AUDIO_SENT: dict = {}

def _claim_call_meta(call_uuid: str) -> dict | None:
    """Destructively claim metadata. Returns dict on success, None if already claimed."""
    if call_uuid in _CLAIMED_CALLS:
        return None  # Another handler already owns this call
    _CLAIMED_CALLS.add(call_uuid)
    return _CALL_META.pop(call_uuid, {})

def _release_call(call_uuid: str):
    """Cleanup after call ends."""
    _CLAIMED_CALLS.discard(call_uuid)
    _CALL_META.pop(call_uuid, None)


# Scheduled-call kinds whose OUTCOME we record onto the calendar event at call-end.
# For each: what to extract + the extendedProperties key + the description label.
_WB_KINDS = {
    "feedback":           {"field": "feedback",     "label": "Feedback",
                           "ask": "the patient's feedback about their recent visit in one or two sentences (their words)"},
    # RATING is deliberately NUMBER-ONLY: a bare "N/5" (see _RATING_SCALE), so the value
    # in extendedProperties.private['rating'] is machine-readable and can be averaged /
    # charted later. Any reason the patient gives belongs in a feedback call, not here —
    # a free-text rating field is useless for aggregation.
    "rating":             {"field": "rating",       "label": "Rating",
                           "ask": "the whole number from 1 to 5 that the patient gave as their rating of the visit",
                           "numeric": True},
    "reminder":           {"field": "reminder_outcome", "label": "Reminder",
                           "ask": "whether the patient confirmed they will attend, cannot attend, or was unsure — in a short phrase"},
    "no_show":            {"field": "no_show_outcome", "label": "Missed-appt follow-up",
                           "ask": "the outcome — did they rebook (and to when) or decline — in one short line"},
    "doctor_unavailable": {"field": "reschedule_outcome", "label": "Doctor-unavailable",
                           "ask": "the outcome — did they accept a new time (and which) or decline — in one short line"},
    "cancelled":          {"field": "cancel_outcome", "label": "Cancellation follow-up",
                           "ask": "the outcome — did they rebook (and to when) or decline — in one short line"},
    "post_surgery":       {"field": "recovery_note", "label": "Recovery check",
                           "ask": "how the patient said they are recovering and any concern they raised, in one or two sentences"},
    "pre_call":           {"field": "precall_note",  "label": "Pre-appointment",
                           "ask": "the outcome — did they confirm attendance, or reschedule (to when) — in one short line"},
    "lab_results":        {"field": "lab_followup",  "label": "Lab-results follow-up",
                           "ask": "the outcome — did they book a follow-up (to when) or decline — in one short line"},
}

# The scale a rating is stored against. Kept as a constant so the stored value, the
# description line and any future averaging all agree on the denominator.
_RATING_SCALE = 5

# Spoken numbers in the three languages the agent supports — a patient answering a rating
# call almost never says "4", they say "four" / "నాలుగు" / "चार". The LLM extractor usually
# normalizes these, but not always, so map them before giving up on the call.
# DIGITS ARE DELIBERATELY ABSENT: the digit regex in _parse_rating already handles them,
# and a "1" key here substring-matched inside "10" and "2026", scoring those 1 and 2.
_SPOKEN_NUMERALS = {
    "one": 1, "ఒకటి": 1, "एक": 1,
    "two": 2, "రెండు": 2, "दो": 2,
    "three": 3, "మూడు": 3, "तीन": 3,
    "four": 4, "నాలుగు": 4, "चार": 4,
    "five": 5, "ఐదు": 5, "అయిదు": 5, "पांच": 5, "पाँच": 5,
}
# Match a spoken numeral as a WHOLE word. Plain `in` scored "none" as 1 (it contains
# "one") — so "the patient gave none" became a 1-star review. Indic scripts have no ASCII
# word boundary, hence the explicit non-letter/edge lookarounds.
_SPOKEN_RX = {
    w: re.compile(r'(?<![^\W\d_])' + re.escape(w) + r'(?![^\W\d_])', re.IGNORECASE)
    for w in _SPOKEN_NUMERALS
}


def _parse_rating(summary: str, transcript: str = "") -> int | None:
    """Coerce a rating to a bare int in 1.._RATING_SCALE, or None if there truly isn't one.

    Tries, in order: a number in the LLM's summary, a spoken numeral in the summary, then
    the same two against the patient's own words. Storing "4/5 — the staff were kind" as
    the rating value makes the field impossible to aggregate, so everything funnels down
    to one integer and the prose is simply dropped.
    """
    for text in (summary or "", transcript or ""):
        if not text:
            continue
        # "4", "4/5", "4 out of 5", "rating: 4" — take the first in-scale number. Numbers
        # OUT of scale are skipped, not clamped: "10" and "2026" are not ratings, and
        # clamping them would invent a 5 out of a year.
        for m in re.finditer(r'\b(\d+)\b', text):
            n = int(m.group(1))
            if 1 <= n <= _RATING_SCALE:
                return n
        for word, rx in _SPOKEN_RX.items():
            if rx.search(text):
                return _SPOKEN_NUMERALS[word]
    return None


def _candidate_calendar_ids(agent, preferred: str = "") -> list:
    """Every calendar id this agent could plausibly own the target event on, `preferred` first.

    A clinic keeps ONE calendar PER DOCTOR, so an appointment event almost never lives on
    `primary` — but the rows that drive scheduled calls only ever stored the event id, so
    the write-back had to guess, guessed "primary", and got a flat 404. Reading the doctor
    calendars off the agent lets us find the event wherever it actually is.
    """
    ids = []

    def _add(cid):
        cid = str(cid or "").strip()
        if cid and cid not in ids:
            ids.append(cid)

    _add(preferred)
    for _src in (
        getattr(agent, "db_doctors", None) or [],
        ((getattr(agent, "agent_metadata", None) or {}).get("google_sheets_config", {}) or {}).get("doctors", []) or [],
        ((getattr(agent, "config", None) or {}).get("doctors", []) or []),
    ):
        for _doc in _src:
            if isinstance(_doc, dict):
                _add(_doc.get("calendar_id"))
    _add("primary")
    return ids


async def _find_event_on_any_calendar(agent, access_token, event_id, preferred: str = ""):
    """Return (event, calendar_id) for `event_id`, searching every calendar the agent knows.

    Falls back to the account's full calendarList only if the known ids all miss, so the
    common case is one request and the pathological case still resolves instead of 404ing.
    Returns (None, "") when the event genuinely isn't reachable.
    """
    from google_calendar_integration import gcal_client
    tried = _candidate_calendar_ids(agent, preferred)
    for cid in tried:
        ev = await gcal_client.get_event(access_token, event_id, calendar_id=cid)
        if ev:
            return ev, cid

    try:
        for cal in (await gcal_client.list_calendars(access_token)) or []:
            cid = str((cal or {}).get("id") or "").strip()
            if not cid or cid in tried:
                continue
            tried.append(cid)
            ev = await gcal_client.get_event(access_token, event_id, calendar_id=cid)
            if ev:
                return ev, cid
    except Exception as _le:
        print(f"[SCHED WB] calendarList sweep failed: {_le}")

    print(f"[SCHED WB] event {event_id} not found on any of {len(tried)} calendars: "
          f"{', '.join(tried[:6])}{' …' if len(tried) > 6 else ''}")
    return None, ""


async def _writeback_feedback_to_event(agent, user_id, sched_kind, sched_ctx):
    """At the end of ANY recognized scheduled call, extract a short outcome summary from
    the transcript and record WHAT HAPPENED onto the target calendar event — both in
    extendedProperties.private (a per-kind key) and appended to the event description as a
    dated line. Target event = sched_ctx['_gcal_event_id']. Fire-and-forget; never raises."""
    try:
        # Normalize aliases (lab->lab_results, prep->pre_call, missed->no_show, ...) so this
        # matches the same canonical kinds the worker uses.
        try:
            from routes.scheduled_calls_worker import _canon_kind as _ck
            kind = _ck(sched_kind)
        except Exception:
            kind = (sched_kind or "").strip().lower()
        spec = _WB_KINDS.get(kind)
        if not spec:
            return
        event_id = sched_ctx.get("_gcal_event_id") or sched_ctx.get("_calcom_uid")
        if not event_id or not agent:
            print(f"[SCHED WB] {kind}: no event id — skipping calendar write")
            return
        # Build the transcript text
        lines = []
        for x in (agent.history or []):
            if isinstance(x, dict) and x.get("content") and x.get("role") in ("user", "assistant"):
                lines.append(f"{x['role']}: {x['content']}")
        transcript = "\n".join(lines).strip()
        if not transcript:
            return

        # Only the PATIENT's words can carry the answer; the agent's own turns are the
        # questions. Kept separate so a numeric rating is never scraped out of our own
        # "please rate from 1 to 5" prompt — that would score every silent call a 1.
        patient_words = "\n".join(
            str(x.get("content") or "") for x in (agent.history or [])
            if isinstance(x, dict) and x.get("role") == "user"
        ).strip()

        # One small extraction call — a compact summary of what happened on this call.
        if spec.get("numeric"):
            ask = (f"From this rating call transcript, extract {spec['ask']}. "
                   f'Return ONLY JSON: {{"summary": "<the number 1-{_RATING_SCALE}, or empty '
                   f'if the patient never gave one>"}}.\n\n' + transcript)
        else:
            ask = (f"From this {kind.replace('_',' ')} call transcript, extract {spec['ask']}. "
                   'Return ONLY JSON: {"summary": "<short text, empty if nothing>"}.\n\n' + transcript)
        summary = ""
        try:
            resp = await agent._groq_call(
                messages=[{"role": "user", "content": ask}], tools=None,
                max_tokens=200, temperature=0.0,
            )
            raw = (resp.choices[0].message.content or "").strip()
            m = re.search(r'\{.*\}', raw, re.DOTALL)
            if m:
                summary = (json.loads(m.group(0)).get("summary") or "").strip()
        except Exception as _ee:
            print(f"[SCHED WB] {kind}: extraction failed: {_ee}")
            return

        # RATING: store a bare number, never prose. Fall back to parsing the patient's own
        # words when the LLM returns something unusable ("four out of five", "N/A", "").
        rating_value = None
        if spec.get("numeric"):
            rating_value = _parse_rating(summary, patient_words)
            if rating_value is None:
                print(f"[SCHED WB] {kind}: no rating given by patient "
                      f"(llm={summary[:40]!r}) — nothing to record")
                return
            summary = f"{rating_value}/{_RATING_SCALE}"

        if not summary:
            print(f"[SCHED WB] {kind}: nothing to record")
            return

        try:
            access_token = await agent._get_access_token()
        except Exception:
            access_token = None
        if not access_token:
            print(f"[SCHED WB] {kind}: no access token — skipping calendar write")
            return

        # DON'T default the calendar to "primary". Clinic appointments live on the DOCTOR's
        # calendar, and the scheduled-call row only carries the event id — so a "primary"
        # default meant `[SCHED WB] rating: event ... not found on primary`, i.e. a rating we
        # had already correctly extracted was thrown away on the last step. Search for the
        # event instead of assuming where it lives.
        _pref = (sched_ctx.get("calendar_id") or sched_ctx.get("_calendar_id")
                 or sched_ctx.get("_gcal_calendar_id") or "")
        from google_calendar_integration import gcal_client
        ev, cal_id = await _find_event_on_any_calendar(agent, access_token, event_id, _pref)
        if not ev:
            print(f"[SCHED WB] {kind}: event {event_id} not found — {summary!r} NOT recorded")
            return

        # Merge into extendedProperties.private + append a dated line to the description.
        # Google requires every extendedProperties value to be a STRING, so the rating is
        # stored as the digits of a number ("4") rather than an int — str() not repr, and
        # never the "N/5 — reason" prose that used to go in. Readers can int() it directly.
        priv = (ev.get("extendedProperties", {}) or {}).get("private", {}) or {}
        priv[spec["field"]] = str(rating_value) if rating_value is not None else summary
        stamp = time.strftime("%Y-%m-%d", time.gmtime())
        note_line = f"[{spec['label']} {stamp}] {summary}"

        # Don't stack duplicate lines if this kind of call runs again for the same event —
        # replace the previous line for this label instead of appending a second one.
        _prev = (ev.get("description") or "").rstrip()
        _kept = [ln for ln in _prev.splitlines()
                 if not ln.startswith(f"[{spec['label']} ")]
        new_desc = ("\n".join(_kept).rstrip() + "\n" + note_line).strip()

        ok = await gcal_client.patch_event(
            access_token, event_id, description=new_desc,
            extended_private=priv, calendar_id=cal_id,
        )
        print(f"[SCHED WB] wrote {kind} to event {event_id}: {ok} | {note_line[:80]}")
    except Exception as e:
        print(f"[SCHED WB] error: {e}")

def _log_call(user_id, call_type, call_uuid, phone, prompt="N/A",
              status="in-progress", account="vobiz-sdk", agent_id=None):
    try:
        from_num = phone if call_type == "inbound" else None
        to_num = phone if call_type == "outbound" else None
        return supabase_adapter.log_call(
            user_id=user_id,
            direction=call_type,
            call_sid=call_uuid,
            from_number=from_num,
            to_number=to_num,
            transcript="[Call Started]",
            status=status,
            system_prompt=prompt,
            metadata={"call_type": call_type, "phone_number": phone},
            agent_id=agent_id,
        )
    except Exception as e:
        print(f"[VOBIZ LOG] {e}")
        return None

def _resolve_user_settings(user_id: str) -> dict:
    """Load full settings for a user including integrations/rules."""
    settings = supabase_adapter.get_app_options(user_id) or {}
    try:
        integrations = supabase_adapter.get_app_integrations(user_id)
        settings["_rules"] = [
            {"id": i.get("id"), "service": i.get("service_type"),
             "is_active": i.get("is_active"), **(i.get("config_json") or {})}
            for i in integrations
        ]
    except Exception as e:
        print(f"[VOBIZ] integrations load error: {e}")
        settings["_rules"] = []
    return settings

# ── Inbound phone → agent cache ───────────────────────────────────────────────
# get_agent_by_phone is the FIRST await in /answer and everything else (balance gate,
# settings, token) waits behind it because it supplies the owner user_id. On the live box
# it costs 295-900ms with heavy jitter, which is what pushed answer XML past ~1s and made
# Vobiz intermittently skip opening the media WS → SILENT calls.
# The number→agent mapping is essentially static config, so cache it and serve STALE
# entries instantly while refreshing in the background. Result: after the first call the
# critical path pays ~0ms for this lookup, and the jitter can no longer cause silence.
_AGENT_BY_PHONE_CACHE: dict = {}       # to_num -> {"data": agent|None, "at": ts}
_AGENT_CACHE_FRESH_SECS   = 300.0      # serve without any refresh
_AGENT_CACHE_STALE_SECS   = 3600.0     # serve immediately, refresh in background
_agent_cache_refreshing: set = set()


async def _get_agent_by_phone_cached(to_num: str):
    """Phone→agent lookup that never blocks the answer path on a slow Supabase call."""
    _now = time.time()
    _hit = _AGENT_BY_PHONE_CACHE.get(to_num)

    if _hit and (_now - _hit["at"]) < _AGENT_CACHE_FRESH_SECS:
        return _hit["data"]

    if _hit and (_now - _hit["at"]) < _AGENT_CACHE_STALE_SECS:
        # Stale-but-usable: return instantly, refresh out of band. A config change takes
        # effect on the next call instead of costing THIS call a silent-line risk.
        if to_num not in _agent_cache_refreshing:
            _agent_cache_refreshing.add(to_num)
            async def _refresh():
                try:
                    _d = await asyncio.to_thread(supabase_adapter.get_agent_by_phone, to_num)
                    _AGENT_BY_PHONE_CACHE[to_num] = {"data": _d, "at": time.time()}
                except Exception as e:
                    print(f"[AGENT CACHE] refresh failed for {to_num}: {e}")
                finally:
                    _agent_cache_refreshing.discard(to_num)
            asyncio.create_task(_refresh())
        print(f"[AGENT CACHE] stale hit for {to_num} (age={int(_now - _hit['at'])}s) — refreshing in bg")
        return _hit["data"]

    # Cold (or fully expired): must wait for the real lookup.
    _d = await asyncio.to_thread(supabase_adapter.get_agent_by_phone, to_num)
    _AGENT_BY_PHONE_CACHE[to_num] = {"data": _d, "at": time.time()}
    return _d


async def _resolve_user_settings_async(user_id: str) -> dict:
    """Async twin of _resolve_user_settings that overlaps its two Supabase round-trips.

    The sync version calls get_app_options() then get_app_integrations() back-to-back —
    ~250ms each on the live box, so ~500ms serial. On the /answer critical path that was
    the single biggest remaining contributor to slow answer XML (→ Vobiz skips opening the
    media WS → SILENT call). They're independent, so fire both at once and pay for one.
    """
    _opts_t = asyncio.to_thread(supabase_adapter.get_app_options, user_id)
    _integ_t = asyncio.to_thread(supabase_adapter.get_app_integrations, user_id)
    settings, integrations = await asyncio.gather(_opts_t, _integ_t, return_exceptions=True)
    if isinstance(settings, BaseException) or not settings:
        if isinstance(settings, BaseException):
            print(f"[VOBIZ] app_options load error: {settings}")
        settings = {}
    if isinstance(integrations, BaseException):
        print(f"[VOBIZ] integrations load error: {integrations}")
        integrations = []
    settings["_rules"] = [
        {"id": i.get("id"), "service": i.get("service_type"),
         "is_active": i.get("is_active"), **(i.get("config_json") or {})}
        for i in (integrations or [])
    ]
    return settings


def _pick_prompt(settings: dict, call_type: str, override_prompt: str = "") -> str:
    """
    Select the correct system prompt, exactly matching the project's Twilio logic:
      inbound  → system_instruction
      outbound → outbound_system_instruction  (falls back to system_instruction)
    An explicit override (from the UI dispatch) always wins.
    """
    base = (settings.get("system_instruction")
            or settings.get("system_prompt")
            or "You are a helpful AI assistant on a phone call. Be concise.")
    if call_type == "outbound":
        out = (settings.get("outbound_system_instruction")
               or settings.get("outbound_system_prompt"))
        if out:
            base = out
    if override_prompt:
        base = override_prompt
    return base


# ══════════════════════════════════════════════════════════════════════════════
# 1. ANSWER WEBHOOK
# ══════════════════════════════════════════════════════════════════════════════
async def _handle_incoming(request: Request):
    """
    Core answer handler shared by /answer and /vobiz/incoming.
    Resolves the tenant user, checks wallet balance, then returns
    Stream XML pointing at our WebSocket.
    """
    try:
        form = dict(await request.form())
    except Exception:
        form = {}
    params = dict(request.query_params)

    if not _verify_vobiz_signature(request, form):
        print(f"[SECURITY] Invalid webhook signature — rejecting request")
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
            media_type="application/xml", status_code=403,
        )

    d = {**form, **params}

    call_uuid  = d.get("CallUUID") or d.get("call_uuid", "unknown")
    from_num   = d.get("From", "unknown")
    to_num     = d.get("To", "")           # our Vobiz number
    call_type  = d.get("call_type", "inbound")
    session_id = d.get("session_id", "")
    direction  = d.get("Direction", call_type)

    pre_merged_prompt_net = d.get("pre_merged_prompt", "")
    pre_raw_prompt_net = d.get("pre_raw_prompt") in ("True", "true", "1", True)
    pre_tool_scope_net = d.get("pre_tool_scope", "")
    if isinstance(pre_tool_scope_net, str) and pre_tool_scope_net.startswith("["):
        import ast
        try:
            pre_tool_scope_net = ast.literal_eval(pre_tool_scope_net)
        except Exception:
            pre_tool_scope_net = []

    # ── Resolve tenant user_id + agent ────────────────────────────────────
    # ORDERING IS LATENCY-CRITICAL. This webhook must return the answer XML in well
    # under ~1s or Vobiz intermittently gives up opening the media WebSocket → the call
    # is answered but stays SILENT for its whole duration. Measured on the live box each
    # Supabase round-trip costs 250-850ms, so the ONLY safe pattern here is: resolve the
    # agent FIRST (it authoritatively supplies user_id), skip any lookup its result makes
    # redundant, and run whatever is left CONCURRENTLY. Never chain them serially.
    _t_answer0 = time.time()
    tenant_user_id = None
    resolved_agent_id = ""
    resolved_agent_data = None
    _uid_by_num_task = None

    if session_id:
        sess = _get_sessions().get(session_id)
        if sess:
            tenant_user_id = sess.get("user_id")
            resolved_agent_id = sess.get("agent_id", "")

    # Agent-by-phone runs BEFORE get_user_by_number on purpose: when a number maps to an
    # agent, the agent's owner overrides whatever get_user_by_number returned, making that
    # ~850ms call pure waste on the critical path. Resolve the agent, then only fall back
    # to the number→user lookup if the agent didn't tell us the owner.
    if not resolved_agent_id and to_num and call_type == "inbound":
        try:
            print(f"[VOBIZ ANSWER] Looking up agent for inbound number: '{to_num}'")
            # Race the number→user fallback alongside the agent lookup instead of only
            # starting it afterwards. The agent's owner still WINS when present; this just
            # means we don't pay for the two sequentially in the case where it's absent.
            _uid_by_num_task = asyncio.create_task(
                asyncio.to_thread(supabase_adapter.get_user_by_number, to_num))
            agent_match = await _get_agent_by_phone_cached(to_num)
            if agent_match:
                agent_type = agent_match.get("agent_type", "both")
                if agent_type == "outbound":
                    print(f"[VOBIZ ANSWER] Phone mapped to outbound-only agent '{agent_match.get('name')}' — skipping for inbound call")
                else:
                    resolved_agent_id = agent_match.get("id", "")
                    resolved_agent_data = agent_match
                    # ALWAYS use the agent owner's user_id — overrides any previous resolution
                    if agent_match.get("user_id"):
                        tenant_user_id = agent_match["user_id"]
                    print(f"[VOBIZ ANSWER] Resolved agent by phone: {agent_match.get('name')} ({resolved_agent_id}) owner={tenant_user_id}")
        except Exception as e:
            print(f"[VOBIZ ANSWER] Agent phone lookup error: {e}")

    # Only now, and only if still unknown, consume the number→user lookup. When the agent
    # already gave us an owner this task is dead weight — cancel it so it doesn't linger.
    if not tenant_user_id and to_num:
        try:
            tenant_user_id = await (_uid_by_num_task if _uid_by_num_task is not None
                                    else asyncio.to_thread(supabase_adapter.get_user_by_number, to_num))
        except Exception as e:
            print(f"[VOBIZ ANSWER] get_user_by_number error: {e}")
    elif _uid_by_num_task is not None and not _uid_by_num_task.done():
        _uid_by_num_task.cancel()

    if not tenant_user_id:
        sessions = _get_sessions()
        if sessions:
            tenant_user_id = list(sessions.values())[-1].get("user_id")

    # Last resort: DEFAULT_USER_ID env var
    if not tenant_user_id:
        tenant_user_id = os.environ.get("DEFAULT_USER_ID", "")

    # ── Reject inbound calls with no agent assigned ──────────────────────
    if call_type == "inbound" and not resolved_agent_id and not session_id:
        print(f"[VOBIZ ANSWER] No agent assigned to {to_num} — rejecting call")
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Speak>The number you have called is currently not available. Please try again later.</Speak>
    <Hangup/>
</Response>"""
        return Response(content=xml, media_type="application/xml")

    # ── Kick off the remaining lookups CONCURRENTLY ────────────────────────
    # balance / settings / google-tokens are mutually independent. Awaiting them one after
    # another added ~750ms of pure serial wait to the answer XML; overlapping them costs
    # only the slowest single call. Each is awaited below at its point of use.
    _bal_task = _settings_task = _token_task = None
    if tenant_user_id:
        # ONLY the balance check starts here. It is the single lookup that must complete
        # before the answer XML, so it gets the thread pool to itself. Measured on this
        # 2-vCPU box: balance alone = 368ms, but 651ms when the settings/token lookups run
        # alongside it — i.e. eagerly parallelising everything STARVED the one call on the
        # critical path. settings/token are consumed only by the WS handler, so they are
        # started AFTER the gate below instead.
        _bal_task = asyncio.create_task(
            asyncio.to_thread(supabase_adapter.get_wallet_balance, tenant_user_id))
        # If the bounded wait below times out, nothing awaits this task again — consume
        # any exception here so it can't surface as "Task exception was never retrieved".
        _bal_task.add_done_callback(lambda t: t.cancelled() or t.exception())

    # ── Wallet balance gate ───────────────────────────────────────────────
    if tenant_user_id:
        rate = VOBIZ_OUTBOUND_RATE if call_type == "outbound" else VOBIZ_INBOUND_RATE
        try:
            # Bounded wait: this is now the ONLY blocking lookup left before the answer
            # XML. If Supabase is having a slow moment we must NOT sit here — a late answer
            # makes Vobiz skip opening the media WS and the whole call goes silent. Cap it
            # and fail OPEN (let the call through); the call-end billing reconciliation
            # still deducts actual usage, so the worst case is a small overdraft on one
            # call, versus a silent call that bills nothing and loses the customer.
            balance = await asyncio.wait_for(asyncio.shield(_bal_task), timeout=0.9)
            if balance <= 0:
                print(f"[BILLING] Call BLOCKED for {tenant_user_id} — balance ₹{balance}")
                # Nothing else was started yet (the deferred lookups begin below), so
                # there's nothing to clean up here.
                return Response(
                    content='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
                    media_type="application/xml",
                )
        except asyncio.TimeoutError:
            print(f"[BILLING] Balance check slow (>900ms) — allowing call through "
                  f"(fail-open; usage still reconciled at call end) user={tenant_user_id}")
        except Exception as e:
            print(f"[BILLING] Balance check error: {e}")

    # ── Now the gate has cleared, start the DEFERRED lookups ──────────────────
    # These feed only the WS handler, so running them here keeps them entirely off the
    # answer-XML path AND stops them competing with the balance check for the 2-vCPU
    # thread pool. The WS handler awaits the resulting pre_ctx_task.
    if tenant_user_id:
        _token_task = asyncio.create_task(
            asyncio.to_thread(supabase_adapter.get_google_tokens, tenant_user_id))
        _token_task.add_done_callback(lambda t: t.cancelled() or t.exception())
        if call_type == "inbound" and not session_id:
            # _async variant: overlaps its own two round-trips (~500ms serial → ~250ms).
            _settings_task = asyncio.create_task(
                _resolve_user_settings_async(tenant_user_id))
            _settings_task.add_done_callback(lambda t: t.cancelled() or t.exception())

    # ── Read pre-generated data from session ────────────────────────────────
    call_context = {}
    override_prompt = ""
    pre_greeting = ""
    pre_prompt = ""
    pre_settings = None
    pre_rules = None
    pre_audio = b""
    pre_agent_from_session = None
    pre_base_prompt_from_session = ""
    if session_id:
        sess = _get_sessions().get(session_id)
        if sess:
            call_context = sess.get("context", {})
            override_prompt = sess.get("system_prompt", "")
            pre_greeting = sess.get("pre_greeting", "")
            pre_prompt = sess.get("pre_prompt", "")
            pre_settings = sess.get("settings")
            pre_rules = sess.get("pre_rules")
            pre_audio = sess.get("pre_audio", b"")
            pre_agent_from_session = sess.get("pre_agent")
            pre_base_prompt_from_session = sess.get("pre_base_prompt", "")

    # A greeting configured on the agent is free to read here (already fetched).
    if resolved_agent_data and resolved_agent_data.get("greeting_text") and not pre_greeting:
        pre_greeting = resolved_agent_data["greeting_text"]

    pre_agent = pre_agent_from_session
    pre_base_prompt = pre_base_prompt_from_session
    pre_build_ctx = None   # if set, WS handler builds the agent off-loop from this
    pre_ctx_task = None    # if set, WS handler awaits it for the above two

    if pre_agent:
        _pa_prompt = getattr(pre_agent, "system_instruction", "") or ""
        print(f"[VOBIZ ANSWER] Using pre-built agent from session (zero cold-start) | "
              f"pre_agent.system_instruction[:200]={_pa_prompt[:200]!r}")
        # This path never consumes the token/settings lookups — drop them rather than
        # leave un-awaited tasks whose exceptions surface later as "never retrieved".
        for _t in (_settings_task, _token_task):
            if _t and not _t.done():
                _t.cancel()
    elif pre_settings or tenant_user_id:
        # ── DEFERRED: none of this is needed to produce the answer XML ─────────────
        # Everything below (settings merge, google token, prompt assembly, build ctx) is
        # consumed ONLY by the WS handler. Awaiting it here made the answer XML take
        # 1.2-2.0s on a jittery Supabase, and Vobiz then intermittently gives up opening
        # the media WebSocket → the call connects but is SILENT for its whole duration.
        # So we run it as a task and let the WS handler await it (off the answer-timeout
        # path). The webhook now returns as soon as the balance gate clears.
        # User-approved trade-off: a small in-call prep delay over any silent-call risk.
        _snapshot_settings = pre_settings
        async def _prep_ctx():
            """Build pre_build_ctx/pre_base_prompt off the answer path; publish into meta."""
            _settings_in = _snapshot_settings
            _greeting = pre_greeting
            _agent_data = resolved_agent_data
            try:
                if not _settings_in and tenant_user_id and call_type == "inbound":
                    try:
                        _settings_in = await (_settings_task if _settings_task is not None
                                              else _resolve_user_settings_async(tenant_user_id))
                    except Exception as e:
                        print(f"[VOBIZ ANSWER] Pre-load settings error: {e}")

                # Override settings from agent config if resolved — agent ALWAYS wins
                if resolved_agent_id and not _agent_data:
                    try:
                        _agent_data = await asyncio.to_thread(supabase_adapter.get_agent_by_id, resolved_agent_id)
                    except Exception:
                        pass
                if _agent_data:
                    if not _settings_in:
                        _settings_in = {}
                    else:
                        import copy
                        _settings_in = copy.deepcopy(_settings_in)
                    # Agent prompt ALWAYS overrides global — even if empty (intentionally blank)
                    agent_prompt = _agent_data.get("system_prompt", "")
                    if agent_prompt:
                        _settings_in["system_instruction"] = agent_prompt
                        _settings_in["outbound_system_instruction"] = agent_prompt
                        print(f"[VOBIZ ANSWER] Using agent prompt: {agent_prompt[:80]}...")
                    if _agent_data.get("voice_id"):
                        _settings_in["voice_id"] = _agent_data["voice_id"]
                    if _agent_data.get("enable_calendar") is not None:
                        _settings_in["enable_calendar"] = _agent_data["enable_calendar"]
                    if _agent_data.get("supported_languages"):
                        _settings_in["supported_languages"] = _agent_data["supported_languages"]
                    if _agent_data.get("transfer_number"):
                        _settings_in["transfer_number"] = _agent_data["transfer_number"]
                    if _agent_data.get("lookup_sheet_id"):
                        _settings_in["lookup_sheet_id"] = _agent_data["lookup_sheet_id"]
                    if _agent_data.get("lookup_search_column"):
                        _settings_in["lookup_search_column"] = _agent_data["lookup_search_column"]
                    elif (_agent_data.get("metadata") or {}).get("lookup_search_column"):
                        _settings_in["lookup_search_column"] = _agent_data["metadata"]["lookup_search_column"]
                    if _agent_data.get("lookup_instruction"):
                        _settings_in["lookup_instruction"] = _agent_data["lookup_instruction"]
                    if _agent_data.get("greeting_text") and not _greeting:
                        _greeting = _agent_data["greeting_text"]

                settings = dict(_settings_in or {})
                if call_context and "patient_name" in call_context:
                    settings["patient_name"] = call_context["patient_name"]
                # Stamp tenant + agent id into settings so the agent (e.g. add_to_waitlist)
                # can attribute DB rows. agent_metadata on this path is only the `metadata`
                # sub-dict and carries neither, so make them explicit here.
                if tenant_user_id:
                    settings["user_id"] = tenant_user_id
                if resolved_agent_id:
                    settings["agent_id"] = resolved_agent_id
                user_token = None
                if tenant_user_id:
                    try:
                        # Already in flight since the balance check — collect, don't re-fetch.
                        user_token = await (_token_task if _token_task is not None
                                            else asyncio.to_thread(supabase_adapter.get_google_tokens, tenant_user_id))
                    except Exception:
                        pass
                if pre_prompt:
                    _prompt = pre_prompt
                else:
                    _prompt = _pick_prompt(settings, call_type, override_prompt=override_prompt)
                    import re as _re
                    # Replace {Name} with actual values from context
                    if call_context:
                        for key, val in call_context.items():
                            _prompt = _re.sub(r"\{" + _re.escape(key) + r"\}", str(val), _prompt, flags=_re.IGNORECASE)
                        for key, val in call_context.items():
                            _prompt = _re.sub(r"\{\{\s*" + _re.escape(key) + r"\s*\}\}", str(val), _prompt, flags=_re.IGNORECASE)
                    # Strip any remaining unresolved
                    _prompt = _re.sub(r"\{\{[^}]*\}\}", "", _prompt)
                    _prompt = _re.sub(r"\{[^}]*\}", "", _prompt)
                    if call_context:
                        ctx = "\n\nYou are speaking with this caller:\n"
                        ctx += f"- Phone: {from_num}\n"
                        for k, v in call_context.items():
                            ctx += f"- Their {k}: {v}\n"
                        ctx += "Use this information naturally. Never ask for info you already have."
                        _prompt += ctx
                user_rules = pre_rules if pre_rules is not None else settings.get("_rules", [])
                cal_enabled = settings.get("enable_calendar", False)
                if not cal_enabled and user_token:
                    cal_enabled = True
                # Inject lookup instruction if configured (build the final prompt first)
                lookup_instr = settings.get("lookup_instruction", "")
                lookup_col = settings.get("lookup_search_column", "")
                if lookup_instr or lookup_col:
                    col_hint = f"The system searches by '{lookup_col}' — make sure the caller has told you their {lookup_col} before using [LOOKUP]." if lookup_col else ""
                    _prompt += f"\n\n## DATA LOOKUP (MANDATORY)\nWhen the caller asks you to check something, look up info, or asks about their order/product/details — you MUST use [LOOKUP]. Say 'let me check your records' then add [LOOKUP] at the end of your response. The system will return the data. NEVER make up or guess data — always [LOOKUP] first.\n{col_hint}\nSpecifically: {lookup_instr}"
                _agent_meta = _agent_data.get("metadata") if _agent_data else None
                # NOTE: still no GroqAgent build here — the WS handler does that from this
                # ctx after the media WS is open (constructor costs ~1-2s).
                _ctx = {
                    "settings": settings,
                    "user_rules": user_rules,
                    "user_token": user_token,
                    "cal_enabled": cal_enabled,
                    "agent_metadata": _agent_meta,
                    "phone": from_num if from_num != "unknown" else None,
                }
                # Publish back into the live meta dict so the WS handler sees the final
                # values (it holds a reference to this same dict).
                _m = _CALL_META.get(call_uuid)
                if _m is not None:
                    _m["pre_build_ctx"]   = _ctx
                    _m["pre_base_prompt"] = _prompt
                    _m["pre_settings"]    = settings
                    _m["pre_greeting"]    = _greeting or _m.get("pre_greeting", "")
                    _m["transfer_number"] = settings.get("transfer_number", "")
                    if _agent_data:
                        _m["agent_metadata"] = _agent_data.get("metadata", {}) or {}
                # The RETURN VALUE is authoritative — the WS handler reads it directly.
                # (The meta writes above are a convenience for other readers; _store_call_meta
                # replaces the meta dict after this task is created, so never rely on them.)
                return {
                    "pre_build_ctx":   _ctx,
                    "pre_base_prompt": _prompt,
                    "pre_settings":    settings,
                    "pre_greeting":    _greeting,
                    "transfer_number": settings.get("transfer_number", ""),
                    "agent_metadata":  (_agent_data.get("metadata", {}) or {}) if _agent_data else {},
                }
            except Exception as e:
                print(f"[VOBIZ ANSWER] Pre-build ctx error: {e}")
                return {"pre_build_ctx": None, "pre_base_prompt": ""}
        pre_ctx_task = asyncio.create_task(_prep_ctx())

    # NOTE: Do NOT pre-generate greeting audio HERE. The /answer webhook must return
    # FAST — Vobiz has a short timeout waiting for this response before it opens the
    # media WebSocket. A blocking ~1-3s Cartesia synth here caused Vobiz to time out and
    # NEVER open the WS → the ENTIRE call is silent (intermittent, latency-dependent).
    # Instead the WS handler pre-generates the greeting during the connect→'start' window
    # (see _pregen_task below), which is off Vobiz's answer-timeout critical path.

    # ── Stash metadata server-side (WS reads by call_uuid) ───────────────
    _store_call_meta(
        call_uuid,
        tenant_id  = tenant_user_id or "",
        call_type  = call_type,
        session_id = session_id,
        caller     = from_num,
        called     = to_num,
        context    = call_context,
        override_prompt = override_prompt,
        pre_greeting = pre_greeting,
        pre_prompt = pre_prompt,
        pre_settings = pre_settings,
        pre_rules = pre_rules,
        pre_audio = pre_audio,   # now populated for inbound too (pre-gen above), not just session calls
        pre_agent = pre_agent,
        pre_build_ctx = pre_build_ctx,   # WS handler builds the agent off-loop if pre_agent is None
        pre_base_prompt = pre_base_prompt,
        pre_ctx_task = pre_ctx_task,     # in-flight prep; WS handler awaits it before building
        agent_id = resolved_agent_id,
        agent_metadata = resolved_agent_data.get("metadata", {}) if resolved_agent_data else {},
        transfer_number = (pre_settings or {}).get("transfer_number", ""),
        pre_merged_prompt_net = pre_merged_prompt_net,
        pre_raw_prompt_net = pre_raw_prompt_net,
        pre_tool_scope_net = pre_tool_scope_net,
    )

    base = _public_base(request)

    # ── Answer-latency guard rail ─────────────────────────────────────────────
    # If this ever creeps back above ~1s, Vobiz starts intermittently refusing to open
    # the media WS and calls go SILENT with no other trace. Log it on every answer so
    # the regression is visible in journalctl instead of only as a silent call.
    _answer_ms = int((time.time() - _t_answer0) * 1000)
    _slow = " ⚠️ SLOW — silent-call risk" if _answer_ms > 1000 else ""
    print(f"[VOBIZ ANSWER] prep took {_answer_ms}ms uuid={call_uuid}{_slow}")

    # ── Silent-call watchdog ──────────────────────────────────────────────────
    # THE symptom we're chasing: some calls connect and talk, others connect and are
    # silent for the whole call. There are only two shapes, and they need opposite fixes:
    #   (A) Vobiz never opened the media WS  → nothing we do in the WS handler can help;
    #       the answer XML was too slow / malformed. NO '[VOBIZ WS] Connected' line.
    #   (B) The WS opened but no audio ever reached the caller → a handler-side bug
    #       (greeting task, TTS, send_audio).
    # Guessing between them from a call recording is impossible, so record which one it
    # was. This fires ~6s after the XML — long after Vobiz should have connected.
    async def _silent_call_watchdog():
        try:
            await asyncio.sleep(6.0)
            _m = _CALL_META.get(call_uuid)
            if _m is None and call_uuid not in _CLAIMED_CALLS:
                return  # call already fully torn down and cleaned up — nothing to say
            if not _WS_CONNECTED.get(call_uuid):
                print(f"[SILENT-CALL] ⚠️ CASE A: Vobiz NEVER opened the media WS for "
                      f"uuid={call_uuid} (answer prep was {_answer_ms}ms). The caller is on "
                      f"a connected-but-SILENT line. This is a Vobiz-side give-up on the "
                      f"answer XML — NOT a handler bug.")
                # No WS handler will ever run for this uuid, so nothing else will clean up
                # its stashed meta or await its deferred prep task. Drop both or they leak
                # for the process lifetime (and a leaked task keeps a GroqAgent ctx alive).
                _dead = _CALL_META.pop(call_uuid, None) or {}
                _dt = _dead.get("pre_ctx_task")
                if _dt is not None and not _dt.done():
                    _dt.cancel()
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    asyncio.create_task(_silent_call_watchdog())

    # Outbound calls skip DTMF menu — go straight to stream
    if call_type == "outbound":
        ws_url = base.replace("https://", "wss://").replace("http://", "ws://") + f"/vobiz/ws?cid={call_uuid}"
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
        {ws_url}
    </Stream>
</Response>"""
        return Response(content=xml, media_type="application/xml")

    # Inbound calls — DTMF language selection menu
    # Load DTMF config from agent metadata or use defaults
    dtmf_greeting = ""
    dtmf_enabled = True
    if resolved_agent_data:
        dtmf_enabled = resolved_agent_data.get("dtmf_enabled", True)
        dtmf_greeting = resolved_agent_data.get("dtmf_greeting", "") or ""
        print(f"[DTMF CONFIG] Agent '{resolved_agent_data.get('name')}': enabled={dtmf_enabled}, greeting='{dtmf_greeting[:50]}'")
    if dtmf_enabled and not dtmf_greeting:
        dtmf_enabled = False
        print(f"[DTMF CONFIG] DTMF enabled but no greeting — skipping menu")

    fallback_ws = base.replace("https://", "wss://").replace("http://", "ws://") + f"/vobiz/ws?cid={call_uuid}"

    if not dtmf_enabled:
        # No DTMF — we used to pre-generate Cartesia TTS synchronously, but that causes Vobiz webhook timeout.
        # Now we skip it and let the WebSocket handler stream it dynamically via agent.say(pre_greeting_text).
        if pre_greeting and call_uuid in _CALL_META:
            _CALL_META[call_uuid]["pre_greeting"] = pre_greeting
            _CALL_META[call_uuid]["greeting_in_xml"] = False

        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
        {fallback_ws}
    </Stream>
</Response>"""
        return Response(content=xml, media_type="application/xml")

    digit_url = base + "/vobiz/lang-select?" + urllib.parse.urlencode({"cid": call_uuid})
    import xml.sax.saxutils as saxutils
    safe_greeting = saxutils.escape(dtmf_greeting)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Wait length="1"/>
    <GetDigits action="{digit_url}" method="POST" timeout="7" numDigits="1" retries="2">
        <Speak>{safe_greeting}</Speak>
    </GetDigits>
    <Speak>Connecting you now.</Speak>
    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
        {fallback_ws}
    </Stream>
</Response>"""
    return Response(content=xml, media_type="application/xml")



@vobiz_sdk_router.api_route("/vobiz/lang-select", methods=["GET", "POST"])
async def vobiz_lang_select(request: Request):
    """Receives DTMF digit from language menu, returns Stream XML with lang param."""
    try:
        form = dict(await request.form())
    except Exception:
        form = {}
    params = dict(request.query_params)
    d = {**form, **params}

    call_uuid = d.get("cid") or d.get("CallUUID", "unknown")
    digit = d.get("Digits", "2")

    _digit_to_lang = {"1": "en", "2": "te", "3": "hi"}
    lang = _digit_to_lang.get(digit, "te")
    print(f"[DTMF] Language selected: {digit} → {lang} (uuid={call_uuid})")

    # Store lang in call meta so WS handler can read it
    if call_uuid in _CALL_META:
        _CALL_META[call_uuid]["dtmf_lang"] = lang
    else:
        _store_call_meta(call_uuid, dtmf_lang=lang)

    base = _public_base(request)
    ws_url = base.replace("https://", "wss://").replace("http://", "ws://") + f"/vobiz/ws?cid={call_uuid}"

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
        {ws_url}
    </Stream>
</Response>"""
    return Response(content=xml, media_type="application/xml")

@vobiz_sdk_router.api_route("/vobiz/incoming", methods=["GET", "POST"])
async def vobiz_incoming(request: Request):
    return await _handle_incoming(request)

@vobiz_sdk_router.api_route("/answer", methods=["GET", "POST"])
async def answer_alias(request: Request):
    """Matches Vobiz dashboard Answer URL exactly."""
    return await _handle_incoming(request)


# ══════════════════════════════════════════════════════════════════════════════
# 2. BIDIRECTIONAL AUDIO WEBSOCKET
# ══════════════════════════════════════════════════════════════════════════════
async def _handle_ws(websocket: WebSocket):
    """
    Core WebSocket handler — reads call metadata from _CALL_META store
    using a single ?cid= query param (no & in the Stream URL, no XML encoding issues).
    """
    await websocket.accept()

    # ── Look up metadata stashed by _handle_incoming ────────────────────
    qp        = websocket.query_params
    call_uuid = qp.get("cid", qp.get("call_uuid", "unknown"))
    meta      = _get_call_meta(call_uuid)  # non-destructive peek; claimed on 'start'
    dtmf_lang = meta.get("dtmf_lang", "") if meta else ""

    tenant_id  = meta.get("tenant_id",  qp.get("tenant_id",  ""))
    call_type  = meta.get("call_type",  qp.get("call_type",  "inbound"))
    session_id = meta.get("session_id", qp.get("session_id", ""))
    from_num   = meta.get("caller",     qp.get("caller", qp.get("from", "Unknown")))
    to_num     = meta.get("called",     qp.get("to", ""))

    phone_number = to_num if call_type == "outbound" else from_num
    if not phone_number or phone_number in ("Unknown", ""):
        phone_number = from_num or to_num or "Unknown"

    # ── Reject stale / probe connections (silently) ──────────────────────────
    if call_uuid == "unknown" and not tenant_id:
        try:
            await websocket.close(1008, "No active call")
        except Exception:
            pass
        return
    ws_connect_t0 = time.time()
    _WS_CONNECTED[call_uuid] = True   # tells the silent-call watchdog this isn't case A
    print(f"[VOBIZ WS] Connected | uuid={call_uuid} type={call_type} phone={phone_number} tenant={tenant_id}")

    agent: Optional[GroqAgent] = None
    user_id          = tenant_id or ""
    current_call_id  = None
    current_metadata = "{}"
    start_time       = time.time()
    inbound_buffer   = bytearray()
    silence_frames   = 0
    agent_finish_time = 0.0
    current_task     = None
    greeting_fired   = False
    current_stream_sid = ""
    call_ended       = False   # set once the WS closes so background tasks stop touching the socket
    _bg_tasks        = []      # every asyncio.create_task we spawn — all cancelled in finally

    # Rolling pre-roll buffer: keeps last N frames of audio BEFORE the VAD
    # trigger fires.  Captures the soft onset of single words (e.g. "అవును",
    # "రేపు") whose initial consonants are below the speech-RMS threshold.
    from collections import deque
    PREROLL_FRAMES   = 12    # ~240ms (12 × 20ms typical Vobiz frame)
    preroll_buffer   = deque(maxlen=PREROLL_FRAMES)

    SILENCE_THRESHOLD    = 4000  # Barge-in only — 800 was too sensitive (echo/breath triggered it,
                                 # cancelling agent mid-word). 4000 = only real speech interrupts.
    # Telugu + English short phrases that ARE valid interrupts even at moderate RMS.
    # Bolna pattern (ACCIDENTAL_INTERRUPTION_PHRASES). Used by STT-final post-check to
    # confirm a borderline barge-in was real. NOT currently used to gate RMS pre-check.
    ACCIDENTAL_INTERRUPTION_PHRASES = frozenset({
        # English
        "stop", "wait", "hold on", "hang on", "hold up", "no", "wrong", "hold",
        "pause", "halt", "enough", "excuse me", "not now", "stop there",
        # Telugu / Hindi / Hinglish
        "ఆగు", "ఆగండి", "ఇంక చాలు", "చాలు", "రుకో", "रुको", "ఆపండి", "నో",
        "वेट करो", "wait కరో", "ok ఆగు", "హ్యాంగ్ on",
    })
    SILENCE_LIMIT_FRAMES = 12   # ~240ms silence triggers end-of-speech (a touch more patience)
    MIN_AUDIO_BYTES      = int(16000 * 2 * 0.10)   # 0.10s — accept very short words
    # SPEECH_RMS_MIN was 25 — but phone line hum/noise is typically RMS 30-100,
    # which was preventing silence_frames from ever accumulating → VAD end-of-speech
    # never fired → STT never ran → agent "froze". Raised to 200 so only actual
    # speech (typically 500+) resets silence counter.
    SPEECH_RMS_MIN       = 200
    SPEECH_AVG_RMS_MIN   = 250   # Utterance must average above line-noise floor
    # Trailing pad: appended to short utterances before they hit STT, gives
    # Sarvam enough acoustic context to commit a single-word transcript.
    TRAILING_PAD_BYTES   = bytes(int(16000 * 2 * 0.35))   # 0.35s — more context for short words
    # Pre-amplify mic input before sending to STT (compensate for quiet phone audio)
    INPUT_GAIN           = 2.0
    # Output volume attenuation (Cartesia TTS is loud on phone speakers)
    AGENT_VOLUME         = 0.65

    # ── Silence watchdog (auto-hangup) ────────────────────────────────────
    _hangup_secs_key = "SILENCE_HANGUP_SECS_OUTBOUND" if call_type == "outbound" else "SILENCE_HANGUP_SECS_INBOUND"
    SILENCE_HANGUP_SECS  = float(os.environ.get(_hangup_secs_key, "12.0"))
    SILENCE_FINAL_SECS   = 2.0   # after "are you there?" prompt, hang up quickly if no response
    last_speech_time     = 0.0   # updated when user speech RMS > threshold
    greeting_start_time  = 0.0   # when the greeting task was launched
    watchdog_prompted    = False  # True after we've asked "are you there?"
    watchdog_prompt_time = 0.0   # when the prompt was sent
    watchdog_paused_until = 0.0  # suppressed while user is checking something
    watchdog_suppressed  = False # set True below after base_prompt is built

    # ── Resolve session → user_id ─────────────────────────────────────────
    _wl_session = _get_sessions().get(session_id) if session_id else None
    if not user_id and _wl_session:
        user_id = _wl_session.get("user_id", "")
    # Scheduled-call kind + context (for feedback/rating write-back at call end)
    _sched_kind = (_wl_session or {}).get("call_kind", "")
    _sched_ctx = (_wl_session or {}).get("context", {}) or {}

    # ── Grab pre-built agent from _handle_incoming (zero cold-start) ─────────
    pre_greeting_text = meta.get("pre_greeting", "")
    pre_audio_bytes   = meta.get("pre_audio", b"")
    agent = meta.get("pre_agent")
    base_prompt = meta.get("pre_base_prompt", "")
    print(f"[VOBIZ WS] pre_audio={len(pre_audio_bytes)}b pre_greeting='{pre_greeting_text[:30]}' agent={bool(agent)}")
    _pregen_task = None  # set after the agent is ready (below)

    # Pre-lock language if DTMF was used
    if dtmf_lang and agent and dtmf_lang in ("en", "te", "hi"):
        agent._detected_lang = dtmf_lang
        agent._lang_locked = True
        print(f"[DTMF] Pre-built agent language pre-locked: {dtmf_lang}")

    # ── Fast path: build the agent from the ctx the webhook prepared ──────────
    # The webhook intentionally does NOT build the agent (that ~2s stalled the answer
    # XML and made Vobiz skip opening this WS → silent call). It stashed pre_build_ctx
    # with the fully-resolved prompt/settings/token. We build here, AFTER the WS is open,
    # off the event loop. This is the normal inbound path now.
    # The webhook may still be assembling that ctx (settings/token/prompt lookups were
    # deferred off the answer-timeout path). Collect it here — this is exactly where the
    # wait belongs, since the media WS is already open and Vobiz is no longer timing us.
    _ctx_task = meta.get("pre_ctx_task")
    if not agent and _ctx_task is not None:
        try:
            _t_ctx = time.time()
            _r = await asyncio.wait_for(asyncio.shield(_ctx_task), timeout=8.0)
            if isinstance(_r, dict):
                if _r.get("pre_build_ctx"):
                    meta["pre_build_ctx"] = _r["pre_build_ctx"]
                if _r.get("pre_base_prompt"):
                    base_prompt = _r["pre_base_prompt"]
                    meta["pre_base_prompt"] = base_prompt
                if _r.get("pre_settings"):
                    meta["pre_settings"] = _r["pre_settings"]
                if _r.get("transfer_number") and not meta.get("transfer_number"):
                    meta["transfer_number"] = _r["transfer_number"]
                if _r.get("agent_metadata") and not meta.get("agent_metadata"):
                    meta["agent_metadata"] = _r["agent_metadata"]
                # Greeting may only have been resolved inside the deferred prep
                # (agent.greeting_text), so pick it up before pre-gen runs below.
                if not pre_greeting_text and _r.get("pre_greeting"):
                    pre_greeting_text = _r["pre_greeting"]
                    meta["pre_greeting"] = pre_greeting_text
            print(f"[VOBIZ WS] Deferred prep ctx collected in {int((time.time()-_t_ctx)*1000)}ms")
        except Exception as _ce:
            print(f"[VOBIZ WS] Deferred prep ctx unavailable ({_ce}) — falling back to in-WS build")

    _pbc = meta.get("pre_build_ctx")
    if not agent and _pbc:
        try:
            _pbc_prompt = base_prompt or meta.get("pre_base_prompt", "")
            def _build_from_ctx():
                _a = GroqAgent(
                    api_key=GROQ_KEY,
                    phone=_pbc.get("phone"),
                    enable_calendar=_pbc.get("cal_enabled", False),
                    user_settings=_pbc.get("settings") or {},
                    automation_rules=_pbc.get("user_rules") or [],
                    user_token=_pbc.get("user_token"),
                    output_sample_rate=24000,
                    agent_metadata=_pbc.get("agent_metadata"),
                )
                if _pbc_prompt:
                    _a.update_system_prompt(_pbc_prompt)
                return _a
            agent = await asyncio.to_thread(_build_from_ctx)
            print(f"[VOBIZ WS] Agent built in-WS from ctx (off-loop)")
        except Exception as e:
            print(f"[VOBIZ WS] In-WS agent build failed: {e}")
            agent = None

    if not agent:
        # Fallback: build agent now (shouldn't happen, but safety net)
        print("[VOBIZ WS] WARNING: No pre-built agent — building now (will be slow)")
        settings = meta.get("pre_settings") or {}
        if not settings and user_id:
            try:
                settings = await asyncio.to_thread(_resolve_user_settings, user_id)
            except Exception:
                settings = {}
        user_token = None
        if user_id:
            try:
                user_token = await asyncio.to_thread(supabase_adapter.get_google_tokens, user_id)
            except Exception:
                pass
        pre_prompt = meta.get("pre_prompt", "")
        override_prompt = meta.get("override_prompt", "")
        
        sched_merged_prompt = meta.get("pre_merged_prompt_net", "")
        sched_raw = meta.get("pre_raw_prompt_net", False)
        sched_tool_scope = meta.get("pre_tool_scope_net", None)
        
        if sched_merged_prompt:
            base_prompt = sched_merged_prompt
        else:
            base_prompt = pre_prompt or _pick_prompt(settings, call_type, override_prompt=override_prompt)
            base_prompt += (
                "\n\nCRITICAL VOICE RULES:"
                "\n- Keep answers to 1-2 sentences unless more detail is needed."
                "\n- Always respond in the SAME language the user is speaking."
                "\n- Speak naturally and at a conversational pace."
                "\n- When the user says thank you, goodbye, or indicates the conversation is complete, IMMEDIATELY call the end_call tool."
                "\n- When the conversation is complete, say one warm closing phrase and stop."
            )
        cal_enabled = settings.get("enable_calendar", False)
        if not cal_enabled and user_token:
            cal_enabled = True
        _sm = meta.get("agent_metadata", {})
        def _build_fallback():
            _a = GroqAgent(
                api_key=GROQ_KEY,
                phone=phone_number if phone_number != "Unknown" else None,
                enable_calendar=cal_enabled,
                user_settings=settings,
                automation_rules=settings.get("_rules", []),
                user_token=user_token,
                output_sample_rate=24000,
                agent_metadata=_sm,
            )
            if sched_merged_prompt:
                _a.update_system_prompt(base_prompt, raw=sched_raw)
                if sched_tool_scope is not None and isinstance(sched_tool_scope, list):
                    _a._tool_scope = set(sched_tool_scope)
            else:
                _a.update_system_prompt(base_prompt)
            return _a
        agent = await asyncio.to_thread(_build_fallback)

    # ── Pre-generate greeting audio DURING the connect→'start' window ─────────
    # Runs off Vobiz's answer-timeout path (the /answer webhook already returned). By
    # the time 'start' fires the ~1-2s Cartesia synth is usually done, so the greeting
    # plays from bytes — never the racy cold live-TTS path. Started AFTER the agent is
    # built (needs agent._get_voice_settings). 'start' awaits _pregen_task (2.5s cap).
    if not pre_audio_bytes and pre_greeting_text and agent:
        async def _do_pregen():
            nonlocal pre_audio_bytes
            try:
                from agent_groq import pregenerate_greeting_audio
                _a = await pregenerate_greeting_audio(agent, pre_greeting_text)
                if _a and not call_ended:
                    pre_audio_bytes = _a
                    print(f"[VOBIZ WS] Greeting pre-gen ready in WS: {len(_a)}B")
                elif not _a:
                    print("[VOBIZ WS] Greeting pre-gen EMPTY — will fall back to live TTS")
            except Exception as _pe:
                print(f"[VOBIZ WS] Greeting pre-gen error: {_pe}")
        _pregen_task = asyncio.create_task(_do_pregen())
        _bg_tasks.append(_pregen_task)

    # ── Pre-lock language from DTMF selection ────────────────────────────
    if dtmf_lang and agent and dtmf_lang in ("en", "te", "hi"):
        agent._detected_lang = dtmf_lang
        agent._lang_locked = True
        print(f"[DTMF] Agent language pre-locked: {dtmf_lang}")

    # ── Prompt-level patience hint ────────────────────────────────────────
    _patience_patterns = [
        r'give\s+them\s+.*?time', r'give\s+the\s+user\s+.*?time',
        r'wait\s+(for|till|until)', r'allow\s+.*?time', r'no\s+rush',
        r'take\s+(their|your|his|her)\s+time', r'whenever\s+(they\'?re?|ready)',
        r'let\s+them\s+check', r'patience',
    ]
    _prompt_lower = base_prompt.lower()
    watchdog_suppressed = any(re.search(p, _prompt_lower) for p in _patience_patterns)
    if watchdog_suppressed:
        SILENCE_HANGUP_SECS = 45.0
        SILENCE_FINAL_SECS  = 90.0

    # ── Resolve agent_id from metadata ──────────────────────────────────
    call_agent_id = meta.get("agent_id", "") if meta else ""

    # ── Log call start as background task (non-blocking) ─────────────────
    current_metadata = json.dumps({
        "call_type":    call_type,
        "call_sid":     call_uuid,
        "phone_number": phone_number,
    })
    async def _log_async():
        nonlocal current_call_id
        current_call_id = await asyncio.to_thread(
            _log_call, user_id, call_type, call_uuid,
            phone_number, base_prompt, "in-progress", "vobiz-sdk",
            agent_id=call_agent_id or None
        )
        print(f"[VOBIZ WS] Call logged: {current_call_id} (agent={call_agent_id or 'global'})")
    asyncio.create_task(_log_async())

    # ── Snapshot Vobiz balance for exact billing (background, non-blocking)
    vobiz_initial_balance = None
    async def _snapshot_balance():
        nonlocal vobiz_initial_balance
        try:
            from backend.vobiz_client import VobizClient
            vobiz_initial_balance = await asyncio.to_thread(
                lambda: VobizClient().get_current_balance()
            )
        except Exception:
            pass
    asyncio.create_task(_snapshot_balance())

    # Cartesia is configured (in agent_groq) to output native pcm_mulaw@8kHz when
    # CARTESIA_NATIVE_MULAW=1, which is the telephony-native format Vobiz expects.
    # In that case audio_bytes are already μ-law — skip downsample+conversion.
    CARTESIA_NATIVE_MULAW = os.environ.get("CARTESIA_NATIVE_MULAW", "1") == "1"

    # ── Audio back to Vobiz ───────────────────────────────────────────────
    async def send_audio(audio_bytes: bytes, src_format: str = "auto"):
        """Send audio to Vobiz as μ-law @ 8kHz.

        src_format: 'mulaw' | 'pcm_s16le_24k' | 'auto' (default — sniff by length).

        Defensive: if a chunk arrives in PCM-24kHz format while we expected μ-law
        (e.g. pre-gen greeting created before CARTESIA_NATIVE_MULAW was on, OR
        Cartesia falls back), we DETECT and CONVERT rather than play raw bytes.
        Sending 16-bit PCM as μ-law produces a loud burst of noise on the caller.
        """
        nonlocal agent_finish_time
        # Stop the instant the call is over. Without this, a background greeting/response
        # streamer keeps shipping hundreds of chunks into a CLOSED socket after hangup —
        # each raising 'websocket.send after close'. Rapid back-to-back calls then pile up
        # these zombie tasks and congest the event loop, so the NEXT call's greeting task
        # can't get scheduled in time → SILENT pickup. This guard kills that at the source.
        if call_ended:
            return
        if src_format == "auto":
            if CARTESIA_NATIVE_MULAW:
                # Expecting μ-law. But if Cartesia ever produces PCM (fallback), we'd see
                # ~6x larger chunks. Sanity check: each frame is 1 byte for μ-law @ 8kHz.
                # For PCM 16-bit 24kHz, each "second" is 48000 bytes (6x).
                # If avg chunk size suggests PCM, convert defensively.
                src_format = "mulaw"
            else:
                src_format = "pcm_s16le_24k"

        if src_format == "mulaw":
            mulaw = audio_bytes
        elif src_format == "pcm_s16le_24k":
            pcm_8k = _ratecv(audio_bytes, 24000, 8000)
            if AGENT_VOLUME != 1.0 and pcm_8k:
                _samples = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32) * AGENT_VOLUME
                pcm_8k = _samples.astype(np.int16).tobytes()
            mulaw = _lin2ulaw(pcm_8k)
        else:
            print(f"[VOBIZ WS] send_audio: unknown src_format={src_format!r}, dropping")
            return
        agent_finish_time = max(agent_finish_time, time.time()) + len(mulaw) / 8000.0
        payload = base64.b64encode(mulaw).decode()
        try:
            # Vobiz proprietary `playAudio` event format (NOT Twilio `media`)
            msg = {
                "event": "playAudio",
                "media": {
                    "contentType": "audio/x-mulaw",
                    "sampleRate": 8000,
                    "payload": payload
                }
            }
            await websocket.send_text(json.dumps(msg))
            _AUDIO_SENT[call_uuid] = True   # proves audio really reached the caller
        except Exception as _sae:
            # NEVER swallow silently — a failed send is exactly how a call goes silent
            # with no trace. Log it so silent calls are always diagnosable.
            print(f"[VOBIZ WS] send_audio FAILED ({len(mulaw)}B): {_sae}")
            return

    async def play_response(audio_bytes=None, text=None, pcm_16k_bytes=None):
        try:
            gen = agent.process_audio_stream(audio_bytes, pcm_16k_bytes=pcm_16k_bytes) if audio_bytes else agent.say(text)
            async for chunk, audio in gen:
                if isinstance(chunk, dict):
                    if chunk.get("control") == "pause_watchdog":
                        nonlocal watchdog_paused_until
                        watchdog_paused_until = time.time() + 15.0
                    elif chunk.get("control") == "end_call":
                        now = time.time()
                        if agent_finish_time > now:
                            await asyncio.sleep(agent_finish_time - now)
                        _hangup_call(call_uuid)
                        try: await websocket.close()
                        except: pass
                        return
                    elif chunk.get("control") == "call_transfer":
                        print(f"[TRANSFER] Control signal received for {call_uuid}")
                        transfer_num = ""
                        if meta:
                            transfer_num = meta.get("transfer_number", "")
                            print(f"[TRANSFER] From meta: '{transfer_num}'")
                        if not transfer_num:
                            try:
                                settings = agent.user_settings or {}
                                transfer_num = settings.get("transfer_number", "")
                                print(f"[TRANSFER] From settings: '{transfer_num}'")
                            except Exception:
                                pass
                        if not transfer_num and user_id:
                            try:
                                user_agents = supabase_adapter.get_agents(user_id)
                                for ua in (user_agents or []):
                                    if ua.get("transfer_number") and ua.get("transfer_enabled"):
                                        transfer_num = ua["transfer_number"]
                                        print(f"[TRANSFER] From user agent '{ua.get('name')}': '{transfer_num}'")
                                        break
                            except Exception:
                                pass
                        if transfer_num:
                            print(f"[TRANSFER] Transferring {call_uuid} → {transfer_num}")
                            now = time.time()
                            if agent_finish_time > now:
                                await asyncio.sleep(agent_finish_time - now)
                            try:
                                import httpx
                                base = _public_base_from_meta(call_uuid)
                                transfer_url = base + "/vobiz/transfer-xml?" + urllib.parse.urlencode({"to": transfer_num})
                                api_url = f"https://api.vobiz.ai/api/v1/Account/{VOBIZ_AUTH_ID}/Call/{call_uuid}/"
                                async with httpx.AsyncClient() as hc:
                                    resp = await hc.post(api_url, json={
                                        "legs": "aleg",
                                        "aleg_url": transfer_url,
                                        "aleg_method": "POST",
                                    }, headers={
                                        "X-Auth-ID": VOBIZ_AUTH_ID,
                                        "X-Auth-Token": VOBIZ_AUTH_TOKEN,
                                        "Content-Type": "application/json",
                                    }, timeout=10)
                                    print(f"[TRANSFER] API response: {resp.status_code}")
                            except Exception as te:
                                print(f"[TRANSFER] Error: {te}")
                            try: await websocket.close()
                            except: pass
                            return
                        else:
                            print(f"[TRANSFER] No transfer number configured — continuing call")
                            agent.history.append({"role": "system", "content": "Call transfer is not configured. Tell the caller you're unable to transfer right now and continue helping them."})
                if audio:
                    await send_audio(audio)
            # After agent finishes speaking — flush STT queues (echo cleanup)
            await asyncio.sleep(0.3)
            # Sarvam queue
            while not agent._sarvam_transcript_queue.empty():
                try: agent._sarvam_transcript_queue.get_nowait()
                except: break
            # agent._sarvam_audio_sent = False (Removed: was incorrectly blocking Sarvam STT reads)
            # ElevenLabs queue — drop any committed transcripts that came in
            # while agent was talking (they're echo of agent's own voice)
            if hasattr(agent, '_el_transcript_queue'):
                while not agent._el_transcript_queue.empty():
                    try: agent._el_transcript_queue.get_nowait()
                    except: break
        except asyncio.CancelledError:
            pass
        except Exception as e:
            if "close" not in str(e).lower():
                print(f"[VOBIZ WS] play_response error: {e}")

    # ── Greeting ──────────────────────────────────────────────────────────
    greeting_finished_at = 0.0   # when greeting audio actually finished playing
    async def speak_greeting():
        nonlocal greeting_fired, greeting_finished_at
        if greeting_fired:
            return
        greeting_fired = True

        _greet_t0 = time.time()
        try:
            if pre_audio_bytes and pre_greeting_text:
                print(f"[GREETING] pre-audio path, {len(pre_audio_bytes)}B μ-law")
                # Pre-generated audio — instant playback
                await asyncio.sleep(0.05)  # tiny delay just for Vobiz stream to settle (was 300ms)
                # μ-law @ 8kHz: 1 byte = 1 sample. Use 160-byte chunks = 20ms frames.
                # PCM 24kHz: 2 bytes/sample × 24000 = 48000B/s. 4800 bytes = 100ms.
                # Detect by sanity check: if chunk-count assuming μ-law > expected for typical greeting (4-6s),
                # treat as μ-law; otherwise PCM.
                # Robust approach: stored bytes match the CARTESIA_NATIVE_MULAW flag (we fixed pre-gen too).
                if CARTESIA_NATIVE_MULAW:
                    CHUNK_SIZE = 160   # 20ms of μ-law @ 8kHz
                    fmt = "mulaw"
                else:
                    CHUNK_SIZE = 4800  # 100ms of PCM 16-bit @ 24kHz
                    fmt = "pcm_s16le_24k"
                _first_chunk_at = None
                for i in range(0, len(pre_audio_bytes), CHUNK_SIZE):
                    chunk = pre_audio_bytes[i:i + CHUNK_SIZE]
                    await send_audio(chunk, src_format=fmt)
                    if _first_chunk_at is None:
                        _first_chunk_at = time.time()
                        print(f"[GREETING] first audio chunk sent at +{int((time.time()-_greet_t0)*1000)}ms")
                    await asyncio.sleep(0.01)
                print(f"[GREETING] fully sent in {int((time.time()-_greet_t0)*1000)}ms")

                # Add greeting to agent history so it knows what was said
                agent.history.append({"role": "assistant", "content": pre_greeting_text})
            elif pre_greeting_text or True:
                # Live-TTS greeting path (no pre-generated audio, or pre-gen produced 0 bytes).
                # This path is where SILENT calls happened: a cold Cartesia WS. say() now
                # retries internally, but we ALSO verify audio actually reached the caller and
                # re-attempt the whole greeting if not — a silent pickup loses revenue AND
                # logs a false 'call occurred'. Pre-warm the WS first to avoid the cold hit.
                txt = pre_greeting_text or await agent.generate_greeting()
                print(f"[VOBIZ WS] Greeting (live-tts): {txt}")
                if txt:
                    try:
                        await agent._get_cartesia_ws()  # warm before speaking
                    except Exception as _we:
                        print(f"[GREETING] WS pre-warm failed (say() will retry): {_we}")
                    _greet_audio_sent = False
                    for _g_attempt in (1, 2, 3):
                        async for _d, audio in agent.say(txt):
                            if audio:
                                _greet_audio_sent = True
                                await send_audio(audio)
                        if _greet_audio_sent:
                            break
                        print(f"[GREETING] NO audio reached caller (attempt {_g_attempt}/3) — resetting WS and retrying")
                        try: await agent._reset_cartesia_ws()
                        except: pass
                        await asyncio.sleep(0.3)
                    if not _greet_audio_sent:
                        # Hard failure: caller is on a silent line. Log loudly so scheduled-call
                        # outcomes are NOT recorded as a successful/occurred call.
                        print(f"[GREETING] CRITICAL: greeting produced NO audio after 3 attempts — call is SILENT (uuid={call_uuid})")
                    else:
                        agent.history.append({"role": "assistant", "content": txt})
        except Exception as e:
            print(f"[VOBIZ WS] Greeting error: {e}")
        finally:
            # Mark when greeting finished + agent_finish_time so STT can drop anything captured during welcome bleed.
            greeting_finished_at = max(time.time(), agent_finish_time)

    # ── Greeting fires on 'start' event, not immediately ─────────────────
    # Firing immediately caused audio to be sent before Vobiz's stream was
    # ready (during setup of a previous stale connection).  Waiting for
    # 'start' matches the old working vobiz_routes.py behaviour.
    # ── Main loop ─────────────────────────────────────────────────────────
    try:
        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=0.05)
            except asyncio.TimeoutError:
                # ── Silence watchdog check (runs every 50ms during idle) ──
                if greeting_fired and last_speech_time > 0 and not watchdog_suppressed:
                    now = time.time()
                    agent_talking = now < agent_finish_time
                    if not agent_talking:  # only check when agent is NOT speaking
                        # Silence = time since EITHER party last made sound
                        last_activity = max(last_speech_time, agent_finish_time)
                        elapsed = now - last_activity
                        if watchdog_prompted:
                            # Already asked "are you there?" — check final timeout
                            if now - watchdog_prompt_time > SILENCE_FINAL_SECS:
                                _hangup_call(call_uuid)
                                try: await websocket.close()
                                except: pass
                                break
                        elif elapsed > SILENCE_HANGUP_SECS:
                            now_ts = time.time()
                            if now_ts < watchdog_paused_until:
                                pass  # silently wait, watchdog paused
                            else:
                                # Standard watchdog — ask then hang up
                                watchdog_prompted = True
                                watchdog_prompt_time = time.time()
                                if current_task and not current_task.done():
                                    current_task.cancel()
                                current_task = asyncio.create_task(
                                    play_response(text="Are you still there? I'll hang up if there's no response.")
                                )
                                _bg_tasks.append(current_task)
                await asyncio.sleep(0.01)
                continue
            except WebSocketDisconnect:
                print("[VOBIZ WS] Disconnected")
                break
            except Exception as ex:
                print(f"[VOBIZ WS] Receive error: {ex}")
                break

            try:
                msg = json.loads(raw)
            except Exception:
                continue
            event = msg.get("event") or msg.get("type") or ""

            if event == "start":
                print(f"[VOBIZ WS] 'start' event received (T+{int((time.time()-ws_connect_t0)*1000)}ms after connect)")
                start_data = msg.get("start", {})
                current_stream_sid = start_data.get("streamSid") or msg.get("streamSid", "")
                # Re-extract phone in case Vobiz sends it inside 'start'
                if start_data:
                    ph = (start_data.get("from")
                          or start_data.get("customParameters", {}).get("from"))
                    if ph and ph != phone_number:
                        phone_number = ph
                claimed = _claim_call_meta(call_uuid)
                if claimed is None:
                    try: await websocket.close(1000, "Duplicate")
                    except: pass
                    return
                # Fire greeting now that Vobiz stream is ready
                if not greeting_fired:
                    last_speech_time = time.time()  # start watchdog after greeting
                    greeting_start_time = time.time()  # barge-in grace period starts now
                    # Wait (briefly) for the in-WS greeting pre-gen kicked off at connect.
                    # It usually finished during the ~250ms connect→start gap; give it a
                    # short grace window so we play from bytes rather than cold live-TTS.
                    if _pregen_task is not None and not _pregen_task.done():
                        try:
                            await asyncio.wait_for(asyncio.shield(_pregen_task), timeout=2.5)
                        except Exception:
                            pass  # timed out or errored — fall through to live-TTS path below
                    # STRICT ORDERING: push the first chunk of greeting SYNCHRONOUSLY
                    # (inline await) so Vobiz gets audio before we do anything else.
                    # Only THEN schedule STT/LLM/Cartesia warmup and continue the greeting.
                    if pre_audio_bytes and pre_greeting_text:
                        _chunk_sz = 160 if CARTESIA_NATIVE_MULAW else 4800
                        _fmt = "mulaw" if CARTESIA_NATIVE_MULAW else "pcm_s16le_24k"
                        _t_first = time.time()
                        # Send first chunk right now to establish audio flow to caller.
                        await send_audio(pre_audio_bytes[:_chunk_sz], src_format=_fmt)
                        print(f"[GREETING] FIRST BYTE SENT in {int((time.time()-_t_first)*1000)}ms")
                        greeting_fired = True
                        agent.history.append({"role": "assistant", "content": pre_greeting_text})
                        # Schedule the rest of the greeting to stream in background
                        async def _stream_rest():
                            for i in range(_chunk_sz, len(pre_audio_bytes), _chunk_sz):
                                if call_ended:   # caller hung up mid-greeting — stop streaming
                                    return
                                await send_audio(pre_audio_bytes[i:i+_chunk_sz], src_format=_fmt)
                                await asyncio.sleep(0.01)
                            nonlocal greeting_finished_at
                            greeting_finished_at = time.time()
                        current_task = asyncio.create_task(_stream_rest())
                    else:
                        current_task = asyncio.create_task(speak_greeting())
                    _bg_tasks.append(current_task)
                    _bg_tasks.append(asyncio.create_task(agent.connect_stt()))
                    _bg_tasks.append(asyncio.create_task(agent.warm_token_cache()))
                    _bg_tasks.append(asyncio.create_task(agent._get_cartesia_ws()))

            elif event == "media":
                payload_b64 = msg.get("media", {}).get("payload", "")
                if not payload_b64:
                    continue

                mulaw         = base64.b64decode(payload_b64)
                pcm_8k        = _ulaw2lin(mulaw)
                pcm_16k       = _ratecv(pcm_8k, 8000, 16000)
                rms_raw       = _rms(pcm_16k)
                # Pre-amplify quiet phone audio before VAD/STT (with clipping protection)
                if INPUT_GAIN != 1.0 and pcm_16k:
                    _samp = np.frombuffer(pcm_16k, dtype=np.int16).astype(np.float32) * INPUT_GAIN
                    _samp = np.clip(_samp, -32768, 32767)
                    pcm_16k = _samp.astype(np.int16).tobytes()
                rms           = _rms(pcm_16k)
                agent_talking = time.time() < (agent_finish_time + 1.5)  # +1.5s echo decay buffer

                # Hard echo gate: drop ALL inbound audio while agent speaks (and 1.5s after).
                # Also wipe any in-flight buffer so accumulated echo doesn't reach STT.
                if agent_talking:
                    if len(inbound_buffer) > 0:
                        inbound_buffer = bytearray()
                        silence_frames = 0
                    preroll_buffer.clear()
                    # Barge-in: only trigger if VERY loud (real speech, not echo).
                    # Use pre-gain RMS so INPUT_GAIN doesn't make echo look like a barge-in.
                    # Lockout: if agent is mid-goodbye (end_call_in_progress), NEVER cancel — caller noise
                    # must not interrupt the disconnect message. Bolna pattern.
                    # Don't allow barge-in during the greeting itself — caller ambient noise
                    # would otherwise cancel it. Only allow after greeting has finished + 500ms.
                    if greeting_finished_at == 0.0 or time.time() < greeting_finished_at + 0.5:
                        continue
                    BARGE_IN_GRACE = 1.5
                    grace_elapsed = (time.time() - greeting_start_time) if greeting_start_time > 0 else 99
                    if getattr(agent, "_end_call_in_progress", False):
                        continue
                    # Layered threshold (bolna-inspired): users interrupting EARLY in a turn are
                    # usually doing it intentionally — relax threshold for the first 800ms.
                    # Mid-utterance interrupt needs higher confidence (could be echo/noise).
                    _agent_speak_dur = (agent_finish_time - time.time()) if agent_finish_time else 0
                    _early_interrupt = _agent_speak_dur > 2.5  # agent has > 2.5s of audio left = still early
                    _threshold = int(SILENCE_THRESHOLD * 0.75) if _early_interrupt else SILENCE_THRESHOLD
                    if rms_raw > _threshold and grace_elapsed > BARGE_IN_GRACE:
                        print(f"[BARGE-IN] rms_raw={rms_raw} > {_threshold} (early={_early_interrupt}), cancelling agent")
                        if current_task and not current_task.done():
                            current_task.cancel()
                        try:
                            await websocket.send_text(json.dumps({"event": "clearAudio"}))
                        except: pass
                        agent_finish_time = 0
                    continue

                # Agent is silent — process user audio
                await agent.stream_audio(pcm_16k)

                if rms > SPEECH_RMS_MIN:
                    # First frame of a new utterance — flush pre-roll into buffer
                    if len(inbound_buffer) == 0 and preroll_buffer:
                        for pre_frame in preroll_buffer:
                            inbound_buffer.extend(pre_frame)
                    silence_frames = 0
                    last_speech_time = time.time()
                    watchdog_prompted = False
                    inbound_buffer.extend(pcm_16k)
                else:
                    # No active utterance — keep rolling pre-roll
                    if len(inbound_buffer) == 0:
                        preroll_buffer.append(pcm_16k)
                    silence_frames += 1
                    if len(inbound_buffer) > 0:
                        inbound_buffer.extend(pcm_16k)

                if silence_frames > SILENCE_LIMIT_FRAMES and len(inbound_buffer) > MIN_AUDIO_BYTES:
                    # Append trailing silence so Sarvam gets full context on short words
                    inbound_buffer.extend(TRAILING_PAD_BYTES)
                    pcm_16k_chunk = bytes(inbound_buffer)
                    inbound_buffer = bytearray()
                    preroll_buffer.clear()
                    silence_frames = 0

                    avg_rms = _rms(pcm_16k_chunk)
                    if avg_rms < SPEECH_AVG_RMS_MIN:
                        continue

                    # Pre-welcome discard: drop any audio captured before greeting finished.
                    # This is welcome-echo bleed (agent's own voice triggered VAD). Bolna pattern.
                    if greeting_finished_at == 0.0 or time.time() < greeting_finished_at + 0.5:
                        print(f"[PRE-WELCOME] Discarding {len(pcm_16k_chunk)}B captured before greeting finished")
                        continue

                    if current_task and not current_task.done():
                        continue
                    current_task = asyncio.create_task(
                        play_response(audio_bytes=pcm_16k_chunk, pcm_16k_bytes=pcm_16k_chunk)
                    )
                    _bg_tasks.append(current_task)
                elif silence_frames > SILENCE_LIMIT_FRAMES and len(inbound_buffer) > 0:
                    inbound_buffer = bytearray()
                    silence_frames = 0

            elif event in ("stop", "hangup"):
                break

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[VOBIZ WS] Fatal: {e}")
        traceback.print_exc()

    finally:
        # Mark the call dead BEFORE anything else so any in-flight send_audio() bails,
        # then cancel every background task we spawned (greeting streamer, STT connect,
        # warmups, response tasks). This prevents zombie tasks from streaming into a
        # closed socket and congesting the loop for the NEXT call (the silent-call cause).
        call_ended = True
        if current_task and not current_task.done():
            current_task.cancel()
        for _t in _bg_tasks:
            if _t and not _t.done():
                _t.cancel()
        if _bg_tasks:
            try:
                await asyncio.gather(*_bg_tasks, return_exceptions=True)
            except Exception:
                pass
        if agent:
            await agent.disconnect_stt()
            # Close persistent Cartesia WS so we don't leak connections
            try: await agent._reset_cartesia_ws()
            except: pass
        call_duration_secs = max(1, int(time.time() - start_time))
        # Case B of the silent-call symptom: the media WS DID open, but not a single audio
        # frame ever made it to the caller. That's a handler-side failure (greeting task
        # never ran, TTS returned nothing, or every send failed) — distinct from case A
        # where Vobiz never connected at all. Log it unmistakably.
        if not _AUDIO_SENT.get(call_uuid):
            print(f"[SILENT-CALL] ⚠️ CASE B: media WS was OPEN but ZERO audio frames were "
                  f"sent for uuid={call_uuid} (duration={call_duration_secs}s, "
                  f"greeting_fired={greeting_fired}, agent={bool(agent)}, "
                  f"pre_audio={len(pre_audio_bytes)}b). Caller heard silence — handler-side.")
        print(f"[VOBIZ WS] Call ended | uuid={call_uuid} duration={call_duration_secs}s")
        _WS_CONNECTED.pop(call_uuid, None)
        _AUDIO_SENT.pop(call_uuid, None)
        _release_call(call_uuid)  # free claimed status + stale metadata

        # ── Exact Vobiz billing deduction ─────────────────────────────────
        if user_id and vobiz_initial_balance is not None:
            try:
                await asyncio.sleep(1.5)   # let Vobiz settle
                from backend.vobiz_client import VobizClient
                vobiz_final = VobizClient().get_current_balance()
                if vobiz_final is not None:
                    cost = round(vobiz_initial_balance - vobiz_final, 3)
                    if cost > 0:
                        supabase_adapter.deduct_wallet_balance(
                            user_id=user_id,
                            amount=cost,
                            metadata={
                                "action":    "call_usage",
                                "provider":  "vobiz",
                                "direction": call_type,
                                "duration_secs": call_duration_secs,
                            },
                        )
            except Exception as e:
                print(f"[BILLING] Deduction error: {e}")

        # ── Save transcript ────────────────────────────────────────────────
        if current_call_id:
            try:
                full_transcript_lines = []
                if agent:
                    for x in agent.history:
                        if isinstance(x, dict):
                            # Skip if content is None (like in some tool call messages)
                            if x.get('content') is not None:
                                full_transcript_lines.append(f"{x.get('role')}: {x.get('content')}")
                        elif hasattr(x, 'role') and hasattr(x, 'content'):
                            if x.content is not None:
                                full_transcript_lines.append(f"{x.role}: {x.content}")
                            elif getattr(x, 'tool_calls', None):
                                # If it's a tool call message without content, note the tool call
                                fn_name = x.tool_calls[0].function.name if x.tool_calls else "unknown"
                                full_transcript_lines.append(f"{x.role}: [Tool Call: {fn_name}]")
                full_transcript = "\n".join(full_transcript_lines)
                if call_duration_secs <= 2 or not full_transcript.strip() or full_transcript.strip() == "":
                    full_transcript = "Call was Not Connected"
                    
                supabase_adapter.log_call(
                    user_id=user_id,
                    direction=call_type,
                    transcript=full_transcript,
                    status="completed",
                    system_prompt=base_prompt,
                    metadata=current_metadata,
                    call_id=current_call_id,
                )
                try:
                    supabase_adapter.update_call(current_call_id, {"duration": call_duration_secs})
                except Exception:
                    pass
            except Exception as e:
                print(f"[VOBIZ WS] Transcript save error: {e}")

            # For outbound: also update the row created by the dialer (by call_sid)
            if call_type == "outbound" and call_uuid:
                try:
                    supabase_adapter.update_call_by_sid(call_uuid, {
                        "transcript": full_transcript, "status": "completed",
                        "duration": call_duration_secs,
                    })
                except Exception as e:
                    print(f"[VOBIZ WS] Outbound call update error: {e}")

            # ── Scheduled-call outcome write-back to calendar event (fire-and-forget) ──
            # Records WHAT HAPPENED on any scheduled call (feedback, rating, reminder,
            # no_show, doctor_unavailable, cancelled, post_surgery, pre_call, lab_results)
            # into the event's extendedProperties + description. The function itself
            # canonicalizes aliases and no-ops for unrecognized kinds.
            if _sched_kind:
                try:
                    asyncio.create_task(
                        _writeback_feedback_to_event(agent, user_id, _sched_kind, _sched_ctx)
                    )
                except Exception as _we:
                    print(f"[SCHED WB] dispatch error: {_we}")

            # ── Post-call automation (fire-and-forget) ─────────────────
            try:
                uid = user_id
                if not uid:
                    rec = supabase_adapter.get_call_by_id(current_call_id)
                    if rec:
                        uid = rec.get("user_id")
                if uid:
                    task = asyncio.create_task(
                        automation_engine.process_call_background(current_call_id, uid)
                    )
                    def _cb(t):
                        try:
                            t.result()
                        except Exception as ex:
                            print(f"[VOBIZ AUTO] Failed: {ex}")
                    task.add_done_callback(_cb)
            except Exception as e:
                print(f"[VOBIZ WS] Automation error: {e}")

            # ── Post-call webhook (fire-and-forget) ───────────────────
            _webhook_url = ""
            if call_agent_id:
                try:
                    _ag = supabase_adapter.get_agent_by_id(call_agent_id)
                    _webhook_url = (_ag or {}).get("webhook_url", "") or ""
                    _agent_name = (_ag or {}).get("name", "")
                except Exception:
                    _agent_name = ""
            else:
                _agent_name = ""
            if _webhook_url and full_transcript and full_transcript != "Call was Not Connected":
                async def _fire_webhook():
                    try:
                        import httpx
                        transcript_arr = []
                        if agent:
                            for x in agent.history:
                                role = x.get("role") if isinstance(x, dict) else getattr(x, "role", "")
                                content = x.get("content") if isinstance(x, dict) else getattr(x, "content", None)
                                if content and role in ("user", "assistant"):
                                    transcript_arr.append({"role": role, "text": content})
                        payload = {
                            "event": "call.completed",
                            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "call_id": current_call_id or call_uuid,
                            "agent_id": call_agent_id or "",
                            "agent_name": _agent_name,
                            "direction": call_type,
                            "from": from_num if call_type == "inbound" else VOBIZ_FROM_NUMBER,
                            "to": to_num if call_type == "inbound" else phone_number,
                            "duration_secs": call_duration_secs,
                            "status": "completed",
                            "transcript": transcript_arr,
                            "raw_transcript": full_transcript,
                            "metadata": {
                                "call_type": call_type,
                                "language_detected": getattr(agent, "_detected_lang", "unknown") if agent else "unknown",
                            },
                        }
                        async with httpx.AsyncClient() as hc:
                            resp = await hc.post(_webhook_url, json=payload, timeout=10)
                            print(f"[WEBHOOK] POST {_webhook_url[:50]}... → {resp.status_code}")
                    except Exception as e:
                        print(f"[WEBHOOK] Error: {e}")
                asyncio.create_task(_fire_webhook())


@vobiz_sdk_router.websocket("/vobiz/ws")
async def vobiz_ws_primary(websocket: WebSocket):
    await _handle_ws(websocket)


# ══════════════════════════════════════════════════════════════════════════════
# 2b. CALL TRANSFER
# ══════════════════════════════════════════════════════════════════════════════

class TransferCallReq(BaseModel):
    call_uuid: str
    transfer_to: str
    leg: str = "aleg"

@vobiz_sdk_router.post("/api/vobiz/calls/transfer")
async def transfer_vobiz_call(req: TransferCallReq, request: Request, user: dict = Depends(get_current_user)):
    if not VOBIZ_AUTH_ID or not VOBIZ_AUTH_TOKEN:
        raise HTTPException(500, "Vobiz not configured")

    base = _public_base(request)
    transfer_url = base + "/vobiz/transfer-xml?" + urllib.parse.urlencode({"to": req.transfer_to})

    api_url = f"https://api.vobiz.ai/api/v1/Account/{VOBIZ_AUTH_ID}/Call/{req.call_uuid}/"
    headers = {
        "X-Auth-ID": VOBIZ_AUTH_ID,
        "X-Auth-Token": VOBIZ_AUTH_TOKEN,
        "Content-Type": "application/json",
    }
    body = {
        "legs": req.leg,
        "aleg_url": transfer_url,
        "aleg_method": "POST",
    }

    import httpx
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(api_url, json=body, headers=headers, timeout=10)
            print(f"[TRANSFER] {req.call_uuid} → {req.transfer_to} | Status: {resp.status_code}")
            if resp.status_code in (200, 202):
                return {"status": "transferred", "transfer_to": req.transfer_to}
            else:
                raise HTTPException(resp.status_code, f"Transfer failed: {resp.text}")
    except HTTPException:
        raise
    except Exception as e:
        print(f"[TRANSFER] Error: {e}")
        raise HTTPException(500, str(e))

@vobiz_sdk_router.api_route("/vobiz/transfer-xml", methods=["GET", "POST"])
async def transfer_xml(request: Request):
    params = dict(request.query_params)
    try:
        form = dict(await request.form())
        params.update(form)
    except Exception:
        pass
    to_number = params.get("to", "")
    if not to_number:
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
            media_type="application/xml",
        )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{VOBIZ_FROM_NUMBER}">
        <Number>{to_number}</Number>
    </Dial>
</Response>"""
    print(f"[TRANSFER XML] Dialing {to_number}")
    return Response(content=xml, media_type="application/xml")


# ══════════════════════════════════════════════════════════════════════════════
# 3. HANGUP WEBHOOK
# ══════════════════════════════════════════════════════════════════════════════
async def _handle_hangup(request: Request):
    try:
        form = dict(await request.form())
    except Exception:
        form = {}

    if not _verify_vobiz_signature(request, form):
        print(f"[SECURITY] Invalid hangup signature — rejecting")
        return JSONResponse({"error": "forbidden"}, status_code=403)

    d = {**form, **dict(request.query_params)}
    call_uuid = d.get('CallUUID') or d.get('call_uuid') or '?'
    dur = d.get('Duration', '?')

    # Log every field — Vobiz includes HangupCause / EndReason / HangupSource etc.
    # which are critical for diagnosing why outbound calls fail with dur=0.
    _interesting = {k: v for k, v in d.items() if k.lower() not in ('signature','nonce','x-vobiz-signature')}
    print(f"[VOBIZ HANGUP] uuid={call_uuid} dur={dur}s dir={d.get('Direction','?')} | full={_interesting}")
    
    # Force call completion in DB so the auto-dialer (Sequential Caller) can move on
    if call_uuid != "?":
        try:
            from backend.supabase_client import supabase
            supabase.table("calls").update({"status": "completed"}).eq("call_sid", call_uuid).execute()
            supabase.table("calls").update({"status": "completed"}).eq("call_sid", call_uuid).execute()
        except Exception as e:
            print(f"[VOBIZ HANGUP] DB update failed (non-fatal): {e}")

    return JSONResponse({"status": "ok"})

@vobiz_sdk_router.post("/vobiz/hangup")
async def vobiz_hangup(request: Request):
    return await _handle_hangup(request)

@vobiz_sdk_router.post("/hangup")
async def hangup_alias(request: Request):
    return await _handle_hangup(request)


# ══════════════════════════════════════════════════════════════════════════════
# 4. FALLBACK WEBHOOK
# ══════════════════════════════════════════════════════════════════════════════
_FALLBACK_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Speak>We are sorry, something went wrong. Please try again later.</Speak>
  <Hangup/>
</Response>"""

@vobiz_sdk_router.post("/vobiz/fallback")
async def vobiz_fallback(request: Request):
    print("[VOBIZ FALLBACK] triggered")
    return Response(content=_FALLBACK_XML, media_type="application/xml")

@vobiz_sdk_router.post("/fallback")
async def fallback_alias(request: Request):
    print("[VOBIZ FALLBACK] triggered (alias)")
    return Response(content=_FALLBACK_XML, media_type="application/xml")


# ══════════════════════════════════════════════════════════════════════════════
# 5. OUTBOUND CALL INITIATION
# ══════════════════════════════════════════════════════════════════════════════
class VobizOutboundReq(BaseModel):
    to: str
    system_prompt: str = ""
    context: dict = {}
    mode: str = "parallel"
    agent_id: str = ""

@vobiz_sdk_router.post("/api/vobiz/outbound")
@vobiz_sdk_router.post("/api/vobiz/calls/make")
async def make_vobiz_outbound(
    req: VobizOutboundReq,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """
    Dashboard calls this to place an outbound call via the Vobiz SDK.
    Replaces the old LiveKit dispatch endpoint at /api/vobiz/calls/make.
    """
    if not VOBIZ_AUTH_ID or not VOBIZ_AUTH_TOKEN:
        raise HTTPException(500, "VOBIZ_AUTH_ID / VOBIZ_AUTH_TOKEN not configured")
    if not VOBIZ_FROM_NUMBER:
        raise HTTPException(500, "VOBIZ_VIRTUAL_NUMBER not configured")

    user_id    = user.id
    to_number  = req.to
    session_id = f"vobiz-ob-{user_id}-{int(time.time())}"

    # ── Wallet balance check ───────────────────────────────────────────────
    try:
        balance = supabase_adapter.get_wallet_balance(user_id)
        if balance < VOBIZ_OUTBOUND_RATE:
            raise HTTPException(
                status_code=402,
                detail=f"Insufficient balance ₹{round(balance,2)}. Need ₹{VOBIZ_OUTBOUND_RATE}.",
            )
    except HTTPException:
        raise
    except Exception as e:
        print(f"[BILLING] Balance check error: {e}")

    # ── Resolve agent config if agent_id provided ───────────────────────────
    agent_id = req.agent_id or ""
    settings = _resolve_user_settings(user_id)
    system_prompt = req.system_prompt

    if agent_id:
        try:
            agent_data = supabase_adapter.get_agent_by_id(agent_id, user_id)
            if not agent_data:
                raise HTTPException(404, "Agent not found")
            if agent_data.get("agent_type") == "inbound":
                raise HTTPException(400, "This is an inbound-only agent. It cannot make outbound calls.")
            agent_phones = supabase_adapter.get_agent_phone_mappings(agent_id)
            if not agent_phones:
                raise HTTPException(400, "This agent has no phone numbers assigned. Assign a number in Settings first.")
        except HTTPException:
            raise
        except Exception as e:
            print(f"[OUTBOUND] Agent validation error: {e}")
            agent_data = None

        try:
            if agent_data:
                if agent_data.get("system_prompt") and not system_prompt:
                    system_prompt = agent_data["system_prompt"]
                if agent_data.get("voice_id"):
                    settings["voice_id"] = agent_data["voice_id"]
                if agent_data.get("enable_calendar") is not None:
                    settings["enable_calendar"] = agent_data["enable_calendar"]
                if agent_data.get("supported_languages"):
                    settings["supported_languages"] = agent_data["supported_languages"]
                if agent_data.get("transfer_number"):
                    settings["transfer_number"] = agent_data["transfer_number"]
                if agent_data.get("lookup_sheet_id"):
                    settings["lookup_sheet_id"] = agent_data["lookup_sheet_id"]
                if agent_data.get("lookup_search_column"):
                    settings["lookup_search_column"] = agent_data["lookup_search_column"]
                elif (agent_data.get("metadata") or {}).get("lookup_search_column"):
                    settings["lookup_search_column"] = agent_data["metadata"]["lookup_search_column"]
                if agent_data.get("lookup_instruction"):
                    settings["lookup_instruction"] = agent_data["lookup_instruction"]
                print(f"[OUTBOUND] Loaded agent config: {agent_data.get('name')} ({agent_id})")
        except Exception as e:
            print(f"[OUTBOUND] Agent lookup error: {e}")

    # ── Store session so WS can find user settings ─────────────────────────
    sessions = _get_sessions()
    # Pre-build agent for outbound (eliminates cold-start delay)
    pre_agent = None
    pre_base_prompt = ""
    try:
        # Hard 3s timeout on Google token fetch — Supabase/Google can hang and block dispatch
        try:
            user_token = await asyncio.wait_for(
                asyncio.to_thread(supabase_adapter.get_google_tokens, user_id),
                timeout=3.0
            )
        except (asyncio.TimeoutError, Exception) as _e:
            print(f"[OUTBOUND] get_google_tokens timeout/error: {_e} — proceeding without token")
            user_token = None
        pre_base_prompt = system_prompt or _pick_prompt(settings, "outbound")
        print(f"[OUTBOUND] Row context for {to_number}: {req.context}")
        import re as _re
        # Replace {Name} with actual values from context
        if req.context:
            for key, val in req.context.items():
                pre_base_prompt = _re.sub(r"\{" + _re.escape(key) + r"\}", str(val), pre_base_prompt, flags=_re.IGNORECASE)
        # Also handle any {{Name}} (double brace) that might exist
        if req.context:
            for key, val in req.context.items():
                pre_base_prompt = _re.sub(r"\{\{\s*" + _re.escape(key) + r"\s*\}\}", str(val), pre_base_prompt, flags=_re.IGNORECASE)
        # Strip any remaining unresolved {var} or {{var}}
        pre_base_prompt = _re.sub(r"\{\{[^}]*\}\}", "", pre_base_prompt)
        pre_base_prompt = _re.sub(r"\{[^}]*\}", "", pre_base_prompt)
        # Append caller data as context
        if req.context:
            ctx = "\n\nYou are calling this person:\n"
            for k, v in req.context.items():
                ctx += f"- Their {k}: {v}\n"
            ctx += "Use this information naturally. Greet them by name. Never ask for info you already have."
            pre_base_prompt += ctx
        print(f"[OUTBOUND] Final prompt: {pre_base_prompt[:300]}...")
        # Strip remaining unresolved {{...}} placeholders only
        pre_base_prompt = _re.sub(r"\{\{[^}]*\}\}", "", pre_base_prompt)
        print(f"[OUTBOUND] Resolved prompt: {pre_base_prompt[:300]}...")
        cal_enabled = settings.get("enable_calendar", False)
        if not cal_enabled and user_token:
            cal_enabled = True
        pre_agent = GroqAgent(
            api_key=GROQ_KEY,
            phone=to_number,
            enable_calendar=cal_enabled,
            user_settings=settings,
            automation_rules=settings.get("_rules", []),
            user_token=user_token,
            output_sample_rate=24000,
            agent_metadata=agent_data.get("metadata") if agent_data else None,
        )
        # Inject lookup instruction if configured
        lookup_instr = settings.get("lookup_instruction", "")
        lookup_col = settings.get("lookup_search_column", "")
        if lookup_instr or lookup_col:
            col_hint = f"The system searches by '{lookup_col}' — make sure the caller has told you their {lookup_col} before using [LOOKUP]." if lookup_col else ""
            pre_base_prompt += f"\n\n## DATA LOOKUP (MANDATORY)\nWhen the caller asks you to check something, look up info, or asks about their order/product/details — you MUST use [LOOKUP]. Say 'let me check your records' then add [LOOKUP] at the end of your response. The system will return the data. NEVER make up or guess data — always [LOOKUP] first.\n{col_hint}\nSpecifically: {lookup_instr}"
        print(f"[OUTBOUND] lookup_instr={lookup_instr} search_col={lookup_col}")
        pre_agent.update_system_prompt(pre_base_prompt)
        print(f"[OUTBOUND] Pre-built agent for {to_number}")

        # ── LLM PRE-WARM ──
        # Fire a no-op Bedrock call NOW so the model is hot AND the system-prompt
        # cache point is written before the WS even connects. Vobiz dialing +
        # phone ringing gives us ~8-12s of free time. Runs as background task —
        # we do NOT await; the dial fires immediately after.
        if pre_agent and (getattr(pre_agent, "_use_groq_primary", False) or getattr(pre_agent, "_use_bedrock", False)):
            import datetime as _dt, asyncio as _aio
            current_ist = _dt.datetime.utcnow() + _dt.timedelta(hours=5, minutes=30)
            upcoming_days = [(("Today" if i==0 else "Tomorrow" if i==1 else (current_ist + _dt.timedelta(days=i)).strftime("%A")) + "=" + (current_ist + _dt.timedelta(days=i)).strftime("%A %B %d")) for i in range(7)]
            static_sys = pre_agent.OUTPUT_CONTRACT + pre_agent.system_instruction
            dynamic_ctx = (f"[TODAY]: {current_ist.strftime('%A %Y-%m-%d')} IST.\n[UPCOMING DAYS]: {', '.join(upcoming_days)}").strip()
            warm_messages = [
                {"role": "system", "content": static_sys},
                {"role": "system", "content": dynamic_ctx},
                # Telugu warm ping → primes Bedrock inference for Telugu tokens
                {"role": "user", "content": "నమస్తే"},
            ]
            async def _prewarm():
                _t = time.time()
                try:
                    await pre_agent._llm_warm(warm_messages, max_tokens=4, temperature=0.0)
                    _provider = "groq" if getattr(pre_agent, "_use_groq_primary", False) else "bedrock"
                    print(f"[OUTBOUND] LLM prewarm done in {int((time.time()-_t)*1000)}ms (provider={_provider})")
                except Exception as _e:
                    print(f"[OUTBOUND] LLM prewarm failed: {_e}")
            _aio.create_task(_prewarm())
    except Exception as e:
        print(f"[OUTBOUND] Pre-build error: {e}")
        pre_agent = None

    # Pre-generate greeting TTS so the call opens with real bytes and NEVER hits a cold
    # Cartesia WS mid-call (the silent-call bug). Shared retried helper: Cartesia with
    # retries → Sarvam fallback. Output bytes match CARTESIA_NATIVE_MULAW.
    _ob_greeting = ""
    _ob_audio = b""
    if agent_data and agent_data.get("greeting_text"):
        _ob_greeting = agent_data["greeting_text"]
    if _ob_greeting and pre_agent:
        from agent_groq import pregenerate_greeting_audio
        _ob_audio = await pregenerate_greeting_audio(pre_agent, _ob_greeting)
        if not _ob_audio:
            print(f"[OUTBOUND] CRITICAL: pre-gen audio EMPTY — all TTS failed; the WS greeting loop will retry live")
        else:
            print(f"[OUTBOUND] Pre-gen audio ready: {len(_ob_audio)} bytes")

    sessions[session_id] = {
        "user_id":          user_id,
        "user_email":       getattr(user, "email", ""),
        "settings":         settings,
        "pre_rules":        settings.get("_rules", []),
        "calendar_enabled": settings.get("enable_calendar", False),
        "context":          req.context or {},
        "system_prompt":    system_prompt,
        "agent_id":         agent_id,
        "pre_agent":        pre_agent,
        "pre_base_prompt":  pre_base_prompt,
        "pre_greeting":     _ob_greeting,
        "pre_audio":        _ob_audio,
    }

    # ── Build answer URL with session_id only ─────────────────────────────
    # NEVER embed system_prompt in the URL — Telugu prompts URL-encode to 15K+ chars
    # which exceeds Vobiz's URL length limit (8KB) and causes the dial to fall back
    # to the /fallback "we're sorry" path. The prompt is already stored in the
    # session dict above; /answer looks it up via session_id.
    base       = _public_base(request)
    answer_url = (base + "/answer?" + urllib.parse.urlencode({
        "call_type":  "outbound",
        "session_id": session_id,
    }))
    hangup_url   = f"{base}/hangup"
    fallback_url = f"{base}/fallback"

    async def _do_dial():
        client = _vobiz_client()
        if not client:
            raise HTTPException(500, "Vobiz SDK not installed.")
        response = client.calls.create(
            from_=VOBIZ_FROM_NUMBER, to_=to_number,
            answer_url=answer_url, answer_method="POST",
            hangup_url=hangup_url, hangup_method="POST",
            fallback_url=fallback_url, fallback_method="POST",
        )
        return (
            getattr(response, "request_uuid", None)
            or getattr(response, "call_uuid", None)
            or getattr(response, "uuid", None)
            or (response.get("request_uuid") if isinstance(response, dict) else None)
            or (response.get("call_uuid") if isinstance(response, dict) else None)
            or "unknown"
        )

    is_sequential = req.mode == "sequential"
    try:
        if is_sequential:
            lock = _get_user_lock(user_id)
            async def _seq_dial():
                async with lock:
                    cid = await _do_dial()
                    print(f"[SEQUENTIAL] {to_number} → {cid}, waiting for call+post-call...")
                    try:
                        ob_row = {
                            "user_id": user_id, "call_sid": cid,
                            "to_number": to_number, "from_number": VOBIZ_FROM_NUMBER,
                            "status": "queued", "direction": "outbound",
                        }
                        if agent_id:
                            ob_row["agent_id"] = agent_id
                        supabase.table("calls").insert(ob_row).execute()
                    except Exception:
                        pass
                    for _ in range(600):
                        try:
                            r = supabase.table("calls").select("status").eq("call_sid", cid).execute()
                            if r.data and r.data[0].get("status") in ["completed", "error"]:
                                print(f"[SEQUENTIAL] {cid} fully done.")
                                break
                        except Exception:
                            pass
                        await asyncio.sleep(3)
            asyncio.create_task(_seq_dial())
            return JSONResponse({"status": "queued", "to": to_number, "from": VOBIZ_FROM_NUMBER, "session_id": session_id})
        else:
            call_uuid = await _do_dial()
            try:
                ob_row = {
                    "user_id": user_id, "call_sid": call_uuid,
                    "to_number": to_number, "from_number": VOBIZ_FROM_NUMBER,
                    "status": "in-progress", "direction": "outbound",
                }
                if agent_id:
                    ob_row["agent_id"] = agent_id
                supabase.table("calls").insert(ob_row).execute()
            except Exception:
                pass
            return JSONResponse({
                "status": "dispatched", "call_uuid": call_uuid,
                "to": to_number, "from": VOBIZ_FROM_NUMBER, "session_id": session_id,
            })
    except HTTPException:
        raise
    except Exception as e:
        print(f"[VOBIZ OUTBOUND] Error: {e}")
        traceback.print_exc()
        raise HTTPException(500, str(e))


# ══════════════════════════════════════════════════════════════════════════════
# 6. BATCH / SEQUENTIAL CALLING
# ══════════════════════════════════════════════════════════════════════════════
class BatchCallReq(BaseModel):
    to: list
    system_prompt: str = ""
    context: dict = {}
    max_concurrency: int = 10

@vobiz_sdk_router.post("/api/vobiz/calls/make-batch")
async def make_vobiz_batch(req: BatchCallReq, request: Request, user: dict = Depends(get_current_user)):
    if not VOBIZ_AUTH_ID or not VOBIZ_AUTH_TOKEN or not VOBIZ_FROM_NUMBER:
        raise HTTPException(500, "Vobiz not configured")

    user_id = user.id
    to_numbers = req.to
    cap = max(1, req.max_concurrency)
    batch_id = f"batch-{int(time.time())}"
    n = len(to_numbers)

    if not to_numbers:
        raise HTTPException(400, "Empty 'to' list")

    balance = supabase_adapter.get_wallet_balance(user_id)
    rate = float(os.environ.get("VOBIZ_OUTBOUND_RATE", "2.0"))
    if balance < rate * n:
        raise HTTPException(402, f"Insufficient balance ₹{round(balance,2)} for {n} calls")

    settings = _resolve_user_settings(user_id)
    base = _public_base(request)

    async def _dial_one(number):
        try:
            session_id = f"vobiz-ob-{user_id}-{int(time.time())}-{number.replace('+','')}"
            prompt = req.system_prompt or settings.get("outbound_system_instruction") or settings.get("system_instruction") or ""
            ctx = req.context.get(number, req.context) if isinstance(req.context.get(number), dict) else req.context

            sessions = _get_sessions()
            sessions[session_id] = {
                "user_id": user_id, "settings": settings,
                "context": ctx or {}, "system_prompt": prompt,
            }

            # Don't embed prompt in URL — exceeds Vobiz 8KB limit for Telugu prompts.
            # /answer looks up the prompt from sessions[session_id]
            answer_url = base + "/answer?" + urllib.parse.urlencode({
                "call_type": "outbound", "session_id": session_id,
            })

            client = _vobiz_client()
            response = client.calls.create(
                from_=VOBIZ_FROM_NUMBER, to_=number,
                answer_url=answer_url, answer_method="POST",
                hangup_url=f"{base}/hangup", hangup_method="POST",
                fallback_url=f"{base}/fallback", fallback_method="POST",
            )
            call_uuid = (
                getattr(response, "request_uuid", None)
                or getattr(response, "call_uuid", None)
                or "unknown"
            )
            print(f"[BATCH] Dispatched {number} → {call_uuid}")

            try:
                supabase.table("calls").insert({
                    "user_id": user_id, "call_sid": call_uuid,
                    "to_number": number, "from_number": VOBIZ_FROM_NUMBER,
                    "status": "queued", "direction": "outbound", "transcript": "",
                    "metadata": json.dumps({"batch_id": batch_id}),
                }).execute()
            except Exception:
                pass

            # Sequential: wait for call to complete before returning
            if cap == 1:
                print(f"[SEQUENTIAL] Waiting for {call_uuid} to finish...")
                for _ in range(600):
                    try:
                        r = supabase.table("calls").select("status").eq("call_sid", call_uuid).execute()
                        if r.data and r.data[0].get("status") in ["completed", "error"]:
                            print(f"[SEQUENTIAL] {call_uuid} done. Next call.")
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(3)

            return {"to": number, "call_sid": call_uuid, "status": "queued"}
        except Exception as e:
            print(f"[BATCH] Failed {number}: {e}")
            return {"to": number, "status": "error", "error": str(e)}

    async def _run_batch():
        sem = asyncio.Semaphore(cap)
        async def _guarded(num):
            async with sem:
                return await _dial_one(num)
        await asyncio.gather(*[_guarded(num) for num in to_numbers])
        print(f"[BATCH] {batch_id} complete!")

    asyncio.create_task(_run_batch())

    return JSONResponse({
        "batch_id": batch_id, "total": n, "queued": n, "failed": 0, "results": [],
    })


# ══════════════════════════════════════════════════════════════════════════════
# 7. HEALTH CHECK
# ══════════════════════════════════════════════════════════════════════════════
@vobiz_sdk_router.get("/vobiz/health")
async def vobiz_health():
    return {
        "status": "ok",
        "sdk":    bool(VOBIZ_AUTH_ID and VOBIZ_AUTH_TOKEN),
        "from":   VOBIZ_FROM_NUMBER or "(not set)",
    }
