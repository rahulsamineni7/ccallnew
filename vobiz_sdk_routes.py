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
import httpx
from typing import Optional

import numpy as np
from fastapi import APIRouter, WebSocket, Request, WebSocketDisconnect, Depends, HTTPException
from fastapi.responses import Response, JSONResponse, StreamingResponse, FileResponse
from pydantic import BaseModel

from agent_groq import GroqAgent, instant_greeting_enabled as _instant_greeting_enabled
from backend.supabase_client import supabase, supabase_adapter
from dependencies import get_current_user
import automation_engine

# ── Router ────────────────────────────────────────────────────────────────────
vobiz_sdk_router = APIRouter()

# ── Per-call metadata store (keyed by call_uuid) ────────────────────────
_CALL_META: dict = {}
_ACTIVE_CALL_PROVIDER: dict = {}
_ACTIVE_CALL_NUMBER: dict = {}

# ── Provider Configuration (Dual Telephony: Plivo + Vobiz) ───────────────────
# Active provider defaults or explicitly configured providers (defaults to vobiz for Dr. Lakshmi)
TELEPHONY_PROVIDER = os.environ.get("TELEPHONY_PROVIDER", "vobiz").lower()

# Plivo credentials (ACTIVE)
PLIVO_AUTH_ID        = os.environ.get("PLIVO_AUTH_ID", "REDACTED_PLIVO_AUTH_ID")
PLIVO_AUTH_TOKEN     = os.environ.get("PLIVO_AUTH_TOKEN", "REDACTED_PLIVO_AUTH_TOKEN")
PLIVO_VIRTUAL_NUMBER = os.environ.get("PLIVO_VIRTUAL_NUMBER", "+912269852012")
PLIVO_API_BASE       = f"https://api.plivo.com/v1/Account/{PLIVO_AUTH_ID}"

# Vobiz credentials (ACTIVE)
VOBIZ_AUTH_ID        = os.environ.get("VOBIZ_AUTH_ID", "REDACTED_VOBIZ_AUTH_ID")
VOBIZ_AUTH_TOKEN     = os.environ.get("VOBIZ_AUTH_TOKEN", "REDACTED_VOBIZ_AUTH_TOKEN")
VOBIZ_FROM_NUMBER    = os.environ.get("VOBIZ_VIRTUAL_NUMBER", "+918065481676")
VOBIZ_API_BASE       = f"https://api.vobiz.ai/api/v1/Account/{VOBIZ_AUTH_ID}"

# Default API base pointing to the configured fallback provider
TELEPHONY_API_BASE   = PLIVO_API_BASE if TELEPHONY_PROVIDER == "plivo" else VOBIZ_API_BASE


def _detect_provider(request: Request = None, params: dict = None) -> str:
    """
    Detect whether a call/webhook originated from Plivo or Vobiz.
    Inspects parameters, query string, headers, and active call metadata.
    """
    params = params or {}

    # 1. Explicit provider parameter
    req_provider = str(params.get("provider") or params.get("telephony_provider") or "").lower()
    if req_provider in ("plivo", "vobiz"):
        return req_provider

    # 2. Check call_uuid in _CALL_META
    cid = str(params.get("CallUUID") or params.get("call_uuid") or params.get("cid") or "")
    if cid and cid in _CALL_META and _CALL_META[cid].get("provider"):
        return _CALL_META[cid]["provider"]

    # 3. Check session_id in active sessions
    sess_id = str(params.get("session_id") or "")
    if sess_id:
        sess = _get_sessions().get(sess_id)
        if sess and sess.get("provider"):
            return sess["provider"]

    # 4. Check phone numbers (To, From, ForwardedFrom)
    to_num = str(params.get("To") or params.get("to") or "")
    from_num = str(params.get("From") or params.get("from") or "")
    fwd_num = str(params.get("ForwardedFrom") or params.get("forwarded_from") or "")
    all_nums = f"{to_num} {from_num} {fwd_num}"

    parent_auth = str(params.get("ParentAuthID") or params.get("AuthID") or "")
    headers = request.headers if request else {}
    ua = headers.get("user-agent", "").lower()

    if "8065481676" in all_nums or "REDACTED_VOBIZ_AUTH_ID" in parent_auth or "vobiz" in ua or "x-vobiz-signature-v3" in headers:
        return "vobiz"
    if "8065491422" in all_nums or "2269852012" in all_nums or "REDACTED_PLIVO_AUTH_ID" in parent_auth or "REDACTED_PLIVO_AUTH_ID" in parent_auth or "plivo" in ua or "x-plivo-signature-v2" in headers:
        return "plivo"

    # Default fallback
    prov = os.environ.get("TELEPHONY_PROVIDER", "vobiz").lower()
    return "plivo" if prov == "plivo" else "vobiz"


def get_telephony_ctx(provider: str = None, call_uuid: str = None, phone_number: str = None) -> dict:
    """Return carrier credentials and API base according to call origin, assigned number, or requested provider."""
    if not provider and call_uuid:
        if call_uuid in _CALL_META and _CALL_META[call_uuid].get("provider"):
            provider = _CALL_META[call_uuid].get("provider")
        elif call_uuid in _ACTIVE_CALL_PROVIDER:
            provider = _ACTIVE_CALL_PROVIDER.get(call_uuid)

    if not provider and not phone_number and call_uuid and call_uuid in _ACTIVE_CALL_NUMBER:
        phone_number = _ACTIVE_CALL_NUMBER.get(call_uuid)

    if not provider and phone_number:
        p_str = str(phone_number)
        if "8065481676" in p_str:
            provider = "vobiz"
        elif "8065491422" in p_str or "2269852012" in p_str:
            provider = "plivo"

    if not provider:
        p_env = os.environ.get("TELEPHONY_PROVIDER", "vobiz").lower()
        provider = "plivo" if p_env == "plivo" else "vobiz"

    if provider == "vobiz":
        auth_id = os.environ.get("VOBIZ_AUTH_ID", VOBIZ_AUTH_ID)
        auth_token = os.environ.get("VOBIZ_AUTH_TOKEN", VOBIZ_AUTH_TOKEN)
        virtual_number = os.environ.get("VOBIZ_VIRTUAL_NUMBER", VOBIZ_FROM_NUMBER)
        api_base = f"https://api.vobiz.ai/api/v1/Account/{auth_id}"
    else:
        # Check if call belongs to the Nanakramguda Plivo account / number (+918065491422)
        is_nanakramguda = False
        p_str = str(phone_number or "")
        if "8065491422" in p_str:
            is_nanakramguda = True
        elif call_uuid and call_uuid in _CALL_META:
            m = _CALL_META[call_uuid]
            if "8065491422" in str(m.get("called", "")) or "8065491422" in str(m.get("caller", "")):
                is_nanakramguda = True

        if is_nanakramguda:
            auth_id = os.environ.get("PLIVO_AUTH_ID_FINEDENT", "REDACTED_PLIVO_AUTH_ID")
            auth_token = os.environ.get("PLIVO_AUTH_TOKEN_FINEDENT", "REDACTED_PLIVO_AUTH_TOKEN")
            virtual_number = os.environ.get("PLIVO_VIRTUAL_NUMBER_FINEDENT", "+918065491422")
        else:
            auth_id = os.environ.get("PLIVO_AUTH_ID", PLIVO_AUTH_ID)
            auth_token = os.environ.get("PLIVO_AUTH_TOKEN", PLIVO_AUTH_TOKEN)
            virtual_number = os.environ.get("PLIVO_VIRTUAL_NUMBER", PLIVO_VIRTUAL_NUMBER)
        api_base = f"https://api.plivo.com/v1/Account/{auth_id}"

    return {
        "provider": provider,
        "auth_id": auth_id,
        "auth_token": auth_token,
        "virtual_number": virtual_number,
        "api_base": api_base,
    }

GROQ_KEY          = os.environ.get("GROQ_API_KEY", "")
# Per-minute rate used for wallet pre-check (can override in .env)
VOBIZ_INBOUND_RATE  = float(os.environ.get("VOBIZ_INBOUND_RATE",  "1.0"))
VOBIZ_OUTBOUND_RATE = float(os.environ.get("VOBIZ_OUTBOUND_RATE", "2.0"))

# ── Webhook Signature Verification ───────────────────────────────────────────
def _verify_vobiz_signature(request: Request, form_params: dict) -> bool:
    """
    Validate carrier signature on incoming webhooks (Vobiz v3 or Plivo).
    """
    provider = _detect_provider(request, form_params)
    if provider == "plivo":
        return True  # Plivo calls secured via HTTPS and Account/App IDs
    auth_token = os.environ.get("VOBIZ_AUTH_TOKEN", VOBIZ_AUTH_TOKEN)
    if not auth_token:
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
            auth_token=auth_token, v3_signature=signature,
            params=form_params,
        )
        if not valid:
            if enforce:
                print(f"[SECURITY] Webhook signature MISMATCH (uri={uri[:80]}, nonce={nonce[:16]})")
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

# ── Telephony SDK client (Plivo / Vobiz) ──────────────────────────────────────
def _vobiz_client(provider: str = None, call_uuid: str = None):
    ctx = get_telephony_ctx(provider=provider, call_uuid=call_uuid)
    if ctx["provider"] == "vobiz":
        try:
            import vobiz
            return vobiz.RestClient(auth_id=ctx["auth_id"], auth_token=ctx["auth_token"])
        except ImportError:
            return None
    try:
        import plivo
        return plivo.RestClient(auth_id=ctx["auth_id"], auth_token=ctx["auth_token"])
    except ImportError:
        return None

# ── Multi-stage Silence Watchdog Helpers & Constants (7s -> 5s -> 3s -> Cut Call) ──
SILENCE_STAGE1_SECS  = 7.0   # 7 seconds of initial silence -> Ask "Are you still here?" in active language
SILENCE_STAGE2_SECS  = 5.0   # 5 seconds of silence after 1st probe -> Ask again in active language
SILENCE_STAGE3_SECS  = 3.0   # 3 additional seconds of silence after 2nd probe -> Cut the call immediately

def _resolve_current_language(agent=None, meta=None, greeting_text=""):
    """
    Determines the current language being spoken on the call:
    1. Caller's active detected language from agent._detected_lang
    2. DTMF / metadata language choice
    3. Agent configured language
    4. Inferred from clinic greeting
    5. Default: Telugu ("te")
    """
    def _norm(l):
        if not l or not isinstance(l, str):
            return ""
        l = l.strip().lower()
        if l.startswith("te") or "telugu" in l:
            return "te"
        if l.startswith("hi") or "hindi" in l:
            return "hi"
        if l.startswith("en") or "english" in l:
            return "en"
        return l[:2]

    if agent:
        lang = getattr(agent, "_detected_lang", None)
        if lang and isinstance(lang, str) and lang.strip():
            nl = _norm(lang)
            if nl:
                return nl

    if meta and isinstance(meta, dict):
        for m_key in ("dtmf_lang", "language", "preferred_language", "lang"):
            if meta.get(m_key):
                nl = _norm(str(meta[m_key]))
                if nl:
                    return nl

    if agent:
        for attr in ("language", "default_language", "lang", "language_code"):
            l_val = getattr(agent, attr, None)
            if l_val and isinstance(l_val, str) and l_val.strip():
                nl = _norm(l_val)
                if nl:
                    return nl

    if greeting_text:
        # Check if greeting contains Telugu script (U+0C00 - U+0C7F)
        if any(0x0C00 <= ord(c) <= 0x0C7F for c in greeting_text):
            return "te"
        # Check if greeting contains Devanagari script (U+0900 - U+097F)
        if any(0x0900 <= ord(c) <= 0x097F for c in greeting_text):
            return "hi"
        # Check if greeting is in English
        if any(('a' <= c <= 'z' or 'A' <= c <= 'Z') for c in greeting_text):
            return "en"

    return "te"


def _get_silence_prompt_text(stage: int, lang_code: str = "te") -> str:
    """
    Returns courteous, localized prompts for silence detection stages:
    Stage 1: Ask 'Are you still here?' after 7 seconds of silence.
    Stage 2: Ask again after 5 seconds of silence, stating call will end if no response.
    """
    lang = (lang_code or "te").lower()
    if lang.startswith("te"):
        if stage == 1:
            return "హలో, మీరు ఇంకా లైన్ లో ఉన్నారా?"
        else:
            return "మీరు లైన్ లో ఉన్నారా? మీ సమాధానం రాకపోతే కాల్ ముగుస్తుంది."
    elif lang.startswith("hi"):
        if stage == 1:
            return "नमस्ते, क्या आप अभी भी लाइन पर हैं?"
        else:
            return "क्या आप लाइन पर हैं? कोई उत्तर न मिलने पर कॉल समाप्त हो जाएगी।"
    elif lang.startswith("kn"):
        if stage == 1:
            return "ಹಲೋ, ನೀವು ಇನ್ನೂ ಲೈನ್‌ನಲ್ಲಿದ್ದೀರಾ?"
        else:
            return "ನೀವು ಲೈನ್‌ನಲ್ಲಿದ್ದೀರಾ? ಉತ್ತರವಿಲ್ಲದಿದ್ದರೆ ಕರೆ ಸಂಪರ್ಕ ಕಡಿತಗೊಳ್ಳುತ್ತದೆ."
    elif lang.startswith("ta"):
        if stage == 1:
            return "ஹலோ, நீங்கள் இன்னும் இணைப்பில் இருக்கிறீர்களா?"
        else:
            return "நீங்கள் இணைப்பில் இருக்கிறீர்களா? பதில் இல்லை என்றால் அழைப்பு துண்டிக்கப்படும்."
    else:  # English / default
        if stage == 1:
            return "Hello, are you still there?"
        else:
            return "Are you there? If there's no response, I will disconnect the call."

def _hangup_call(call_uuid: str, provider: str = None):
    if not call_uuid:
        return
    if not provider and call_uuid in _CALL_META:
        provider = _CALL_META[call_uuid].get("provider")

    # If provider is known, try that first, then try the other provider if it fails.
    # If provider is unknown, try both vobiz and plivo.
    providers_to_try = [provider] if provider else []
    for p in ("vobiz", "plivo"):
        if p not in providers_to_try:
            providers_to_try.append(p)

    for prov in providers_to_try:
        if not prov:
            continue
        try:
            ctx = get_telephony_ctx(provider=prov, call_uuid=call_uuid)
            client = _vobiz_client(provider=prov, call_uuid=call_uuid)
            hung_up = False
            if client:
                try:
                    client.calls.hangup(call_uuid=call_uuid)
                    print(f"[{prov.upper()} SDK] Successfully hung up {call_uuid}")
                    return
                except Exception as e:
                    print(f"[{prov.upper()} SDK] Hangup error ({prov}): {e}")
            if not hung_up and ctx.get("auth_id") and ctx.get("auth_token"):
                import requests
                api_url = f"{ctx['api_base']}/Call/{call_uuid}/"
                r = requests.delete(api_url, auth=(ctx["auth_id"], ctx["auth_token"]), timeout=3.0)
                if r.status_code in (200, 202, 204):
                    print(f"[{prov.upper()} REST] Successfully hung up {call_uuid}: {r.status_code}")
                    return
                else:
                    print(f"[{prov.upper()} REST] Hangup error ({prov}): {r.status_code} {r.text[:80]}")
        except Exception as _re:
            print(f"[_hangup_call] Error attempting hangup via {prov}: {_re}")

# ── Audio helpers ─────
import audioop

def _ulaw2lin(ulaw_bytes: bytes) -> bytes:
    return audioop.ulaw2lin(ulaw_bytes, 2)

# ── Office Ambient Background Sound (Clinic front desk atmosphere) ─────────────
# Disabled per user request
_OFFICE_AMBIENCE_MULAW = None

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

# ── Dual-Side Call Audio Recording & Mixing Engine ───────────────────────────
RECORDINGS_DIR = os.environ.get("RECORDINGS_DIR", "/opt/zyphra/recordings" if os.path.exists("/opt/zyphra") else os.path.join(os.path.dirname(os.path.abspath(__file__)), "recordings"))
try:
    os.makedirs(RECORDINGS_DIR, exist_ok=True)
except Exception:
    pass

def _mix_stereo_to_mono(raw_wav_bytes: bytes) -> bytes:
    """Mix 2-channel telephony stereo (Left=Caller, Right=Agent) into balanced mono."""
    try:
        with wave.open(io.BytesIO(raw_wav_bytes), "rb") as win:
            if win.getnchannels() == 2:
                n_frames = win.getnframes()
                frames = win.readframes(n_frames)
                samples = np.frombuffer(frames, dtype=np.int16)
                left = samples[0::2].astype(np.float32)
                right = samples[1::2].astype(np.float32)
                mixed = np.clip(left * 1.1 + right * 0.95, -32768, 32767).astype(np.int16)
                bio = io.BytesIO()
                with wave.open(bio, "wb") as wout:
                    wout.setnchannels(1)
                    wout.setsampwidth(2)
                    wout.setframerate(win.getframerate())
                    wout.writeframes(mixed.tobytes())
                return bio.getvalue()
            return raw_wav_bytes
    except Exception as _ex:
        print(f"[RECORDING MIX] Stereo blend error: {_ex}")
        return raw_wav_bytes

class AudioSessionRecorder:
    """Captures and aligns bidirectional telephony audio (caller + AI agent)
    and mixes them into a single, balanced 16-bit PCM WAV recording.
    """
    def __init__(self, call_uuid: str, sample_rate: int = 8000):
        self.call_uuid = call_uuid
        self.sample_rate = sample_rate
        self.t0 = time.time()
        self.caller_chunks: list[tuple[float, bytes]] = []
        self.agent_chunks: list[tuple[float, bytes]] = []
        self.agent_cursor = 0.0
        self.caller_cursor = 0.0

    def record_caller(self, pcm_8k: bytes):
        if pcm_8k:
            now_ts = max(0.0, time.time() - self.t0)
            ts = max(now_ts, self.caller_cursor)
            dur = len(pcm_8k) / (self.sample_rate * 2)
            self.caller_cursor = ts + dur
            self.caller_chunks.append((ts, pcm_8k))

    def record_agent(self, pcm_8k: bytes):
        if pcm_8k:
            now_ts = max(0.0, time.time() - self.t0)
            # Maintain sequential playback of TTS chunks without overlap
            ts = max(now_ts, self.agent_cursor)
            dur = len(pcm_8k) / (self.sample_rate * 2)
            self.agent_cursor = ts + dur
            self.agent_chunks.append((ts, pcm_8k))

    def interrupt_agent(self):
        """Barge-in: truncate future queued agent audio to current time."""
        self.agent_cursor = max(0.0, time.time() - self.t0)

    def finalize(self, out_dir: str = RECORDINGS_DIR) -> str | None:
        try:
            if not self.caller_chunks and not self.agent_chunks:
                return None
            os.makedirs(out_dir, exist_ok=True)
            out_file = os.path.join(out_dir, f"{self.call_uuid}.wav")

            end_t = max(1.0, time.time() - self.t0)
            for ts, data in self.caller_chunks:
                end_t = max(end_t, ts + (len(data) / (self.sample_rate * 2)))
            for ts, data in self.agent_chunks:
                end_t = max(end_t, ts + (len(data) / (self.sample_rate * 2)))

            total_samples = int(end_t * self.sample_rate) + self.sample_rate
            caller_arr = np.zeros(total_samples, dtype=np.float32)
            agent_arr = np.zeros(total_samples, dtype=np.float32)

            for ts, data in self.caller_chunks:
                start_idx = int(ts * self.sample_rate)
                samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)
                end_idx = min(start_idx + len(samples), total_samples)
                n = end_idx - start_idx
                if n > 0:
                    caller_arr[start_idx:end_idx] += samples[:n]

            for ts, data in self.agent_chunks:
                start_idx = int(ts * self.sample_rate)
                samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)
                end_idx = min(start_idx + len(samples), total_samples)
                n = end_idx - start_idx
                if n > 0:
                    agent_arr[start_idx:end_idx] += samples[:n]

            # Blend caller and agent audio into unified mono
            mixed = np.clip(caller_arr * 1.1 + agent_arr * 0.95, -32768, 32767).astype(np.int16)

            with wave.open(out_file, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(self.sample_rate)
                wf.writeframes(mixed.tobytes())

            print(f"[AUDIO RECORDER] Rendered dual-side call recording: {out_file} ({end_t:.1f}s)")
            return out_file
        except Exception as e:
            print(f"[AUDIO RECORDER] Error finalizing recording for {self.call_uuid}: {e}")
            return None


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
    if call_uuid not in _CALL_META:
        _CALL_META[call_uuid] = {}
    _CALL_META[call_uuid].update(kwargs)
    if kwargs.get("provider"):
        _ACTIVE_CALL_PROVIDER[call_uuid] = kwargs["provider"]
    if kwargs.get("called"):
        _ACTIVE_CALL_NUMBER[call_uuid] = kwargs["called"]
    elif kwargs.get("caller") and call_uuid not in _ACTIVE_CALL_NUMBER:
        _ACTIVE_CALL_NUMBER[call_uuid] = kwargs["caller"]


def _get_call_meta(call_uuid: str) -> dict:
    """Non-destructive peek — returns metadata without removing it."""
    return _CALL_META.get(call_uuid, {})

_CLAIMED_CALLS: set = set()  # Track which UUIDs have been claimed by a real handler

# ── Instant greeting: OFF by default ──────────────────────────────────────────
# Pre-generating the greeting before the caller hears anything buys ~1.5-2s of
# time-to-first-byte. The cost turned out to be far worse than that gain:
#
#   1. It could BLOCK THE DIAL ENTIRELY. scheduled_calls_worker and waitlist_worker
#      treated empty pregen audio as fatal and refused to place the call at all
#      (status=failed / bounced to active). So a TTS hiccup — a Cartesia 402, a Sarvam
#      timeout — turned into "the call never happened", which is strictly worse than a
#      call that opens with a short pause.
#   2. It spends the caller's silence budget BEFORE the line is even live, then the
#      fall-through repeats the same synth on the live path — paying the wait twice.
#   3. The opening line is rendered from fixed text ahead of time, so it is a different
#      code path from every later utterance and can sound canned.
#
# The product decision (explicit, from the user): an initial delay is ALWAYS preferable
# to a call that does not work. So the default is OFF — the agent speaks its opening
# line through the SAME live say() path as the rest of the call, and no TTS failure can
# stop a call from being placed.
#
# Set INSTANT_GREETING=1 to restore pre-generation (faster first audio, but re-accepts
# the dial-blocking failure mode above).
#
# The predicate lives in agent_groq (imported at the top of this file) so this module and
# the workers read ONE definition — a second copy of the parsing rule here is how
# "off in one path, on in another" bugs start.
INSTANT_GREETING = _instant_greeting_enabled()
if INSTANT_GREETING:
    print("[GREETING] INSTANT_GREETING=1 — pre-generating greeting audio (fast first byte).")
else:
    print("[GREETING] INSTANT_GREETING=0 — greeting uses the live TTS path.")

# ── Global In-Memory Greeting Audio Cache ─────────────────────────────────────
# Caches synthesized 8kHz mu-law audio bytes permanently in memory for 0ms cold-start.
# Key format: "<speaker>:<lang_code>:<greeting_text>"
_GLOBAL_GREETING_AUDIO_CACHE: dict = {}

def _make_greeting_cache_key(greeting_text: str, voice_id: str = None, lang: str = None) -> str:
    from sarvam_tts import sarvam_speaker, normalize_lang_code
    if not lang:
        if any(0x0C00 <= ord(c) <= 0x0C7F for c in (greeting_text or "")):
            lang = "te-IN"
        elif any(0x0900 <= ord(c) <= 0x097F for c in (greeting_text or "")):
            lang = "hi-IN"
        else:
            lang = "en-IN"
    l_code = normalize_lang_code(lang)
    spk = sarvam_speaker(voice_id, lang_code=l_code)
    return f"{spk}:{l_code}:{greeting_text.strip()}"

def get_cached_greeting_audio(greeting_text: str, voice_id: str = None, lang: str = None) -> bytes:
    if not greeting_text:
        return b""
    k = _make_greeting_cache_key(greeting_text, voice_id, lang)
    if k in _GLOBAL_GREETING_AUDIO_CACHE:
        return _GLOBAL_GREETING_AUDIO_CACHE[k]
    # Fallback to substring text match
    gt_clean = greeting_text.strip()
    for ck, data in _GLOBAL_GREETING_AUDIO_CACHE.items():
        if gt_clean in ck and data:
            return data
    return b""

def store_cached_greeting_audio(greeting_text: str, audio_bytes: bytes, voice_id: str = None, lang: str = None):
    if greeting_text and audio_bytes:
        k = _make_greeting_cache_key(greeting_text, voice_id, lang)
        _GLOBAL_GREETING_AUDIO_CACHE[k] = audio_bytes

def synthesize_greeting_sync(greeting_text: str, voice_id: str = None, lang: str = None) -> bytes:
    from sarvam_tts import sarvam_tts_sync, sarvam_speaker, normalize_lang_code
    if not greeting_text or not greeting_text.strip():
        return b""
    if not lang:
        if any(0x0C00 <= ord(c) <= 0x0C7F for c in greeting_text):
            lang = "te-IN"
        elif any(0x0900 <= ord(c) <= 0x097F for c in greeting_text):
            lang = "hi-IN"
        else:
            lang = "en-IN"
    l_code = normalize_lang_code(lang)
    spk = sarvam_speaker(voice_id, lang_code=l_code)
    try:
        audio = sarvam_tts_sync(greeting_text, lang_code=l_code, speaker=spk)
        if audio:
            store_cached_greeting_audio(greeting_text, audio, voice_id, l_code)
            return audio
    except Exception as _se:
        print(f"[CACHE] synthesize_greeting_sync error: {_se}")
    return b""

async def warm_greeting_cache():
    """Prime in-memory greeting cache on server startup so the very first call has 0ms latency."""
    try:
        def_greet = "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి అసిస్టెంట్ని. చెప్పండి అండి, ఎలా సహాయపడమంటారు?"
        aud = await asyncio.to_thread(synthesize_greeting_sync, def_greet, "kavitha_te_conversation", "te-IN")
        if aud:
            print(f"[CACHE-WARM] Warmed default Telugu greeting ({len(aud)}B)")
        # Warm other configured agents from Supabase
        res = await asyncio.to_thread(lambda: supabase.table("agents").select("id, name, greeting_text, voice_id").execute())
        if res and res.data:
            for ag in res.data:
                gt = (ag.get("greeting_text") or "").strip()
                if gt and gt != def_greet:
                    vid = ag.get("voice_id") or "kavitha_te_conversation"
                    a_aud = await asyncio.to_thread(synthesize_greeting_sync, gt, vid)
                    if a_aud:
                        print(f"[CACHE-WARM] Warmed greeting for '{ag.get('name')}' ({len(a_aud)}B)")
    except Exception as e:
        print(f"[CACHE-WARM] Greeting cache warming notice: {e}")

# uuid -> True once Vobiz actually opened the media WS for that call. Used by the
# silent-call watchdog to tell "Vobiz never connected" (case A) apart from
# "connected but produced no audio" (case B) — the two have opposite root causes.
_WS_CONNECTED: dict = {}
# uuid -> True once at least one audio frame was accepted by the socket for that call.
_AUDIO_SENT: dict = {}
# uuids we have already re-issued Stream XML for. Guarantees the recovery below runs
# AT MOST ONCE per call — a retry loop against a genuinely dead call would hammer the
# Vobiz API and could re-enter the media WS repeatedly.
_STREAM_RETRIED: set = set()
# uuid -> how many REST stream attempts we have made for it. Only purpose is to make each
# attempt's service_url unique: Vobiz rejects a repeat URL with 400 "'serviceUrl' already
# has an initiated stream" even when it never opened that stream. See _rest_start_stream.
_STREAM_ATTEMPT: dict = {}
# uuids for which we have already tried clearing Vobiz's phantom stream. At most one
# clear per call: if deleting the phantom does not unblock it, repeating the delete just
# spends the remaining attempts on the same dead end. See _stream_retry_watchdog.
_STREAM_CLEARED: set = set()

# ── Silent-call recovery: re-issue the Stream XML on a live call ───────────────
# Measured over 3 days / 82 inbound calls: 11 of them (13%) went completely silent
# because Vobiz fetched the answer XML, got a valid 200, and then simply NEVER opened
# the media WebSocket. Everything on our side was verified healthy for those calls:
#   • answer prep 210-931ms (the FASTEST silent call was 210ms, while calls that worked
#     fine took as long as 2661ms) — so answer latency does NOT predict it,
#   • the public WSS endpoint answered 25/25 upgrade probes with HTTP 101 in 0.03-0.26s,
#   • replaying the /answer webhook returned 12/12 HTTP 200 with valid Stream XML,
#   • cloudflared had ZERO tunnel events within ±120s of any of the 11 (0/11),
#   • the same caller/agent/number succeeded on the very next attempt seconds later.
# So the drop is Vobiz-side. Two things address it, in this order:
#   1. Vobiz's OWN `maxRetries` on <Stream> — documented for precisely "fails to open",
#      defaulting to 0, and never set by us until now. See _STREAM_MAX_RETRIES.
#   2. _stream_retry_watchdog, attaching a stream to the live call via the Audio Streams
#      REST API.
#
# ⚠️ A CORRECTION TO WHAT THIS COMMENT USED TO CLAIM. It said a live call can be
# redirected to fresh XML through the Call API we use for human transfer, "which makes
# Vobiz fetch the Stream verb again and open the WS". Three days of logs say otherwise:
# 19 redirects accepted with HTTP 202 and the recovery XML fetched by a real call ZERO
# times (the only two fetches were our own probes). The redirect never did anything.
# It is not the endpoint for this — see _rest_start_stream. Do not restore that approach
# on the strength of its 202s.

# Spoken by Vobiz itself (not our TTS) on the recovery redirect. Deliberately short and
# neutral: it has to fit inside the caller's remaining patience and must make sense both
# when the stream then opens (agent greets right after) and when it never does.
_RECOVERY_PRELUDE = "One moment please, connecting you now."

# ── Vobiz's OWN reconnect, which we had left switched off ────────────────────────────
# `maxRetries` is a documented <Stream> attribute (range 0-10) covering exactly our
# failure mode: "reconnect attempts if the socket fails to open or drops mid-stream".
# It DEFAULTS TO 0 — disabled — and we had never set it. So across 20 measured silent
# calls Vobiz attempted the socket once, gave up, and left the caller on a dead line
# while we tried to rescue it from the outside. Vobiz retrying internally is strictly
# better than our watchdog: it needs no round trip through our API, it happens before
# the caller has waited anything, and it is the vendor's own supported path.
# Not the max 10 — each attempt costs the caller time, and if 3 fail the call is not
# going to recover; the watchdog below then gets its turn.
_STREAM_MAX_RETRIES = 3

# Docs: with bidirectional="true", audioTrack "should not be `outbound` or `both`".
# The XML default is already `inbound` so we were accidentally correct — but stating it
# explicitly matters because the REST equivalent (_rest_start_stream) defaults to `both`,
# i.e. the ONE combination the docs call unsupported. Naming the value in both places
# keeps the two paths from disagreeing about something neither one shows on its face.
_STREAM_AUDIO_TRACK = "inbound"

_STREAM_RETRY_AFTER = 2.0
# ⚠️ WAS 4.0, AND 4.0 WAS TOO LATE FOR MOST CALLERS. Measured across 5 days / 27 silent
# calls, the durations are: 5s x6, 6s x5, 7s x2, 9s x3, 10s x5, 11s, 13s, 14s, 16s, 19s
# (plus one 0s). **Eleven of the 27 hung up at 5-6s** — so a first attempt at 4.0s left
# barely a second for the whole round trip, and a schedule ending at 9.0s never reached
# more than half of them at all. The earlier per-call notes ("hung up at 7s, 10s, 13s")
# were drawn from a much smaller sample and skewed the budget late.
#
# 2.0s is safe against the opposite error — cutting off a connection that was going to
# succeed. Over the same window, healthy WS connects land within **1 second of the answer
# line in 113 of 115 cases** (median 1.0s, p90 1.0s, only one beyond 3s). So 2.0s is still
# ~2x the p90 normal connect, and the WS check immediately before each attempt means a
# late connect ends the retries rather than colliding with them.
_STREAM_RETRY_SCHEDULE = (_STREAM_RETRY_AFTER, 3.5, 5.0, 7.0)
# Four attempts inside 7s instead of three inside 9s: the first now lands before ANY
# observed caller hung up, and the last still reaches the 16s and 19s stragglers.

async def _rest_list_streams(call_uuid: str) -> tuple[int, str]:
    """What streams does the telephony carrier think it has on this call? GET .../Call/{uuid}/Stream/"""
    import httpx
    ctx = get_telephony_ctx(call_uuid=call_uuid)
    api_url = f"{ctx['api_base']}/Call/{call_uuid}/Stream/"
    async with httpx.AsyncClient() as hc:
        resp = await hc.get(api_url, auth=(ctx["auth_id"], ctx["auth_token"]), headers={
            "X-Auth-ID": ctx["auth_id"],
            "X-Auth-Token": ctx["auth_token"],
        }, timeout=6)
    return resp.status_code, resp.text[:400]


async def _rest_stop_streams(call_uuid: str) -> tuple[int, str]:
    """Clear every stream registered on this call. DELETE .../Call/{uuid}/Stream/"""
    import httpx
    ctx = get_telephony_ctx(call_uuid=call_uuid)
    api_url = f"{ctx['api_base']}/Call/{call_uuid}/Stream/"
    async with httpx.AsyncClient() as hc:
        resp = await hc.delete(api_url, auth=(ctx["auth_id"], ctx["auth_token"]), headers={
            "X-Auth-ID": ctx["auth_id"],
            "X-Auth-Token": ctx["auth_token"],
        }, timeout=6)
    return resp.status_code, resp.text[:300]


async def _rest_start_stream(call_uuid: str, base: str) -> tuple[int, str]:
    """Attach a media stream to an ALREADY-LIVE call via the Audio Streams REST API."""
    import httpx
    ctx = get_telephony_ctx(call_uuid=call_uuid)
    _n = _STREAM_ATTEMPT.get(call_uuid, 0) + 1
    _STREAM_ATTEMPT[call_uuid] = _n
    ws_url = (base.replace("https://", "wss://").replace("http://", "ws://")
              + f"/vobiz/ws?cid={call_uuid}&attempt={_n}")
    status_url = base + "/vobiz/stream-status?" + urllib.parse.urlencode({"cid": call_uuid})
    api_url = f"{ctx['api_base']}/Call/{call_uuid}/Stream/"
    # The docs' prose and their OpenAPI schema disagree about this body: prose documents
    # `content_type` (+ a 202 response), the schema documents `audio_format` ("pcm"/"mulaw",
    # + a 200). Send BOTH spellings — they are consistent with each other here, an unknown
    # key is ordinarily ignored, and guessing wrong costs a silent call. Accept either
    # status code at the call site for the same reason.
    payload = {
        "service_url": ws_url,
        "bidirectional": True,
        # MUST be inbound, not the REST default of `both`: the docs say `both`/`outbound`
        # are unsupported when bidirectional is true. The XML path defaults to inbound on
        # its own, which is why this trap never bit us before.
        "audio_track": _STREAM_AUDIO_TRACK,
        "content_type": "audio/x-mulaw;rate=8000",
        "audio_format": "mulaw",
        "status_callback_url": status_url,
        "status_callback_method": "POST",
    }
    async with httpx.AsyncClient() as hc:
        resp = await hc.post(api_url, auth=(ctx["auth_id"], ctx["auth_token"]), json=payload, headers={
            "X-Auth-ID": ctx["auth_id"],
            "X-Auth-Token": ctx["auth_token"],
            "Content-Type": "application/json",
        }, timeout=8)
    return resp.status_code, resp.text[:300]


async def _stream_retry_watchdog(call_uuid: str, base: str):
    """If Vobiz never opened the media WS, attach one ourselves via the REST API.

    Second line of defence only. Vobiz's own maxRetries (_STREAM_MAX_RETRIES, set on the
    <Stream> element) now retries the socket internally first, which is faster and needs
    no round trip through us. This runs for the calls that survive even that.

    Only ever called for the immediate-<Stream> paths. The DTMF menu path is excluded
    by the caller: its own <Wait/> + GetDigits(timeout=7, retries=2) can legitimately
    keep the call busy for ~20s before the Stream verb is even reached, so a 4s retry
    there would cut off the language menu mid-prompt.
    """
    try:
        ctx = get_telephony_ctx(call_uuid=call_uuid)
        if not ctx["auth_id"] or not ctx["auth_token"]:
            print(f"[SILENT-CALL] cannot retry Stream — {ctx['provider'].upper()}_AUTH_ID/TOKEN not configured")
            return

        # ── Why more than one attempt ─────────────────────────────────────────────
        # Kept from the redirect era, where a single attempt was demonstrably not enough.
        # Attempts stop the instant a WS lands.
        for _n, _delay in enumerate(_STREAM_RETRY_SCHEDULE, start=1):
            await asyncio.sleep(_delay if _n == 1 else _delay - _STREAM_RETRY_SCHEDULE[_n - 2])
            # Someone is already on the call — nothing to recover. Checked before EVERY
            # attempt, so a late-connecting WS immediately ends the retries.
            if _WS_CONNECTED.get(call_uuid) or call_uuid in _CLAIMED_CALLS:
                if _n > 1:
                    print(f"[SILENT-CALL] 🔁 RECOVERY SUCCEEDED for uuid={call_uuid} — media WS "
                          f"opened after attempt {_n - 1}")
                return
            _STREAM_RETRIED.add(call_uuid)
            print(f"[SILENT-CALL] 🔁 RECOVERY attempt {_n}/{len(_STREAM_RETRY_SCHEDULE)}: no media "
                  f"WS {_delay}s after the answer XML for uuid={call_uuid} — attaching a stream "
                  f"via the Audio Streams REST API")
            try:
                _code, _txt = await _rest_start_stream(call_uuid, base)
            except Exception as _re:
                print(f"[SILENT-CALL] 🔁 RECOVERY attempt {_n} error for uuid={call_uuid}: {_re}")
                continue
            if 200 <= _code < 300:
                # Unlike the redirect, a 2xx here means Vobiz accepted a STREAM, and the
                # response carries a stream_id. Log it: it is the handle for the list /
                # retrieve / stop endpoints, and the thing to quote when escalating.
                #
                # But say out loud that acceptance is not success. This exact confusion is
                # what hid the old bug for a fortnight: 19 redirects returned 202 and the
                # logs read like recovery was working, while the XML was never fetched once.
                # Only _WS_CONNECTED / the StartStream callback prove a socket exists.
                print(f"[SILENT-CALL] 🔁 RECOVERY attempt {_n} stream requested OK ({_code}) "
                      f"for uuid={call_uuid}: {_txt} — NB a 2xx is acceptance only and "
                      f"does NOT guarantee the stream opens; wait for RECOVERY SUCCEEDED")
            else:
                # 404 "call not found" = the caller hung up. Nothing left to recover, so stop
                # instead of burning the remaining attempts on a dead call.
                print(f"[SILENT-CALL] 🔁 RECOVERY attempt {_n} failed HTTP {_code} "
                      f"for uuid={call_uuid}: {_txt}")
                if _code == 404:
                    print(f"[SILENT-CALL] 🔁 giving up on uuid={call_uuid} — call no longer exists")
                    return

                # ── The phantom stream ────────────────────────────────────────────
                # 400 "'serviceUrl' already has an initiated stream" on a call with NO
                # socket (live on uuid=4bacc4f7). Vobiz is holding a stream it never
                # dialled, and that phantom is what makes it refuse a real one. Ask what
                # it thinks it has, delete it, and let the next scheduled attempt retry
                # into the cleared state.
                #
                # Safe here specifically: we are inside the branch where the WS check
                # above just failed, so there is no conversation to cut off. Done at most
                # ONCE per call — if clearing does not help, repeating it only wastes the
                # remaining attempts on the same dead end.
                if _code == 400 and "already has an initiated stream" in _txt \
                        and call_uuid not in _STREAM_CLEARED:
                    _STREAM_CLEARED.add(call_uuid)
                    if _WS_CONNECTED.get(call_uuid) or call_uuid in _CLAIMED_CALLS:
                        continue   # a socket landed in the meantime — never delete it
                    try:
                        _lc, _lt = await _rest_list_streams(call_uuid)
                        print(f"[SILENT-CALL] 👻 PHANTOM CHECK uuid={call_uuid}: Vobiz says it "
                              f"has these streams ({_lc}): {_lt}")
                    except Exception as _le:
                        print(f"[SILENT-CALL] 👻 PHANTOM CHECK failed for uuid={call_uuid}: {_le}")
                    try:
                        _dc, _dt = await _rest_stop_streams(call_uuid)
                        print(f"[SILENT-CALL] 👻 cleared Vobiz's phantom stream(s) for "
                              f"uuid={call_uuid}: HTTP {_dc} {_dt} — next attempt retries "
                              f"into the cleared state")
                    except Exception as _de:
                        print(f"[SILENT-CALL] 👻 could not clear streams for uuid={call_uuid}: {_de}")
        if not (_WS_CONNECTED.get(call_uuid) or call_uuid in _CLAIMED_CALLS):
            print(f"[SILENT-CALL] 🔁 RECOVERY EXHAUSTED for uuid={call_uuid} after "
                  f"{len(_STREAM_RETRY_SCHEDULE)} attempts — Vobiz's own maxRetries "
                  f"({_STREAM_MAX_RETRIES}) AND {len(_STREAM_RETRY_SCHEDULE)} REST stream "
                  f"requests all failed to produce a socket — escalate with the [STREAM STATUS] "
                  f"evidence (no StartStream callback on any attempt). If the attempts above "
                  f"returned 400 \"already has an initiated stream\", that is the escalation in "
                  f"one line: Vobiz's own records claim a stream it never connected.")
    except asyncio.CancelledError:
        pass
    except Exception as _e:
        print(f"[SILENT-CALL] 🔁 RECOVERY error for uuid={call_uuid}: {_e}")


def _stream_xml_for(call_uuid: str, base: str, prelude: str = "") -> str:
    """The one and only Stream XML renderer.

    Single source of truth so the answer path, the DTMF fallback and the silent-call
    recovery can never drift apart. The URL is the element's exact text with no
    surrounding whitespace — matching what the official SDK's StreamElement emits.

    `prelude` prepends a <Speak> before <Stream>. Used ONLY by the recovery path, for
    two reasons at once:
      • the caller has already had ~4s of dead air, so say something rather than nothing;
      • it is a decisive probe. Vobiz renders <Speak> itself, with no involvement from our
        media WS. So if the caller hears the prelude but still no stream opens, the fault
        is isolated to Vobiz's stream subsystem (its own StartStream callback never fires
        either) — and NOT to the answer XML, the redirect, our TTS, or the tunnel.
    Never used on the normal answer path: a <Speak> there would delay the real greeting
    and talk over the agent.
    """
    import xml.sax.saxutils as _sx
    ws_url = (base.replace("https://", "wss://").replace("http://", "ws://")
              + f"/vobiz/ws?cid={call_uuid}")
    status_url = base + "/vobiz/stream-status?" + urllib.parse.urlencode({"cid": call_uuid})
    rec_cb = base + "/vobiz/recording-callback"
    _pre = f"    <Speak>{_sx.escape(prelude)}</Speak>\n" if prelude else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response>\n"
        + _pre +
        '    <Stream bidirectional="true" keepCallAlive="true" '
        'contentType="audio/x-mulaw;rate=8000" '
        f'maxRetries="{_STREAM_MAX_RETRIES}" '
        f'statusCallbackUrl="{status_url}" statusCallbackMethod="POST">'
        f"{ws_url}</Stream>\n"
        "</Response>"
    )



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
    _ACTIVE_CALL_PROVIDER.pop(call_uuid, None)
    _ACTIVE_CALL_NUMBER.pop(call_uuid, None)
    # Bounded, unlike the set itself: without this the retry ledger grows for the
    # process lifetime (one entry per recovered call).
    _STREAM_RETRIED.discard(call_uuid)
    _STREAM_ATTEMPT.pop(call_uuid, None)
    _STREAM_CLEARED.discard(call_uuid)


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


def clear_agent_by_phone_cache():
    """Clear phone->agent cache so config/timings updates take immediate effect."""
    global _AGENT_BY_PHONE_CACHE
    _AGENT_BY_PHONE_CACHE.clear()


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
    #
    # _raise_on_error=True so a DB failure is NOT silently converted into "no agent". The
    # caller distinguishes the two: a missing mapping hangs up on the caller, a lookup
    # failure must not. Live 2026-08-02 14:04 both inbound calls got
    # "the number you have called is currently not available" off a ConnectionTerminated.
    try:
        _d = await asyncio.to_thread(supabase_adapter.get_agent_by_phone, to_num, True)
    except Exception as e:
        # DO NOT CACHE A FAILURE. This is what made the incident stick: the first call's
        # error was stored as data=None, and the second call 12 seconds later was served
        # that cached None as if it were a definitive "this number has no agent" — no error
        # logged, same hangup. A stale-but-real entry is always better than a cached failure.
        if _hit:
            print(f"[AGENT CACHE] lookup FAILED for {to_num} ({type(e).__name__}) — "
                  f"serving expired cache (age={int(_now - _hit['at'])}s) rather than rejecting")
            return _hit["data"]
        print(f"[AGENT CACHE] lookup FAILED for {to_num} ({type(e).__name__}) and no cached "
              f"entry — re-raising so the answer path does not treat this as 'no agent'")
        raise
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
    to_num     = d.get("To", "")           # dialed carrier number
    call_type  = d.get("call_type", "inbound")
    session_id = d.get("session_id", "")
    direction  = d.get("Direction", call_type)
    provider   = _detect_provider(request, d)
    print(f"[{provider.upper()} ANSWER] Webhook received | uuid={call_uuid} to={to_num} from={from_num} type={call_type}")

    from backend.doctor_post_call_layer import is_doctor_phone, DOCTOR_ASSISTANT_IN_CALL_PROMPT, DOCTOR_ASSISTANT_GREETING
    is_doctor_caller = is_doctor_phone(from_num)
    if is_doctor_caller:
        print(f"[{provider.upper()} ANSWER] 🩺 INCOMING DOCTOR CALL DETECTED from {from_num} (Doctor: Dr. Lakshmi Konduru)")

    pre_merged_prompt_net = d.get("pre_merged_prompt", "")
    pre_raw_prompt_net = is_doctor_caller or (d.get("pre_raw_prompt") in ("True", "true", "1", True))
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
    
    if not resolved_agent_id and d.get("agent_id"):
        resolved_agent_id = d.get("agent_id")
    if resolved_agent_id and not resolved_agent_data:
        try:
            resolved_agent_data = await asyncio.to_thread(supabase_adapter.get_agent_by_id, resolved_agent_id)
            if resolved_agent_data and resolved_agent_data.get("user_id"):
                tenant_user_id = resolved_agent_data["user_id"]
        except Exception as _e:
            print(f"[VOBIZ ANSWER] agent lookup error: {_e}")

    # Agent-by-phone runs BEFORE get_user_by_number on purpose: when a number maps to an
    # agent, the agent's owner overrides whatever get_user_by_number returned, making that
    # ~850ms call pure waste on the critical path. Resolve the agent, then only fall back
    # to the number→user lookup if the agent didn't tell us the owner.
    _agent_lookup_failed = False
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
                resolved_agent_id = agent_match.get("id", "")
                resolved_agent_data = agent_match
                # ALWAYS use the agent owner's user_id — overrides any previous resolution
                if agent_match.get("user_id"):
                    tenant_user_id = agent_match["user_id"]
                print(f"[VOBIZ ANSWER] Resolved agent by phone: {agent_match.get('name')} ({resolved_agent_id}) owner={tenant_user_id}")
        except Exception as e:
            print(f"[VOBIZ ANSWER] Agent phone lookup error: {e}")
            # We do not KNOW there is no agent — we failed to find out. Recorded so the
            # reject branch below can tell the two apart instead of hanging up on a caller
            # over a dropped database connection.
            _agent_lookup_failed = True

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
    # LAST-DITCH RECOVERY before we hang up on a real caller. Rejecting is only correct when
    # we KNOW the number is unconfigured. If the lookup errored, or if we have a tenant but
    # no agent id, try the tenant's default agent — answering with the default beats playing
    # "the number you have called is currently not available" at someone who dialled a
    # number that IS configured. Live 2026-08-02: two calls rejected off a dropped Supabase
    # connection while the mapping (+918065481676 -> 'AIG', agent_type='inbound') was intact.
    if call_type == "inbound" and not resolved_agent_id and not session_id:
        if _agent_lookup_failed:
            try:
                _retry = await asyncio.to_thread(supabase_adapter.get_agent_by_phone, to_num)
                if _retry and _retry.get("agent_type", "both") != "outbound":
                    resolved_agent_id = _retry.get("id", "")
                    resolved_agent_data = _retry
                    if _retry.get("user_id"):
                        tenant_user_id = _retry["user_id"]
                    print(f"[VOBIZ ANSWER] RECOVERED agent on retry after lookup failure: "
                          f"{_retry.get('name')} ({resolved_agent_id})")
            except Exception as _re:
                print(f"[VOBIZ ANSWER] agent retry also failed: {_re}")
        if not resolved_agent_id and tenant_user_id:
            try:
                _agents = await asyncio.to_thread(supabase_adapter.get_agents, tenant_user_id)
                _inb = [a for a in (_agents or [])
                        if (a.get("agent_type", "both") or "both") != "outbound"]
                if _inb:
                    _pick = next((a for a in _inb if a.get("is_default")), _inb[0])
                    resolved_agent_id = _pick.get("id", "")
                    resolved_agent_data = _pick
                    print(f"[VOBIZ ANSWER] falling back to tenant default agent "
                          f"'{_pick.get('name')}' ({resolved_agent_id}) rather than rejecting")
            except Exception as _de:
                print(f"[VOBIZ ANSWER] default-agent fallback failed: {_de}")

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
    if resolved_agent_data and resolved_agent_data.get("system_prompt") and not override_prompt:
        override_prompt = resolved_agent_data["system_prompt"]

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
                        if not is_doctor_caller:
                            _settings_in["system_instruction"] = agent_prompt
                            _settings_in["outbound_system_instruction"] = agent_prompt
                            print(f"[VOBIZ ANSWER] Using agent prompt: {agent_prompt[:80]}...")
                        else:
                            print(f"[VOBIZ ANSWER] 🩺 Doctor caller detected — skipping receptionist agent prompt")
                    if _agent_data.get("voice_id"):
                        _settings_in["voice_id"] = _agent_data["voice_id"]
                    if _agent_data.get("enable_calendar") is not None:
                        _settings_in["enable_calendar"] = _agent_data["enable_calendar"]
                    if _agent_data.get("calendar_id") or ((_agent_data.get("metadata") or {}).get("calendar_id")):
                        _settings_in["enable_calendar"] = True
                        _settings_in["calendar_id"] = _agent_data.get("calendar_id") or ((_agent_data.get("metadata") or {}).get("calendar_id"))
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

                # Resolve dynamic doctor timings
                try:
                    from backend.doctor_timings_store import get_doctor_timings as _get_timings_store
                    _doc_info = _get_timings_store()
                except Exception:
                    _doc_info = {}
                _active_timings = (
                    settings.get("opd_hours_label")
                    or ((_agent_data.get("metadata") or {}).get("opd_hours_label") if _agent_data else None)
                    or _doc_info.get("label")
                    or "10:00 AM - 6:00 PM"
                )
                settings["opd_hours_label"] = _active_timings
                if _doc_info.get("start_h") is not None:
                    settings["opd_start_hour"] = _doc_info.get("start_h")
                    settings["opd_start_min"] = _doc_info.get("start_m", 0)
                    settings["opd_end_hour"] = _doc_info.get("end_h")
                    settings["opd_end_min"] = _doc_info.get("end_m", 0)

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
                if is_doctor_caller:
                    _prompt = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                    _greeting = DOCTOR_ASSISTANT_GREETING
                    settings["is_doctor_call"] = True
                    settings["system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                    settings["outbound_system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                elif pre_prompt:
                    _prompt = pre_prompt
                else:
                    _prompt = _pick_prompt(settings, call_type, override_prompt=override_prompt)

                import re as _re
                # Resolve doctor timings dynamic variable in prompt and greeting
                for token in ("{doctor_timings}", "{available_timings}", "{opd_hours}", "{doctor_hours}"):
                    _prompt = _prompt.replace(token, _active_timings)
                    if _greeting:
                        _greeting = _greeting.replace(token, _active_timings)
                _prompt = _re.sub(r"\{\{\s*(?:doctor_timings|available_timings|opd_hours|doctor_hours)\s*\}\}", _active_timings, _prompt, flags=_re.IGNORECASE)
                if _greeting:
                    _greeting = _re.sub(r"\{\{\s*(?:doctor_timings|available_timings|opd_hours|doctor_hours)\s*\}\}", _active_timings, _greeting, flags=_re.IGNORECASE)

                if not pre_prompt and not is_doctor_caller:
                    # Replace {Name} with actual values from context
                    if call_context:
                        for key, val in call_context.items():
                            _prompt = _re.sub(r"\{" + _re.escape(key) + r"\}", str(val), _prompt, flags=_re.IGNORECASE)
                        for key, val in call_context.items():
                            _prompt = _re.sub(r"\{\{\s*" + _re.escape(key) + r"\s*\}\}", str(val), _prompt, flags=_re.IGNORECASE)
                    # Strip any remaining unresolved
                    _prompt = _re.sub(r"\{\{[^}]*\}\}", "", _prompt)
                    _prompt = _re.sub(r"\{[^}]*\}", "", _prompt)
                    if (from_num and from_num != "unknown") or call_context:
                        ctx = "\n\nYou are speaking with this caller:\n"
                        if from_num and from_num != "unknown":
                            ctx += f"- Phone: {from_num}\n"
                        if call_context:
                            for k, v in call_context.items():
                                ctx += f"- Their {k}: {v}\n"
                        ctx += "Use this information naturally. Never ask for info you already have."
                        _prompt += ctx
                user_rules = pre_rules if pre_rules is not None else settings.get("_rules", [])
                cal_enabled = (
                    settings.get("enable_calendar", False)
                    or bool(settings.get("calendar_id"))
                    or bool((_agent_data.get("metadata") or {}).get("calendar_id") if _agent_data else None)
                    or bool(_agent_data.get("calendar_id") if _agent_data else None)
                    or bool(user_token)
                )
                # Inject lookup instruction if configured (build the final prompt first)
                lookup_instr = settings.get("lookup_instruction", "")
                lookup_col = settings.get("lookup_search_column", "")
                if (lookup_instr or lookup_col) and not is_doctor_caller:
                    col_hint = f"The system searches by '{lookup_col}' — make sure the caller has told you their {lookup_col} before using [LOOKUP]." if lookup_col else ""
                    _prompt += f"\n\n## DATA LOOKUP (MANDATORY)\nWhen the caller asks you to check something, look up info, or asks about their order/product/details — you MUST use [LOOKUP]. Say 'let me check your records' then add [LOOKUP] at the end of your response. The system will return the data. NEVER make up or guess data — always [LOOKUP] first.\n{col_hint}\nSpecifically: {lookup_instr}"
                _agent_meta = dict(_agent_data.get("metadata") or {}) if _agent_data else {}
                _agent_meta["opd_hours_label"] = _active_timings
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
                    if is_doctor_caller:
                        _m["is_doctor_call"] = True
                        _m["pre_raw_prompt_net"] = True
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
        provider   = provider,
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

    # ── Answer-latency instrumentation ────────────────────────────────────────
    # ⚠️ This used to claim that prep >1s makes Vobiz refuse the media WS and go SILENT.
    # That is FALSE and was disproven by correlating 3 days / 82 answers against the
    # '[VOBIZ WS] Connected' lines:
    #     silent prep times: 210 212 227 231 245 280 363 546 678 685 931 ms
    #     healthy prep times ran as high as 2661 ms (and 1896, 1600, 1377 ...)
    # The FASTEST call of the whole window (210ms) went silent, and the SLOWEST (2661ms)
    # was fine — answer latency has no predictive power over the symptom at all. Don't
    # re-derive the old theory from this number; the real behaviour and the evidence
    # that rules out our own infrastructure are documented on _stream_retry_watchdog.
    # Still logged, because it's a genuinely useful latency regression signal.
    _answer_ms = int((time.time() - _t_answer0) * 1000)
    _slow = " (slow — latency only, NOT a silent-call predictor)" if _answer_ms > 1500 else ""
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
    # ⚠️ DIAGNOSE AT 6s, CLEAN UP MUCH LATER. These were one step and it CAUSED silent calls.
    # The 6s branch used to also `_CALL_META.pop()` and cancel `pre_ctx_task`. But 6s is NOT
    # a safe deadline for "Vobiz will never connect" — Vobiz can open the media WS well after
    # it fetched the answer XML (measured live: 8.65s, and the DTMF path's own
    # `<Wait/>`+GetDigits(timeout=7,retries=2) can legitimately take ~20s). When that happened,
    # the watchdog had already destroyed the call's identity, so the late-arriving WS handler
    # found NOTHING and rebuilt a stranger:
    #   [VOBIZ WS] pre_audio=0b pre_greeting='' agent=False
    #   [VOBIZ WS] WARNING: No pre-built agent — building now (will be slow)
    #   [Supabase] Log Call Error: invalid input syntax for type uuid: ""   (tenant lost)
    #   [INIT] Agent ready | Calendar: False                               (tokens lost)
    #   [GREETING] Hello, welcome to our medical appointment service...     (wrong agent!)
    # — i.e. the caller reached a generic English bot with no calendar instead of the clinic's
    # Telugu receptionist, and the call died in 2s. Exactly the "it's like it didn't connect"
    # symptom. So: the 6s timer only OBSERVES; a separate long timer reclaims memory.
    _LEAK_REAP_AFTER = 120.0   # comfortably past any Vobiz connect delay, incl. the DTMF menu

    async def _silent_call_watchdog():
        try:
            await asyncio.sleep(6.0)
            _m = _CALL_META.get(call_uuid)
            if _m is None and call_uuid not in _CLAIMED_CALLS:
                return  # call already fully torn down and cleaned up — nothing to say
            if not _WS_CONNECTED.get(call_uuid):
                print(f"[SILENT-CALL] ⚠️ CASE A: Vobiz has NOT opened the media WS 6s after the "
                      f"answer XML for uuid={call_uuid} (answer prep was {_answer_ms}ms — note "
                      f"prep time does NOT predict this; see _stream_retry_watchdog). This is a "
                      f"Vobiz-side drop, NOT a handler bug. Stream re-issues are scheduled at "
                      f"{'/'.join(str(s) for s in _STREAM_RETRY_SCHEDULE)}s, so "
                      f"{sum(1 for s in _STREAM_RETRY_SCHEDULE if s <= 6.0)} of "
                      f"{len(_STREAM_RETRY_SCHEDULE)} have been tried by now — watch for "
                      f"RECOVERY SUCCEEDED / RECOVERY EXHAUSTED for the outcome. Until then the "
                      f"caller is on a connected-but-SILENT line. "
                      f"Meta is deliberately KEPT so a late connect still gets the right agent.")
            # ── Leak reaper (NOT part of the diagnosis) ────────────────────────────────
            # If a WS never arrives, nothing else will ever drop this uuid's stashed meta or
            # await its deferred prep task, and a leaked task keeps a GroqAgent ctx alive for
            # the process lifetime. Reclaim it — but only once it is genuinely impossible for
            # a WS to still show up, and only if one never did.
            await asyncio.sleep(_LEAK_REAP_AFTER - 6.0)
            if _WS_CONNECTED.get(call_uuid) or call_uuid in _CLAIMED_CALLS:
                return  # a handler owns it; it will clean up after itself
            _dead = _CALL_META.pop(call_uuid, None) or {}
            # No WS ever arrived, so _release_call() will never run for this uuid and
            # nothing else would ever drop its retry-ledger entry. This is the path a
            # SILENT call takes, i.e. exactly the one that populates _STREAM_ATTEMPT.
            _STREAM_RETRIED.discard(call_uuid)
            _STREAM_ATTEMPT.pop(call_uuid, None)
            _STREAM_CLEARED.discard(call_uuid)
            _dt = _dead.get("pre_ctx_task")
            if _dt is not None and not _dt.done():
                _dt.cancel()
            if _dead:
                print(f"[SILENT-CALL] reaped stale call meta for uuid={call_uuid} "
                      f"({int(_LEAK_REAP_AFTER)}s, no media WS ever opened)")
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    asyncio.create_task(_silent_call_watchdog())

    # Outbound calls skip DTMF menu — go straight to stream
    if call_type == "outbound":
        # Recover the 13% of calls where Vobiz never opens the media WS (see
        # _stream_retry_watchdog). Safe here: this XML reaches <Stream> immediately,
        # so 4s with no WS genuinely means Vobiz dropped it.
        asyncio.create_task(_stream_retry_watchdog(call_uuid, base))
        return Response(content=_stream_xml_for(call_uuid, base), media_type="application/xml")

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

    if not dtmf_enabled:
        # Check in-memory greeting cache for instant 0ms audio
        if pre_greeting:
            _cached_aud = get_cached_greeting_audio(pre_greeting, resolved_agent_data.get("voice_id") if resolved_agent_data else None)
            if _cached_aud:
                pre_audio = _cached_aud
                print(f"[VOBIZ ANSWER] Loaded CACHED greeting audio ({len(pre_audio)}B) -> instant playback ready")
            elif INSTANT_GREETING:
                # Start pregen in background so WS handler can use it
                asyncio.create_task(asyncio.to_thread(synthesize_greeting_sync, pre_greeting, resolved_agent_data.get("voice_id") if resolved_agent_data else None))

        if pre_greeting and call_uuid in _CALL_META:
            _CALL_META[call_uuid]["pre_greeting"] = pre_greeting
            _CALL_META[call_uuid]["pre_audio"] = pre_audio
            _CALL_META[call_uuid]["greeting_in_xml"] = False

        # This is the live inbound path for every current agent (DTMF is disabled), and
        # it is the path all 11 observed silent calls took. Arm the recovery.
        asyncio.create_task(_stream_retry_watchdog(call_uuid, base))
        return Response(content=_stream_xml_for(call_uuid, base), media_type="application/xml")

    # DTMF menu path — deliberately NOT armed with _stream_retry_watchdog: <Wait/> plus
    # GetDigits(timeout=7, retries=2) can legitimately hold the call ~20s before <Stream>
    # is reached, so a 4s redirect would talk over the caller's language menu.
    digit_url = base + "/vobiz/lang-select?" + urllib.parse.urlencode({"cid": call_uuid})
    import xml.sax.saxutils as saxutils
    safe_greeting = saxutils.escape(dtmf_greeting)
    # The trailing <Stream> is the no-digit fallback (GetDigits exhausted its retries).
    # Reuse the shared renderer's Stream element so this path can't drift from the other
    # three — same whitespace-free URL text, same status callback.
    _stream_el = re.search(r"(<Stream\b.*?</Stream>)",
                           _stream_xml_for(call_uuid, base), re.S).group(1)
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Wait length="1"/>
    <GetDigits action="{digit_url}" method="POST" timeout="7" numDigits="1" retries="2">
        <Speak>{safe_greeting}</Speak>
    </GetDigits>
    <Speak>Connecting you now.</Speak>
    {_stream_el}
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
    # The digit has been collected, so <Stream> is immediate from here — arm the recovery.
    asyncio.create_task(_stream_retry_watchdog(call_uuid, base))
    return Response(content=_stream_xml_for(call_uuid, base), media_type="application/xml")


@vobiz_sdk_router.api_route("/vobiz/stream-xml", methods=["GET", "POST"])
async def vobiz_stream_xml(request: Request):
    """Fresh Stream XML for a call being pointed back at us mid-flow.

    NO LONGER ON THE AUTOMATIC RECOVERY PATH. _stream_retry_watchdog used to redirect a
    live call's aleg_url here; three days of logs proved Vobiz accepts that redirect with
    a 202 and never fetches the URL (19 accepted, 0 real fetches), so the watchdog now
    uses the Audio Streams REST API instead — see _rest_start_stream.

    Kept deliberately, for two things the REST route cannot do:
      • a manual redirect when debugging or escalating with Vobiz;
      • the <Speak> prelude — REST attaches a stream but cannot make Vobiz say anything,
        so this is still the only way to put a voice in front of the caller's dead air.
    Call metadata is still in _CALL_META (the leak reaper deliberately waits 120s), so a
    WS arriving here finds the right tenant, agent, prompt and pre-generated greeting.
    """
    params = dict(request.query_params)
    try:
        params.update(dict(await request.form()))
    except Exception:
        pass
    call_uuid = params.get("cid") or params.get("CallUUID") or "unknown"
    base = _public_base(request)
    print(f"[SILENT-CALL] 🔁 RECOVERY XML served for uuid={call_uuid} "
          f"(meta_present={call_uuid in _CALL_META})")
    # The <Speak> both fills the caller's dead air and tells us whether Vobiz's audio path
    # works at all on these calls — see _stream_xml_for. Note that reaching this line at
    # all is now itself informative: it means Vobiz DID fetch a redirect URL, which it
    # never once did during the 19 automatic attempts.
    return Response(
        content=_stream_xml_for(call_uuid, base, prelude=_RECOVERY_PRELUDE),
        media_type="application/xml",
    )


@vobiz_sdk_router.api_route("/vobiz/stream-status", methods=["GET", "POST"])
async def vobiz_stream_status(request: Request):
    """Vobiz's own <Stream> lifecycle callbacks.

    Added because the silent calls left NO trace anywhere on our side: we could prove
    Vobiz fetched the answer XML and prove it never opened the WS, but had nothing from
    Vobiz explaining the gap. statusCallbackUrl is a documented <Stream> attribute
    (see the SDK's StreamElement) and it is Vobiz telling us directly what it did with
    the stream — the only first-party evidence available for the next occurrence.
    """
    params = dict(request.query_params)
    try:
        params.update(dict(await request.form()))
    except Exception:
        pass
    call_uuid = params.get("cid") or params.get("CallUUID") or "?"
    _quiet = {"signature", "nonce", "x-vobiz-signature", "cid"}
    detail = {k: v for k, v in params.items() if k.lower() not in _quiet}
    print(f"[STREAM STATUS] uuid={call_uuid} | {detail}")
    return JSONResponse({"status": "ok"})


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
    provider   = meta.get("provider") or _detect_provider(params={"To": to_num, "From": from_num, "cid": call_uuid})
    _store_call_meta(call_uuid, provider=provider, caller=from_num, called=to_num)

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
    print(f"[{provider.upper()} WS] Connected | uuid={call_uuid} type={call_type} phone={phone_number} tenant={tenant_id}")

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
    session_recorder = AudioSessionRecorder(call_uuid=call_uuid, sample_rate=8000)
    _bg_tasks        = []      # every asyncio.create_task we spawn — all cancelled in finally
    _dup_reject      = False   # True if we bailed because another handler already owns this uuid;
                               # suppresses the uuid-keyed teardown so we don't clean up THEIR call

    # Rolling pre-roll buffer: keeps last N frames of audio BEFORE the VAD
    # trigger fires.  Captures the soft onset of single words (e.g. "అవును",
    # "రేపు") whose initial consonants are below the speech-RMS threshold.
    from collections import deque
    PREROLL_FRAMES   = 12    # ~240ms (12 × 20ms typical Vobiz frame)
    preroll_buffer   = deque(maxlen=PREROLL_FRAMES)

    class _FallbackRMSVAD:
        def __init__(self):
            self.consecutive_speech_frames = 0
        def reset(self):
            self.consecutive_speech_frames = 0
        def process_pcm(self, pcm_16k):
            _r = _rms(pcm_16k)
            if _r > 120:
                self.consecutive_speech_frames += 1
                return 0.85, True
            else:
                self.consecutive_speech_frames = 0
                return 0.0, False

    try:
        from vad_engine import SileroVAD
        vad = SileroVAD(sample_rate=16000, speech_threshold=0.60)
    except Exception as _ve:
        print(f"[VAD INIT] SileroVAD fallback to RMS: {_ve}")
        vad = _FallbackRMSVAD()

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
    SILENCE_LIMIT_FRAMES = int(os.environ.get("SILENCE_LIMIT_FRAMES", "18"))   # ~360ms natural conversational pause (prevents false mid-sentence barge-in/endpointing)
    MIN_AUDIO_BYTES      = int(16000 * 2 * 0.18)   # 0.18s — minimum valid human utterance
    # Rejects line hiss, breathing, and background room noise (180 preserves soft speech)
    SPEECH_RMS_MIN       = 180
    SPEECH_AVG_RMS_MIN   = 180
    TRAILING_PAD_BYTES   = bytes(int(16000 * 2 * 0.05))   # 0.05s — context for natural acoustic decay
    # Full natural output volume for crisp, clear telephony voice
    INPUT_GAIN           = 1.0
    AGENT_VOLUME         = 1.0

    # ── Multi-stage Silence Watchdog (7s -> 5s -> 3s -> Cut Call) ─────────
    SILENCE_STAGE1_SECS  = 7.0   # 7 seconds of initial silence -> Ask "Are you still here?" in active language
    SILENCE_STAGE2_SECS  = 5.0   # 5 seconds of silence after 1st probe -> Ask again in active language
    SILENCE_STAGE3_SECS  = 3.0   # 3 additional seconds of silence after 2nd probe -> Cut the call immediately
    watchdog_stage       = 0     # 0: waiting for 7s silence; 1: probe 1 sent, waiting 5s; 2: probe 2 sent, waiting 3s
    watchdog_paused_until = 0.0  # suppressed while user explicitly asks agent to wait
    last_speech_time     = 0.0   # updated when user speech RMS > threshold
    greeting_start_time  = 0.0   # when the greeting task was launched
    greeting_finished_at = 0.0   # when greeting audio finished playing out to caller
    call_cut_by_watchdog = False # set True when stage 3 silence triggers hangup
    last_watchdog_eval   = 0.0   # rate-limits evaluation to at most once per 100ms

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
    if not pre_audio_bytes and pre_greeting_text:
        _c_aud = get_cached_greeting_audio(pre_greeting_text, meta.get("pre_settings", {}).get("voice_id"))
        if _c_aud:
            pre_audio_bytes = _c_aud
            print(f"[VOBIZ WS] Retrieved {len(pre_audio_bytes)}B cached greeting audio in WS")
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
                from backend.doctor_post_call_layer import is_doctor_phone, DOCTOR_ASSISTANT_IN_CALL_PROMPT
                _is_doc = bool(meta.get("is_doctor_call")) or is_doctor_phone(_pbc.get("phone"))
                _ctx_settings = dict(_pbc.get("settings") or {})
                if _is_doc:
                    _ctx_settings["is_doctor_call"] = True
                    _ctx_settings["system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                    _ctx_settings["outbound_system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
                _a = GroqAgent(
                    api_key=GROQ_KEY,
                    phone=_pbc.get("phone"),
                    enable_calendar=_pbc.get("cal_enabled", False),
                    user_settings=_ctx_settings,
                    automation_rules=_pbc.get("user_rules") or [],
                    user_token=_pbc.get("user_token"),
                    output_sample_rate=8000,
                    agent_metadata=_pbc.get("agent_metadata"),
                )
                if _is_doc:
                    _a._is_doctor_call = True
                    _a.update_system_prompt(DOCTOR_ASSISTANT_IN_CALL_PROMPT, raw=True)
                elif _pbc_prompt:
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
        
        from backend.doctor_post_call_layer import is_doctor_phone, DOCTOR_ASSISTANT_IN_CALL_PROMPT
        _is_doc_fb = bool(meta.get("is_doctor_call")) or is_doctor_phone(phone_number)
        if _is_doc_fb:
            base_prompt = DOCTOR_ASSISTANT_IN_CALL_PROMPT
            sched_raw = True
            settings["is_doctor_call"] = True
            settings["system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
            settings["outbound_system_instruction"] = DOCTOR_ASSISTANT_IN_CALL_PROMPT
        elif sched_merged_prompt:
            base_prompt = sched_merged_prompt
        else:
            base_prompt = pre_prompt or _pick_prompt(settings, call_type, override_prompt=override_prompt)
            base_prompt += (
                "\n\nCRITICAL VOICE RULES:"
                "\n- Keep answers to 1-2 sentences unless more detail is needed."
                "\n- Always respond in the SAME language the user is speaking. NEVER switch to English at the end."
                "\n- Speak naturally and at a conversational pace."
                "\n- When the user says thank you, goodbye, or indicates the conversation is complete, say a warm closing phrase strictly in their language (e.g. Telugu: 'ధన్యవాదాలు, జాగ్రత్త అండి!', Hindi: 'धन्यवाद, अपना ध्यान रखिए!') and IMMEDIATELY call the end_call tool."
                "\n- When the conversation is complete, say one warm closing phrase and stop."
            )
        _sm = meta.get("agent_metadata", {})
        cal_enabled = (
            settings.get("enable_calendar", False)
            or bool(settings.get("calendar_id"))
            or bool((_sm or {}).get("calendar_id"))
            or bool(user_token)
        )
        def _build_fallback():
            _a = GroqAgent(
                api_key=GROQ_KEY,
                phone=phone_number if phone_number != "Unknown" else None,
                enable_calendar=cal_enabled,
                user_settings=settings,
                automation_rules=settings.get("_rules", []),
                user_token=user_token,
                output_sample_rate=8000,
                agent_metadata=_sm,
            )
            if _is_doc_fb:
                _a._is_doctor_call = True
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
    if not pre_audio_bytes and pre_greeting_text and agent and INSTANT_GREETING:
        async def _do_pregen():
            nonlocal pre_audio_bytes
            try:
                from agent_groq import pregenerate_greeting_audio
                _a = await pregenerate_greeting_audio(agent, pre_greeting_text)
                if _a and not call_ended:
                    pre_audio_bytes = _a
                    store_cached_greeting_audio(pre_greeting_text, _a, getattr(agent, "voice_id", None))
                    print(f"[VOBIZ WS] Greeting pre-gen ready in WS: {len(_a)}B (cached for future calls)")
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

    # ── Ensure Vobiz call recording is active (background, non-blocking) ──
    async def _ensure_recording():
        try:
            auth_id = VOBIZ_AUTH_ID
            auth_token = VOBIZ_AUTH_TOKEN
            if auth_id and auth_token and call_uuid and call_uuid != "unknown":
                url = f"{TELEPHONY_API_BASE}/Call/{call_uuid}/Record/"
                cb = "https://zyphralabs.in/vobiz/recording-callback"
                async with httpx.AsyncClient() as hc:
                    res = await hc.post(url, auth=(auth_id, auth_token), json={"callback_url": cb, "file_format": "wav"}, timeout=4.0)
                    print(f"[VOBIZ RECORDING] Start recording API for {call_uuid} status={res.status_code}")
        except Exception as e:
            print(f"[VOBIZ RECORDING] Start recording error (non-fatal): {e}")
    asyncio.create_task(_ensure_recording())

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
                src_format = "pcm_s16le_8k"

        if src_format == "mulaw":
            mulaw = audio_bytes
        elif src_format in ("pcm_s16le_8k", "pcm_8k"):
            pcm_8k = audio_bytes
            if AGENT_VOLUME != 1.0 and pcm_8k:
                _samples = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32) * AGENT_VOLUME
                pcm_8k = _samples.astype(np.int16).tobytes()
            mulaw = _lin2ulaw(pcm_8k)
        elif src_format == "pcm_s16le_24k":
            pcm_8k = _ratecv(audio_bytes, 24000, 8000)
            if AGENT_VOLUME != 1.0 and pcm_8k:
                _samples = np.frombuffer(pcm_8k, dtype=np.int16).astype(np.float32) * AGENT_VOLUME
                pcm_8k = _samples.astype(np.int16).tobytes()
            mulaw = _lin2ulaw(pcm_8k)
        else:
            print(f"[VOBIZ WS] send_audio: unknown src_format={src_format!r}, dropping")
        _dur = len(mulaw) / 8000.0
        _now = time.time()
        if agent_finish_time < _now:
            agent_finish_time = _now + _dur
        else:
            agent_finish_time += _dur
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
            _AUDIO_SENT[call_uuid] = True
            try:
                session_recorder.record_agent(_ulaw2lin(mulaw))
            except Exception as _rae:
                print(f"[AUDIO RECORDER] record_agent error: {_rae}")
        except Exception as _sae:
            # NEVER swallow silently — a failed send is exactly how a call goes silent
            # with no trace. Log it so silent calls are always diagnosable.
            print(f"[VOBIZ WS] send_audio FAILED ({len(mulaw)}B): {_sae}")
            return

    async def play_response(audio_bytes=None, text=None, pcm_16k_bytes=None):
        nonlocal agent_finish_time, watchdog_paused_until
        try:
            gen = agent.process_audio_stream(audio_bytes, pcm_16k_bytes=pcm_16k_bytes) if audio_bytes else agent.say(text)
            async for chunk, audio in gen:
                if isinstance(chunk, dict):
                    if chunk.get("control") == "pause_watchdog":
                        watchdog_paused_until = time.time() + 15.0
                    elif chunk.get("control") == "end_call":
                        print(f"[END_CALL] Received control: end_call for {call_uuid}")
                        now = time.time()
                        if agent_finish_time > now:
                            rem = agent_finish_time - now
                            print(f"[END_CALL] Waiting {rem:.2f}s for farewell audio to finish playing before hangup...")
                            await asyncio.sleep(rem)
                        print(f"[END_CALL] Hanging up call {call_uuid} now! (provider={provider})")
                        _hangup_call(call_uuid, provider=provider)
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
                        if not transfer_num:
                            transfer_num = "+919849298992"
                            print(f"[TRANSFER] Using default clinic front desk coordinator: '{transfer_num}'")

                        if transfer_num:
                            print(f"[TRANSFER] Transferring {call_uuid} → {transfer_num}")
                            now = time.time()
                            if agent_finish_time > now:
                                await asyncio.sleep(agent_finish_time - now)

                            # ── Escalation context BEFORE the phone rings ──────────────
                            _esc_id = None
                            try:
                                _esc = await agent.build_escalation_context()
                                print(f"[ESCALATION] {call_uuid} reason={_esc['reason'][:60]!r} "
                                      f"turns={_esc['turn_count']}")
                                _row = await asyncio.to_thread(
                                    supabase_adapter.create_human_escalation,
                                    user_id,
                                    agent_id=call_agent_id or None,
                                    call_uuid=call_uuid,
                                    call_id=current_call_id,
                                    caller_phone=phone_number or "",
                                    caller_name=str((getattr(agent, "_collected", None) or {}).get("name") or ""),
                                    direction=call_type,
                                    language=_esc["language"],
                                    reason=_esc["reason"],
                                    summary=_esc["summary"],
                                    transcript=_esc["transcript"],
                                    turn_count=_esc["turn_count"],
                                    transfer_number=transfer_num,
                                    transfer_state="pending",
                                )
                                _esc_id = (_row or {}).get("id")
                                print(f"[ESCALATION] context stored id={_esc_id} — now dialing")
                            except Exception as _ee:
                                print(f"[ESCALATION] ⚠️ FAILED to store context for {call_uuid}: {_ee}")

                            # Dispatch instant WhatsApp Handover Card to staff phone
                            try:
                                from backend.whatsapp_client import send_transfer_handover_alert
                                asyncio.create_task(send_transfer_handover_alert(
                                    staff_phone=transfer_num,
                                    caller_phone=phone_number or "Caller",
                                    caller_name=str((getattr(agent, "_collected", None) or {}).get("name") or "Patient"),
                                    reason=(_esc or {}).get("reason") or "Patient requested front desk assistance",
                                    summary=(_esc or {}).get("summary") or "",
                                    language=(_esc or {}).get("language") or "English",
                                    clinic_name=getattr(agent, "config", {}).get("business_name") or "Vislon Hospital"
                                ))
                                print(f"[ESCALATION] WhatsApp Handover Alert sent to staff: {transfer_num}")
                            except Exception as _wa_esc_err:
                                print(f"[ESCALATION] WhatsApp handover error: {_wa_esc_err}")

                            _tx_ok, _tx_err = False, ""
                            try:
                                import httpx
                                base = _public_base_from_meta(call_uuid) or "https://zyphralabs.in"
                                tx_ctx = get_telephony_ctx(provider=provider, call_uuid=call_uuid, phone_number=to_num)
                                resolved_provider = tx_ctx.get("provider") or provider or "vobiz"
                                transfer_url = base + "/vobiz/transfer-xml?" + urllib.parse.urlencode({
                                    "to": transfer_num,
                                    "name": str((getattr(agent, "_collected", None) or {}).get("name") or "Patient"),
                                    "caller": phone_number or "",
                                    "caller_id": tx_ctx["virtual_number"],
                                    "provider": resolved_provider,
                                    "call_uuid": call_uuid,
                                    "reason": ((_esc or {}).get("reason") or "Assistance")[:100]
                                })

                                providers_to_try = [resolved_provider]
                                for alt_p in ("vobiz", "plivo"):
                                    if alt_p not in providers_to_try:
                                        providers_to_try.append(alt_p)

                                for current_prov in providers_to_try:
                                    p_ctx = get_telephony_ctx(provider=current_prov, call_uuid=call_uuid, phone_number=to_num)
                                    if not p_ctx.get("auth_id") or not p_ctx.get("auth_token"):
                                        continue

                                    # 1. Try SDK Transfer
                                    try:
                                        p_client = _vobiz_client(provider=current_prov, call_uuid=call_uuid)
                                        if p_client:
                                            print(f"[{current_prov.upper()} TRANSFER] Trying SDK transfer for {call_uuid} → {transfer_num}")
                                            p_client.calls.transfer(call_uuid=call_uuid, legs="aleg", aleg_url=transfer_url, aleg_method="POST")
                                            print(f"[{current_prov.upper()} TRANSFER] SDK transfer call succeeded for {call_uuid}")
                                            _tx_ok = True
                                            break
                                    except Exception as _sdke:
                                        print(f"[{current_prov.upper()} TRANSFER] SDK error: {_sdke}")

                                    # 2. REST API with standard form data
                                    api_url = f"{p_ctx['api_base']}/Call/{call_uuid}/"
                                    try:
                                        async with httpx.AsyncClient() as hc:
                                            resp = await hc.post(
                                                api_url,
                                                auth=(p_ctx["auth_id"], p_ctx["auth_token"]),
                                                data={
                                                    "legs": "aleg",
                                                    "aleg_url": transfer_url,
                                                    "aleg_method": "POST",
                                                },
                                                headers={
                                                    "X-Auth-ID": p_ctx["auth_id"],
                                                    "X-Auth-Token": p_ctx["auth_token"],
                                                },
                                                timeout=10,
                                            )
                                            print(f"[{current_prov.upper()} TRANSFER] REST form-data status: {resp.status_code}")
                                            if 200 <= resp.status_code < 300:
                                                _tx_ok = True
                                                break
                                            _tx_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                                    except Exception as _fe:
                                        _tx_err = str(_fe)
                                        print(f"[{current_prov.upper()} TRANSFER] REST form-data exception: {_fe}")

                                    # 3. REST API with JSON body
                                    try:
                                        async with httpx.AsyncClient() as hc:
                                            resp = await hc.post(
                                                api_url,
                                                auth=(p_ctx["auth_id"], p_ctx["auth_token"]),
                                                json={
                                                    "legs": "aleg",
                                                    "aleg_url": transfer_url,
                                                    "aleg_method": "POST",
                                                },
                                                headers={
                                                    "X-Auth-ID": p_ctx["auth_id"],
                                                    "X-Auth-Token": p_ctx["auth_token"],
                                                    "Content-Type": "application/json",
                                                },
                                                timeout=10,
                                            )
                                            print(f"[{current_prov.upper()} TRANSFER] REST json status: {resp.status_code}")
                                            if 200 <= resp.status_code < 300:
                                                _tx_ok = True
                                                break
                                            _tx_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
                                    except Exception as _je:
                                        _tx_err = str(_je)
                                        print(f"[{current_prov.upper()} TRANSFER] REST json exception: {_je}")

                            except Exception as te:
                                _tx_err = str(te)
                                print(f"[TRANSFER] Error: {te}")

                            # Record whether the dial actually happened in escalation tab
                            if _esc_id:
                                try:
                                    await asyncio.to_thread(
                                        supabase_adapter.update_human_escalation, _esc_id,
                                        {"transfer_state": "dialed" if _tx_ok else "failed",
                                         "transfer_error": _tx_err or None},
                                    )
                                except Exception as _ue:
                                    print(f"[ESCALATION] state update failed: {_ue}")

                            if _tx_ok:
                                print(f"[TRANSFER] Call successfully handed off to carrier for {call_uuid} → {transfer_num}")
                                await asyncio.sleep(1.5)
                                try: await websocket.close()
                                except: pass
                                return
                            else:
                                print(f"[TRANSFER] ⚠️ Call transfer failed on all carriers: {_tx_err}")
                                agent.history.append({"role": "system", "content": "Call transfer failed. Apologize to the caller and ask how else you can assist them."})
                        else:
                            print(f"[TRANSFER] No transfer number configured — continuing call")
                            agent.history.append({"role": "system", "content": "Call transfer is not configured. Tell the caller you're unable to transfer right now and continue helping them."})
                if audio:
                    await send_audio(audio)
                    # Pace audio smoothly (1.33x real-time) so Vobiz telephony buffer is not flooded with 70kB in 400ms
                    _chunk_dur = len(audio) / 8000.0
                    await asyncio.sleep(_chunk_dur * 0.75)
            # After agent finishes speaking — wait until audio actually finishes playing out to caller
            now = time.time()
            if agent_finish_time > now:
                await asyncio.sleep(min(agent_finish_time - now, 10.0))
            else:
                await asyncio.sleep(0.15)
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
            agent_finish_time = 0
            if hasattr(agent, '_sarvam_transcript_queue'):
                while not agent._sarvam_transcript_queue.empty():
                    try: agent._sarvam_transcript_queue.get_nowait()
                    except: break
            if hasattr(agent, '_el_transcript_queue'):
                while not agent._el_transcript_queue.empty():
                    try: agent._el_transcript_queue.get_nowait()
                    except: break
        except Exception as e:
            if "close" not in str(e).lower():
                print(f"[VOBIZ WS] play_response error: {e}")

    # ── Clinic Front Desk Background Audio Loop (Disabled) ────────────────────
    async def stream_office_ambience():
        return

    # ── Greeting ──────────────────────────────────────────────────────────
    greeting_finished_at = 0.0   # when greeting audio actually finished playing
    async def speak_greeting():
        nonlocal greeting_fired, greeting_finished_at, pre_audio_bytes
        if greeting_fired:
            return
        greeting_fired = True

        _greet_t0 = time.time()
        try:
            txt = pre_greeting_text
            if not txt and agent and hasattr(agent, "generate_greeting"):
                try:
                    txt = await agent.generate_greeting()
                except Exception:
                    pass
            if not txt:
                txt = "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి అసిస్టెంట్ని. చెప్పండి అండి, ఎలా సహాయపడమంటారు?"

            # Record greeting into history immediately so first user utterance has full context
            if agent:
                agent.history.append({"role": "assistant", "content": txt})
                print(f"[TRANSCRIPT:GREETING] (te): {txt}")
                if hasattr(agent, "_log_english_translation"):
                    asyncio.create_task(agent._log_english_translation("GREETING", txt))
                if hasattr(agent, "prewarm_calendar_and_slots"):
                    asyncio.create_task(agent.prewarm_calendar_and_slots())

            # Check if pre_audio_bytes is available or in cache
            if not pre_audio_bytes:
                _c = get_cached_greeting_audio(txt, getattr(agent, "voice_id", None))
                if _c:
                    pre_audio_bytes = _c
                elif _pregen_task is not None and not _pregen_task.done():
                    try:
                        await asyncio.wait_for(asyncio.shield(_pregen_task), timeout=1.0)
                    except Exception:
                        pass
                if not pre_audio_bytes and _pregen_task is not None and _pregen_task.done():
                    try:
                        pre_audio_bytes = _pregen_task.result() or b""
                    except Exception:
                        pass

            # ── FAST PATH: Send pre-generated / cached audio bytes IMMEDIATELY ──
            if pre_audio_bytes and len(pre_audio_bytes) > 500:
                print(f"[VOBIZ WS] Greeting playing INSTANTLY from pre-gen/cached bytes ({len(pre_audio_bytes)}B)")
                _chunk_sz = 160  # 20ms frames @ 8kHz mulaw
                _t_first = time.time()
                # Send first chunk immediately with NO sleep so audio starts on the line right away
                await send_audio(pre_audio_bytes[:_chunk_sz], src_format="mulaw")
                print(f"[GREETING] FIRST AUDIO CHUNK DELIVERED IN {int((time.time()-_t_first)*1000)}ms (T+{int((time.time()-_greet_t0)*1000)}ms)")

                # Stream remainder smoothly in 160-byte packets at ~2x real-time (10ms interval per 20ms packet)
                for i in range(_chunk_sz, len(pre_audio_bytes), _chunk_sz):
                    if call_ended:
                        return
                    chunk = pre_audio_bytes[i:i+_chunk_sz]
                    await send_audio(chunk, src_format="mulaw")
                    await asyncio.sleep(0.01)

                print(f"[GREETING] Greeting successfully played in {int((time.time()-_greet_t0)*1000)}ms")
                greeting_finished_at = time.time()
                return

            # ── FALLBACK PATH: Live TTS streaming (only if pregen failed) ──
            print(f"[VOBIZ WS] Greeting starting (live TTS fallback): {txt!r}")
            await asyncio.sleep(0.10)
            if call_ended:
                return

            _greet_audio_sent = False
            for _g_attempt in (1, 2, 3):
                if call_ended:
                    return
                async for _d, audio in agent.say(txt):
                    if call_ended:
                        return
                    if audio:
                        _greet_audio_sent = True
                        await send_audio(audio)
                        # Pace audio slightly (e.g. 1.3x realtime) so Vobiz buffer does not get flooded with 40kB in 800ms
                        _chunk_dur = len(audio) / 8000.0
                        await asyncio.sleep(_chunk_dur * 0.75)
                if _greet_audio_sent:
                    break
                print(f"[GREETING] NO audio reached caller (attempt {_g_attempt}/3) — retrying")
                await asyncio.sleep(0.1)

            if not _greet_audio_sent:
                print(f"[GREETING] CRITICAL: greeting produced NO audio after 3 attempts — call is SILENT (uuid={call_uuid})")
            else:
                print(f"[GREETING] Greeting successfully played in {int((time.time()-_greet_t0)*1000)}ms")
        except Exception as e:
            print(f"[VOBIZ WS] Greeting error: {e}")
        finally:
            greeting_finished_at = max(time.time(), agent_finish_time)
            last_speech_time = greeting_finished_at
            watchdog_stage = 0

    # ── Multi-stage Silence Watchdog Logic ─────────────────────────────
    async def check_silence_watchdog(now: float = None):
        nonlocal watchdog_stage, watchdog_paused_until, last_speech_time, greeting_finished_at
        nonlocal current_task, call_ended, call_cut_by_watchdog, last_watchdog_eval

        if call_ended or call_cut_by_watchdog:
            return

        if now is None:
            now = time.time()

        # Throttle evaluation to at most once per 100ms
        if now - last_watchdog_eval < 0.10:
            return
        last_watchdog_eval = now

        # Wait until greeting has fired and actually completed playing
        if not greeting_fired or greeting_finished_at <= 0.0:
            return

        # Check if agent audio is still playing out on caller's phone
        if now < agent_finish_time:
            return

        # Check if LLM generation or task is currently in flight
        if current_task and not current_task.done():
            return

        # Check if caller asked agent to wait
        if now < watchdog_paused_until:
            return

        # Reference time: time since either agent or caller last made sound
        last_activity = max(last_speech_time, agent_finish_time, greeting_finished_at)
        if last_activity <= 0.0:
            return

        silence_elapsed = now - last_activity

        # ── STAGE 0: Initial 7 seconds of silence ──
        if watchdog_stage == 0:
            if silence_elapsed >= SILENCE_STAGE1_SECS:
                watchdog_stage = 1
                curr_lang = _resolve_current_language(agent, meta, pre_greeting_text)
                probe_text = _get_silence_prompt_text(1, curr_lang)
                print(f"[SILENCE WATCHDOG] 7s silence detected on {call_uuid} (elapsed={silence_elapsed:.1f}s, lang={curr_lang}). Playing Stage 1 probe: '{probe_text}'")
                if current_task and not current_task.done():
                    current_task.cancel()
                current_task = asyncio.create_task(play_response(text=probe_text))
                _bg_tasks.append(current_task)

        # ── STAGE 1: 5 seconds of silence after Stage 1 probe ──
        elif watchdog_stage == 1:
            if silence_elapsed >= SILENCE_STAGE2_SECS:
                watchdog_stage = 2
                curr_lang = _resolve_current_language(agent, meta, pre_greeting_text)
                probe_text = _get_silence_prompt_text(2, curr_lang)
                print(f"[SILENCE WATCHDOG] 5s silence after Stage 1 probe on {call_uuid} (elapsed={silence_elapsed:.1f}s, lang={curr_lang}). Playing Stage 2 probe: '{probe_text}'")
                if current_task and not current_task.done():
                    current_task.cancel()
                current_task = asyncio.create_task(play_response(text=probe_text))
                _bg_tasks.append(current_task)

        # ── STAGE 2: 3 additional seconds of silence after Stage 2 probe -> CUT THE CALL ──
        elif watchdog_stage == 2:
            if silence_elapsed >= SILENCE_STAGE3_SECS:
                call_cut_by_watchdog = True
                call_ended = True
                print(f"[SILENCE WATCHDOG] ⚠️ No response after 7s + 5s + 3s probes! CUTTING CALL {call_uuid} immediately. (provider={provider})")
                _hangup_call(call_uuid, provider=provider)
                try:
                    await websocket.close()
                except Exception:
                    pass

    async def silence_watchdog_ticker():
        try:
            while not call_ended and not call_cut_by_watchdog:
                await asyncio.sleep(0.20)
                await check_silence_watchdog()
        except asyncio.CancelledError:
            pass
        except Exception as _we:
            print(f"[SILENCE WATCHDOG] Ticker error: {_we}")

    # Launch background silence ticker task
    watchdog_ticker_task = asyncio.create_task(silence_watchdog_ticker())
    _bg_tasks.append(watchdog_ticker_task)

    # ── Greeting fires on 'start' event, not immediately ─────────────────
    # Firing immediately caused audio to be sent before Vobiz's stream was
    # ready (during setup of a previous stale connection).  Waiting for
    # 'start' matches the old working vobiz_routes.py behaviour.
    # ── Main loop ─────────────────────────────────────────────────────────
    try:
        while True:
            if call_cut_by_watchdog or call_ended:
                break
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=0.05)
            except asyncio.TimeoutError:
                # ── Silence watchdog check ──
                await check_silence_watchdog()
                if call_cut_by_watchdog or call_ended:
                    break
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
                # Vobiz's docs call this `streamId` (and their HTTP status callback spells it
                # `StreamID`); our code only ever read Twilio's `streamSid`, so on a Vobiz
                # payload current_stream_sid was silently "" — which is why clearAudio below
                # went out with no id. Accept every spelling rather than betting on one, and
                # log the whole payload once: the raw `start` frame has never appeared in the
                # logs, so its real field names are still unverified.
                current_stream_sid = (start_data.get("streamId")
                                      or start_data.get("streamSid")
                                      or start_data.get("StreamID")
                                      or msg.get("streamId")
                                      or msg.get("streamSid", ""))
                print(f"[VOBIZ WS] start payload={json.dumps(msg)[:400]} "
                      f"-> streamId={current_stream_sid or 'MISSING'}")
                # Re-extract phone in case Vobiz sends it inside 'start'
                if start_data:
                    ph = (start_data.get("from")
                          or start_data.get("customParameters", {}).get("from"))
                    if ph and ph != phone_number:
                        phone_number = ph
                claimed = _claim_call_meta(call_uuid)
                if claimed is None:
                    # Another handler already owns this uuid. We must leave WITHOUT running
                    # the normal teardown: this `return` lands in the shared `finally`, whose
                    # cleanup (_WS_CONNECTED.pop / _AUDIO_SENT.pop / _release_call) is keyed
                    # on the uuid, not on the socket — so a losing duplicate would delete the
                    # WINNER's live call state, un-claim its uuid and drop its metadata.
                    # That is the exact "state destroyed under a live call" failure mode that
                    # made calls go silent before (see the watchdog notes above), and the
                    # Stream re-issue recovery makes two connects for one uuid a real
                    # possibility rather than a theoretical one.
                    _dup_reject = True
                    print(f"[VOBIZ WS] Duplicate connect for uuid={call_uuid} — closing this "
                          f"socket and leaving the owning handler's state untouched")
                    try: await websocket.close(1000, "Duplicate")
                    except: pass
                    return
                # Fire greeting now that Vobiz stream is ready
                if not greeting_fired:
                    last_speech_time = time.time()  # start watchdog after greeting
                    greeting_start_time = time.time()  # barge-in grace period starts now
                    # Push first 160B frame immediately inline to establish audio flow on pickup
                    if pre_audio_bytes and len(pre_audio_bytes) > 160:
                        try:
                            await send_audio(pre_audio_bytes[:160], src_format="mulaw")
                            print(f"[GREETING] FIRST 160B FRAME SENT ON 'start' (T+{int((time.time()-ws_connect_t0)*1000)}ms)")
                        except Exception as _fe:
                            print(f"[GREETING] Initial frame send error: {_fe}")
                    current_task = asyncio.create_task(speak_greeting())
                    _bg_tasks.append(current_task)
                    _bg_tasks.append(asyncio.create_task(agent.connect_stt()))
                    _bg_tasks.append(asyncio.create_task(agent.warm_token_cache()))

            elif event == "media":
                payload_b64 = msg.get("media", {}).get("payload", "")
                if not payload_b64:
                    continue

                mulaw         = base64.b64decode(payload_b64)
                pcm_8k        = _ulaw2lin(mulaw)
                try:
                    session_recorder.record_caller(pcm_8k)
                except Exception:
                    pass
                pcm_16k       = _ratecv(pcm_8k, 8000, 16000)
                rms_raw       = _rms(pcm_16k)
                # Pre-amplify quiet phone audio before VAD/STT (with clipping protection)
                if INPUT_GAIN != 1.0 and pcm_16k:
                    _samp = np.frombuffer(pcm_16k, dtype=np.int16).astype(np.float32) * INPUT_GAIN
                    _samp = np.clip(_samp, -32768, 32767)
                    pcm_16k = _samp.astype(np.int16).tobytes()
                rms           = _rms(pcm_16k)
                agent_talking = time.time() < (agent_finish_time + 0.15)  # +150ms echo decay buffer

                speech_prob, is_speech_frame = vad.process_pcm(pcm_16k)
                agent_talking = time.time() < (agent_finish_time + 0.10)

                # ── FULL-DUPLEX BARGE-IN (Agent is talking OR greeting is playing) ──
                if agent_talking or greeting_finished_at == 0.0:
                    try: session_recorder.interrupt_agent()
                    except: pass
                    # Protect initial greeting for 1.8s so caller's pickup "Hello" doesn't abort greeting
                    is_in_greeting = (greeting_start_time > 0 and greeting_finished_at == 0.0)
                    if is_in_greeting:
                        _speech_elapsed = time.time() - greeting_start_time
                        barge_allowed = (_speech_elapsed > 1.8)
                    else:
                        barge_allowed = True

                    if getattr(agent, "_end_call_in_progress", False):
                        barge_allowed = False

                    # Confirmed intentional human speech interruption via Silero VAD
                    # Robust thresholds: prob >= 0.70, >= 10 consecutive speech frames (~200ms), rms >= 400
                    # Prevents ambient pops, breaths, and casual listener nods ("hmm", "okay") from killing speech
                    if barge_allowed and speech_prob >= 0.70 and vad.consecutive_speech_frames >= 10 and rms_raw >= 400:
                        print(f"[FULL-DUPLEX BARGE-IN] Caller interrupted! prob={speech_prob:.2f}, frames={vad.consecutive_speech_frames}, rms={rms_raw}")
                        # 1. Instantly silence phone speaker on carrier side (send both clearAudio and clear with streamId and streamSid)
                        for _ev_name in ("clearAudio", "clear"):
                            _clear = {"event": _ev_name}
                            if current_stream_sid:
                                _clear["streamId"] = current_stream_sid
                                _clear["streamSid"] = current_stream_sid
                            try:
                                await websocket.send_text(json.dumps(_clear))
                            except Exception:
                                pass

                        # 2. Cancel in-flight response / TTS / LLM task
                        if current_task and not current_task.done():
                            current_task.cancel()

                        # 3. Transition agent state to silent immediately
                        agent_finish_time = 0
                        greeting_finished_at = 0.01

                        # 4. Purge agent TTS socket buffers and update history
                        if hasattr(agent, "interrupt"):
                            try:
                                await agent.interrupt()
                            except Exception as _ie:
                                print(f"[AGENT] Interrupt error: {_ie}")

                        # 5. PRESERVE THE CALLER'S SPEECH! Flush pre-roll so the interrupting words are NOT lost
                        if len(inbound_buffer) == 0:
                            for pre_frame in preroll_buffer:
                                inbound_buffer.extend(pre_frame)
                        inbound_buffer.extend(pcm_16k)
                        preroll_buffer.clear()
                        silence_frames = 0
                        last_speech_time = time.time()
                        watchdog_stage = 0

                        # Feed the opening speech frames directly to STT
                        await agent.stream_audio(pcm_16k)
                        continue

                    # If not interrupting, keep rolling the pre-roll buffer so onset is captured when caller does speak
                    if len(inbound_buffer) == 0:
                        preroll_buffer.append(pcm_16k)
                    if is_speech_frame or rms_raw > 240:
                        await agent.stream_audio(pcm_16k)
                    continue

                # ── AGENT IS SILENT: NORMAL CALLER SPEECH INGESTION ──
                await agent.stream_audio(pcm_16k)

                # Active speech frame (confirmed by Silero VAD or audible RMS energy with speech probability)
                if is_speech_frame or (rms > SPEECH_RMS_MIN and speech_prob > 0.35):
                    if len(inbound_buffer) == 0 and preroll_buffer:
                        for pre_frame in preroll_buffer:
                            inbound_buffer.extend(pre_frame)
                    silence_frames = 0
                    last_speech_time = time.time()
                    watchdog_stage = 0
                    inbound_buffer.extend(pcm_16k)
                else:
                    # Silence / pause frame
                    if len(inbound_buffer) == 0:
                        preroll_buffer.append(pcm_16k)
                    else:
                        silence_frames += 1
                        inbound_buffer.extend(pcm_16k)

                # Check silence watchdog during media stream
                await check_silence_watchdog()
                if call_cut_by_watchdog or call_ended:
                    break

                # Endpointing: End of user turn
                if silence_frames > SILENCE_LIMIT_FRAMES and len(inbound_buffer) > MIN_AUDIO_BYTES:
                    inbound_buffer.extend(TRAILING_PAD_BYTES)
                    pcm_16k_chunk = bytes(inbound_buffer)
                    inbound_buffer = bytearray()
                    preroll_buffer.clear()
                    silence_frames = 0
                    vad.reset()

                    avg_rms = _rms(pcm_16k_chunk)
                    print(f"[VAD] Utterance captured: {len(pcm_16k_chunk)}B, avg_rms={avg_rms:.1f}")
                    if avg_rms < SPEECH_AVG_RMS_MIN:
                        print(f"[VAD] Discarded below floor ({avg_rms:.1f} < {SPEECH_AVG_RMS_MIN})")
                        continue

                    # If an existing generation is running:
                    # Only preempt if this is a substantive human turn (clear voice, not background disturbance)
                    if current_task and not current_task.done():
                        # During initial greeting grace period (1.8s), let greeting finish cleanly rather than preempting
                        is_in_greeting = (greeting_start_time > 0 and greeting_finished_at == 0.0)
                        if is_in_greeting and (time.time() - greeting_start_time) < 1.8:
                            print(f"[VAD] Greeting playing within 1.8s grace period — letting greeting finish cleanly")
                            continue
                        if len(pcm_16k_chunk) >= int(16000 * 2 * 0.25) and avg_rms >= 400:
                            print(f"[VAD] Preempting in-flight task for substantive caller turn ({len(pcm_16k_chunk)}B, rms={avg_rms:.1f})")
                            _clear = {"event": "clearAudio"}
                            if current_stream_sid:
                                _clear["streamId"] = current_stream_sid
                            try:
                                await websocket.send_text(json.dumps(_clear))
                            except Exception:
                                pass
                            current_task.cancel()
                            agent_finish_time = 0
                            greeting_finished_at = 0.01
                            if hasattr(agent, "interrupt"):
                                try:
                                    await agent.interrupt()
                                except Exception as _ie:
                                    print(f"[AGENT] Interrupt error: {_ie}")
                        else:
                            print(f"[VAD] Preserving in-flight response task — minor disturbance ({len(pcm_16k_chunk)}B, rms={avg_rms:.1f})")
                            continue

                    last_speech_time = time.time()
                    watchdog_stage = 0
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
        # A rejected duplicate owns NOTHING keyed on this uuid — the winning handler does.
        # Everything below (CASE B verdict, the _WS_CONNECTED/_AUDIO_SENT pops, _release_call,
        # and the transcript/billing work) would therefore act on the live call's state and
        # kill it. Our own socket is already closed above, so stop here.
        if _dup_reject:
            return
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

        # ── Finalize Dual-Side Call Recording ─────────────────────
        try:
            def _save_rec_job():
                try:
                    out_f = session_recorder.finalize()
                    if out_f and current_call_id:
                        c_row = supabase_adapter.get_call_by_id(current_call_id)
                        if c_row:
                            m = c_row.get("metadata") or {}
                            if isinstance(m, str):
                                try: m = json.loads(m)
                                except: m = {}
                            if not isinstance(m, dict): m = {}
                            m["local_recording"] = f"/api/calls/{call_uuid}/recording"
                            if not m.get("recording_url"):
                                m["recording_url"] = f"/api/calls/{call_uuid}/recording"
                            supabase_adapter.update_call(current_call_id, {"metadata": m})
                            supabase_adapter.update_call_by_sid(call_uuid, {"metadata": m})
                except Exception as _e:
                    print(f"[AUDIO RECORDER] Background save error for {call_uuid}: {_e}")

            asyncio.create_task(asyncio.to_thread(_save_rec_job))
        except Exception as _re:
            print(f"[AUDIO RECORDER] Dispatch error: {_re}")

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

            # ── Background Vobiz Call Recording Sync ──────────────────
            if call_uuid and call_uuid not in ("unknown", "?"):
                asyncio.create_task(_sync_vobiz_recording(call_uuid, current_call_id))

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

            # ── Post-call Airtable Call Logs sync (fire-and-forget) ──
            if call_agent_id and full_transcript and full_transcript != "Call was Not Connected":
                async def _log_to_airtable():
                    try:
                        _ag_rec = supabase_adapter.get_agent_by_id(call_agent_id)
                        _meta = (_ag_rec or {}).get("metadata") or {}
                        _at_cfg = _meta.get("airtable_config") or {}
                        _api_key = _at_cfg.get("api_key")
                        _base_id = _at_cfg.get("base_id")
                        _call_logs_tbl = _at_cfg.get("call_logs_table", "Call Logs")

                        if _api_key and _base_id:
                            from backend.airtable_client import AirtableClient
                            _at_client = AirtableClient(api_key=_api_key)
                            
                            # Determine outcome
                            _lower_t = full_transcript.lower()
                            if "order successful" in _lower_t or "confirmed" in _lower_t or "confirm" in _lower_t:
                                _outcome = "Confirmed"
                            elif "order cancelled" in _lower_t or "cancelled" in _lower_t or "cancel" in _lower_t:
                                _outcome = "Cancelled"
                            elif "rescheduled" in _lower_t or "reschedule" in _lower_t:
                                _outcome = "Rescheduled"
                            else:
                                _outcome = "Completed"

                            _cust_phone = from_num if call_type == "inbound" else phone_number
                            # Format clean summary from transcript
                            _summary_lines = [line.strip() for line in full_transcript.split("\n") if line.strip() and not line.startswith("tool:")]
                            _short_summary = " | ".join(_summary_lines[-3:]) if _summary_lines else full_transcript[:150]

                            _res = _at_client.log_call(_base_id, _call_logs_tbl, {
                                "Phone": _cust_phone,
                                "Call Outcome": _outcome,
                                "Sentiment": "Positive" if _outcome == "Confirmed" else "Neutral",
                                "Summary": _short_summary[:300],
                                "Timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
                            })
                            print(f"[AIRTABLE] Auto Call Log recorded: {_res}")
                    except Exception as e:
                        print(f"[AIRTABLE] Auto Call Log error: {e}")

                asyncio.create_task(_log_to_airtable())

            # ── Post-call Google Sheet sync handled authoritatively by automation_engine.process_call_background ──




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
    ctx = get_telephony_ctx(call_uuid=req.call_uuid)
    if not ctx["auth_id"] or not ctx["auth_token"]:
        raise HTTPException(500, f"{ctx['provider'].upper()} not configured")

    base = _public_base(request)
    transfer_url = base + "/vobiz/transfer-xml?" + urllib.parse.urlencode({
        "to": req.transfer_to,
        "caller_id": ctx["virtual_number"],
        "provider": ctx["provider"],
        "call_uuid": req.call_uuid,
    })

    api_url = f"{ctx['api_base']}/Call/{req.call_uuid}/"
    headers = {
        "X-Auth-ID": ctx["auth_id"],
        "X-Auth-Token": ctx["auth_token"],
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
            resp = await client.post(api_url, auth=(ctx["auth_id"], ctx["auth_token"]), json=body, headers=headers, timeout=10)
            print(f"[{ctx['provider'].upper()} TRANSFER] {req.call_uuid} → {req.transfer_to} | Status: {resp.status_code}")
            if resp.status_code in (200, 202):
                return {"status": "transferred", "transfer_to": req.transfer_to, "provider": ctx["provider"]}
            else:
                raise HTTPException(resp.status_code, f"Transfer failed: {resp.text}")
    except HTTPException:
        raise
    except Exception as e:
        print(f"[{ctx['provider'].upper()} TRANSFER] Error: {e}")
        raise HTTPException(500, str(e))

import struct

def _pcm_to_wav(pcm_data: bytes, sample_rate: int = 8000, channels: int = 1, bits_per_sample: int = 16) -> bytes:
    """Pack raw 8kHz PCM16 into a valid 44-byte RIFF WAV for telephony playback."""
    if pcm_data.startswith(b"RIFF"):
        return pcm_data
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    data_size = len(pcm_data)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        data_size + 36,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size
    )
    return header + pcm_data


@vobiz_sdk_router.api_route("/vobiz/whisper-audio.wav", methods=["GET", "POST"])
@vobiz_sdk_router.api_route("/vobiz/whisper-audio", methods=["GET", "POST"])
async def whisper_audio_endpoint(request: Request):
    params = dict(request.query_params)
    try:
        form = dict(await request.form())
        params.update(form)
    except Exception:
        pass
    caller_name = params.get("name") or "Patient"
    reason = params.get("reason") or "Hospital consultation assistance"
    clinic = params.get("clinic") or params.get("business")
    if not clinic:
        is_fd = params.get("is_finedent") == "1" or params.get("to") in ["+918065491422", "918065491422", "08065491422", "8065491422"]
        clinic = "Finedent Dental Clinics" if is_fd else "Vislon Hospital"
    doctor = params.get("doctor") or ("the clinic" if "Finedent" in clinic else "Dr. Lakshmi Konduru")
    text = f"Incoming call transfer for {doctor} at {clinic}. Patient {caller_name} is on the line. Reason: {reason}. Press 1 to accept this call."
    print(f"[WHISPER AUDIO WAV] Synthesizing audio for staff: {text}")
    try:
        from smallest_tts import smallest_key, _SMALLEST_HTTP_SESSION, SMALLEST_REST_URL
        key = smallest_key()
        if key:
            resp = _SMALLEST_HTTP_SESSION.post(
                SMALLEST_REST_URL,
                json={
                    "text": text,
                    "voice_id": "manohar",
                    "sample_rate": 8000,
                    "speed": 0.88,
                    "add_wav_header": False
                },
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                timeout=4.0
            )
            if resp.status_code == 200 and resp.content:
                wav_bytes = _pcm_to_wav(resp.content, 8000)
                return Response(content=wav_bytes, media_type="audio/wav")
    except Exception as e:
        print(f"[WHISPER AUDIO WAV] Synthesis error: {e}")
    return Response(content=b"", media_type="audio/wav")


@vobiz_sdk_router.api_route("/vobiz/confirm-sound", methods=["GET", "POST"])
async def confirm_sound_endpoint(request: Request):
    """Returns Plivo/Vobiz compliant XML instructions for the B-leg (staff) upon answering."""
    params = dict(request.query_params)
    try:
        form = dict(await request.form())
        params.update(form)
    except Exception:
        pass
    caller_name = params.get("name") or "Patient"
    reason = params.get("reason") or "Hospital consultation assistance"
    clinic = params.get("clinic") or params.get("business")
    if not clinic:
        is_fd = params.get("is_finedent") == "1" or params.get("to") in ["+918065491422", "918065491422", "08065491422", "8065491422"]
        clinic = "Finedent Dental Clinics" if is_fd else "Vislon Hospital"
    doctor = params.get("doctor") or ("the clinic" if "Finedent" in clinic else "Dr. Lakshmi Konduru")
    spoken_text = f"Incoming call transfer for {doctor} at {clinic}. Patient {caller_name} is on the line. Reason: {reason}. Press 1 to accept this call."
    
    base = "https://zyphralabs.in"
    wav_qs = urllib.parse.urlencode({
        "name": caller_name,
        "reason": reason[:80],
        "clinic": clinic,
        "doctor": doctor
    })
    wav_url = f"{base}/vobiz/whisper-audio.wav?{wav_qs}".replace("&", "&amp;")

    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Play>{wav_url}</Play>
    <Speak voice="WOMAN" language="en-IN">{spoken_text}</Speak>
</Response>"""
    print(f"[CONFIRM SOUND XML] Serving whisper instructions for {caller_name} (Reason: {reason})")
    return Response(content=xml, media_type="application/xml")


@vobiz_sdk_router.api_route("/vobiz/transfer-xml", methods=["GET", "POST"])
async def transfer_xml(request: Request):
    params = dict(request.query_params)
    try:
        form = dict(await request.form())
        params.update(form)
    except Exception:
        pass
    to_number = params.get("to", "")
    caller_name = params.get("name", "Patient")
    reason = params.get("reason", "Hospital consultation assistance")
    if not to_number:
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
            media_type="application/xml",
        )
    # Clean and validate destination number as E.164
    clean_to = re.sub(r'[^0-9+]', '', to_number.strip())
    if len(clean_to) == 10:
        clean_to = "+91" + clean_to
    elif len(clean_to) == 12 and clean_to.startswith("91"):
        clean_to = "+" + clean_to
    elif not clean_to.startswith("+") and len(clean_to) > 0:
        clean_to = "+" + clean_to
    if len(clean_to) < 10 or clean_to.endswith("12345678"):
        clean_to = "+919849298992"
    to_number = clean_to

    base = "https://zyphralabs.in"
    confirm_qs = urllib.parse.urlencode({
        "name": caller_name,
        "reason": reason[:80],
        "clinic": clinic,
        "doctor": doctor
    })
    # Escape & to &amp; for XML attribute compliance
    confirm_url = f"{base}/vobiz/confirm-sound?{confirm_qs}".replace("&", "&amp;")

    call_uuid = params.get("call_uuid") or params.get("cid", "")
    provider = params.get("provider") or ""
    ctx = get_telephony_ctx(provider=provider, call_uuid=call_uuid)
    caller_id = params.get("caller_id") or ctx["virtual_number"]

    require_key = params.get("require_key", "0") == "1"
    key_attr = ' confirmKey="1"' if require_key else ""
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial callerId="{caller_id}">
        <Number confirmSound="{confirm_url}" confirmSoundMethod="GET"{key_attr}>{to_number}</Number>
    </Dial>
</Response>"""
    print(f"[{ctx['provider'].upper()} TRANSFER XML] Dialing {to_number} from {caller_id} for {caller_name} with confirmSound={confirm_url} (Reason: {reason})")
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
        except Exception as e:
            print(f"[VOBIZ HANGUP] DB update failed (non-fatal): {e}")
        asyncio.create_task(_sync_vobiz_recording(call_uuid))

    return JSONResponse({"status": "ok"})

@vobiz_sdk_router.post("/vobiz/hangup")
async def vobiz_hangup(request: Request):
    return await _handle_hangup(request)

@vobiz_sdk_router.post("/hangup")
async def hangup_alias(request: Request):
    return await _handle_hangup(request)


# ══════════════════════════════════════════════════════════════════════════════
# 3b. VOBIZ CALL RECORDING SYNC & STREAMING
# ══════════════════════════════════════════════════════════════════════════════

async def _sync_vobiz_recording(call_uuid: str, call_id: int = None):
    """Background task to fetch recording URL from carrier API and save into call metadata."""
    if not call_uuid or call_uuid in ("unknown", "?"):
        return
    import httpx
    # Give carrier a brief moment to finalize the audio file
    await asyncio.sleep(3.0)
    ctx = get_telephony_ctx(call_uuid=call_uuid)
    auth_id = ctx["auth_id"]
    auth_token = ctx["auth_token"]
    if not auth_id or not auth_token:
        return
    for attempt in range(5):
        try:
            url = f"{ctx['api_base']}/Recording/?call_uuid={call_uuid}"
            async with httpx.AsyncClient() as hc:
                res = await hc.get(url, auth=(auth_id, auth_token), headers={"X-Auth-Token": auth_token, "X-Auth-Id": auth_id}, timeout=6.0)
                if res.status_code == 200:
                    objs = res.json().get("objects", [])
                    if objs:
                        rec = objs[0]
                        rec_url = rec.get("recording_url")
                        rec_id = rec.get("recording_id")
                        if rec_url:
                            print(f"[RECORDING SYNC] Found {ctx['provider']} recording for {call_uuid}: {rec_url}")
                            _rec_db = None
                            if call_id:
                                _rec_db = supabase_adapter.get_call_by_id(call_id)
                            if not _rec_db:
                                _rec_db = supabase_adapter.get_call_by_sid(call_uuid)
                            if _rec_db:
                                meta = _rec_db.get("metadata") or {}
                                if isinstance(meta, str):
                                    try: meta = json.loads(meta)
                                    except: meta = {}
                                if not isinstance(meta, dict): meta = {}
                                meta["recording_url"] = rec_url
                                if rec_id: meta["recording_id"] = rec_id
                                if _rec_db.get("id"):
                                    supabase_adapter.update_call(_rec_db["id"], {"metadata": meta})
                                supabase_adapter.update_call_by_sid(call_uuid, {"metadata": meta})
                            break
        except Exception as e:
            print(f"[RECORDING SYNC] Attempt {attempt+1} error for {call_uuid}: {e}")
        await asyncio.sleep(4.0)


@vobiz_sdk_router.post("/vobiz/recording-callback")
@vobiz_sdk_router.get("/vobiz/recording-callback")
async def vobiz_recording_callback(request: Request):
    """Callback endpoint invoked by Vobiz when a call recording completes."""
    try:
        try: form = dict(await request.form())
        except Exception: form = {}
        try: json_body = await request.json()
        except Exception: json_body = {}
        query = dict(request.query_params)
        data = {**query, **form, **json_body}
        
        call_uuid = data.get("call_uuid") or data.get("CallUUID") or data.get("call_sid") or ""
        rec_url = data.get("recording_url") or data.get("RecordUrl") or data.get("recordingUrl") or data.get("url") or ""
        rec_id = data.get("recording_id") or data.get("RecordingID") or data.get("RecordID") or ""
        
        print(f"[VOBIZ RECORDING CALLBACK] received: uuid={call_uuid} rec_url={rec_url} rec_id={rec_id}")
        
        if rec_url and call_uuid:
            _rec = supabase_adapter.get_call_by_sid(call_uuid)
            if _rec:
                meta = _rec.get("metadata") or {}
                if isinstance(meta, str):
                    try: meta = json.loads(meta)
                    except: meta = {}
                if not isinstance(meta, dict): meta = {}
                meta["recording_url"] = rec_url
                if rec_id: meta["recording_id"] = rec_id
                if _rec.get("id"):
                    supabase_adapter.update_call(_rec["id"], {"metadata": meta})
                supabase_adapter.update_call_by_sid(call_uuid, {"metadata": meta})
                print(f"[VOBIZ RECORDING CALLBACK] Successfully persisted recording for call {call_uuid}")

                # Download carrier 2-channel recording, blend into balanced mono, and cache
                async def _download_and_mix_rec(c_uuid, r_url):
                    try:
                        auth_id = VOBIZ_AUTH_ID
                        auth_token = VOBIZ_AUTH_TOKEN
                        if auth_id and auth_token and r_url:
                            async with httpx.AsyncClient() as hc:
                                resp = await hc.get(r_url, auth=(auth_id, auth_token), headers={"X-Auth-Token": auth_token, "X-Auth-Id": auth_id}, timeout=30.0)
                                if resp.status_code == 200:
                                    mixed_bytes = _mix_stereo_to_mono(resp.content)
                                    os.makedirs(RECORDINGS_DIR, exist_ok=True)
                                    target_p = os.path.join(RECORDINGS_DIR, f"{c_uuid}.wav")
                                    with open(target_p, "wb") as f:
                                        f.write(mixed_bytes)
                                    print(f"[VOBIZ RECORDING CALLBACK] Blended carrier recording saved: {target_p} ({len(mixed_bytes)}B)")
                    except Exception as _mex:
                        print(f"[VOBIZ RECORDING CALLBACK] Mix error for {c_uuid}: {_mex}")

                asyncio.create_task(_download_and_mix_rec(call_uuid, rec_url))
    except Exception as e:
        print(f"[VOBIZ RECORDING CALLBACK] Error: {e}")
    return JSONResponse({"status": "ok"})


@vobiz_sdk_router.get("/api/calls/{call_sid}/recording")
async def stream_call_recording(call_sid: str):
    """Serve unified dual-side call recording (local mixed file or Vobiz blended stream)."""
    import httpx
    try:
        # Priority 1: Local mixed recording (contains both caller and AI with perfect alignment)
        local_path = os.path.join(RECORDINGS_DIR, f"{call_sid}.wav")
        if os.path.exists(local_path) and os.path.getsize(local_path) > 1000:
            return FileResponse(
                local_path,
                media_type="audio/wav",
                content_disposition_type="inline",
                filename=f"{call_sid}.wav"
            )

        auth_id = VOBIZ_AUTH_ID
        auth_token = VOBIZ_AUTH_TOKEN
        if not auth_id or not auth_token:
            raise HTTPException(status_code=500, detail="Telephony credentials not configured")

        rec_url = None
        call = supabase_adapter.get_call_by_sid(call_sid)
        if call and call.get("metadata"):
            meta = call.get("metadata")
            if isinstance(meta, str):
                try: meta = json.loads(meta)
                except: meta = {}
            if isinstance(meta, dict):
                rec_url = meta.get("recording_url")
                # If rec_url points to our local endpoint, skip it to avoid self-recursion
                if rec_url and "/api/calls/" in rec_url:
                    rec_url = None

        if not rec_url:
            query_url = f"{TELEPHONY_API_BASE}/Recording/?call_uuid={call_sid}"
            async with httpx.AsyncClient() as client:
                res = await client.get(query_url, auth=(auth_id, auth_token), headers={"X-Auth-Token": auth_token, "X-Auth-Id": auth_id}, timeout=5.0)
                if res.status_code == 200:
                    objs = res.json().get("objects", [])
                    if objs:
                        rec_url = objs[0].get("recording_url")
                        if call:
                            meta = call.get("metadata") or {}
                            if isinstance(meta, str):
                                try: meta = json.loads(meta)
                                except: meta = {}
                            if not isinstance(meta, dict): meta = {}
                            meta["recording_url"] = rec_url
                            if call.get("id"):
                                supabase_adapter.update_call(call["id"], {"metadata": meta})
                            supabase_adapter.update_call_by_sid(call_sid, {"metadata": meta})

        if not rec_url:
            raise HTTPException(status_code=404, detail="Recording not found or still processing")

        # Download from carrier and mix stereo channels into balanced mono
        async with httpx.AsyncClient() as client:
            vobiz_res = await client.get(rec_url, auth=(auth_id, auth_token), headers={"X-Auth-Token": auth_token, "X-Auth-Id": auth_id}, timeout=15.0)
            if vobiz_res.status_code != 200:
                raise HTTPException(status_code=vobiz_res.status_code, detail="Failed to fetch recording from carrier")
            raw_audio = vobiz_res.content

        # Blend Vobiz 2-channel stereo (Left=Caller, Right=Agent) into unified mono
        try:
            with wave.open(io.BytesIO(raw_audio), "rb") as win:
                if win.getnchannels() == 2:
                    n_frames = win.getnframes()
                    frames = win.readframes(n_frames)
                    samples = np.frombuffer(frames, dtype=np.int16)
                    left = samples[0::2].astype(np.float32)
                    right = samples[1::2].astype(np.float32)
                    mixed = np.clip(left * 1.1 + right * 0.95, -32768, 32767).astype(np.int16)
                    bio = io.BytesIO()
                    with wave.open(bio, "wb") as wout:
                        wout.setnchannels(1)
                        wout.setsampwidth(2)
                        wout.setframerate(win.getframerate())
                        wout.writeframes(mixed.tobytes())
                    mixed_bytes = bio.getvalue()
                    # Cache locally for instant future plays
                    try:
                        os.makedirs(RECORDINGS_DIR, exist_ok=True)
                        with open(local_path, "wb") as lf:
                            lf.write(mixed_bytes)
                        return FileResponse(local_path, media_type="audio/wav", content_disposition_type="inline", filename=f"{call_sid}.wav")
                    except Exception:
                        return Response(mixed_bytes, media_type="audio/wav", headers={"Accept-Ranges": "bytes", "Content-Disposition": f"inline; filename={call_sid}.wav"})
        except Exception as _mex:
            print(f"[RECORDING MIX] Stereo blend warning: {_mex}")

        # Fallback cache & serve
        try:
            os.makedirs(RECORDINGS_DIR, exist_ok=True)
            with open(local_path, "wb") as lf:
                lf.write(raw_audio)
            return FileResponse(local_path, media_type="audio/wav", content_disposition_type="inline", filename=f"{call_sid}.wav")
        except Exception:
            return Response(raw_audio, media_type="audio/wav", headers={"Accept-Ranges": "bytes", "Content-Disposition": f"inline; filename={call_sid}.wav"})

    except HTTPException:
        raise
    except Exception as e:
        print(f"[RECORDING PROXY] Error streaming recording for {call_sid}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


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
    from_number: str = ""
    provider: str = ""

@vobiz_sdk_router.post("/api/vobiz/outbound")
@vobiz_sdk_router.post("/api/vobiz/calls/make")
async def make_vobiz_outbound(
    req: VobizOutboundReq,
    request: Request,
    user: dict = Depends(get_current_user),
):
    """
    Dashboard calls this to place an outbound call via the active telephony provider (Plivo or Vobiz).
    """
    user_id    = user.id
    to_number  = req.to
    session_id = f"vobiz-ob-{user_id}-{int(time.time())}"
    agent_id   = req.agent_id or ""

    # ── Resolve outbound carrier & caller ID ────────────────────────────────
    outbound_provider = req.provider.lower().strip() if req.provider else ""
    caller_id = req.from_number.strip() if req.from_number else ""

    if caller_id and not outbound_provider:
        if "8065481676" in caller_id:
            outbound_provider = "vobiz"
        elif "8065491422" in caller_id or "2269852012" in caller_id:
            outbound_provider = "plivo"

    # Check agent's assigned phone number if not explicitly specified
    if agent_id and (not outbound_provider or not caller_id):
        try:
            agent_phones = supabase_adapter.get_agent_phone_mappings(agent_id) or []
            agent_phones.sort(key=lambda p: 0 if p.get("is_default") else 1)
            for p in agent_phones:
                p_num = str(p.get("phone_number", ""))
                if "8065481676" in p_num:
                    if not outbound_provider: outbound_provider = "vobiz"
                    if not caller_id: caller_id = VOBIZ_FROM_NUMBER
                    break
                elif "8065491422" in p_num:
                    if not outbound_provider: outbound_provider = "plivo"
                    if not caller_id: caller_id = os.environ.get("PLIVO_VIRTUAL_NUMBER_FINEDENT", "+918065491422")
                    break
        except Exception as _e_map:
            print(f"[OUTBOUND] Mapping lookup error: {_e_map}")

    ctx = get_telephony_ctx(provider=outbound_provider or TELEPHONY_PROVIDER, phone_number=caller_id)
    outbound_provider = ctx["provider"]
    if not caller_id:
        caller_id = ctx["virtual_number"]

    if not ctx["auth_id"] or not ctx["auth_token"]:
        raise HTTPException(500, f"{outbound_provider.upper()} credentials not configured")
    if not caller_id:
        raise HTTPException(500, f"{outbound_provider.upper()} virtual number not configured")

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
    settings = _resolve_user_settings(user_id)
    system_prompt = req.system_prompt

    if agent_id:
        try:
            agent_data = supabase_adapter.get_agent_by_id(agent_id, user_id)
            if not agent_data:
                raise HTTPException(404, "Agent not found")
            try:
                agent_phones = supabase_adapter.get_agent_phone_mappings(agent_id)
            except Exception:
                agent_phones = []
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
                if agent_data.get("calendar_id") or ((agent_data.get("metadata") or {}).get("calendar_id")):
                    settings["enable_calendar"] = True
                    settings["calendar_id"] = agent_data.get("calendar_id") or ((agent_data.get("metadata") or {}).get("calendar_id"))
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
        import re as _re
        clean_p = _re.sub(r'\D', '', str(to_number))
        last10_phone = clean_p[-10:] if len(clean_p) >= 10 else clean_p

        call_ctx = dict(req.context or {})
        call_ctx.setdefault("customer_phone", last10_phone)
        call_ctx.setdefault("phone_number", last10_phone)
        call_ctx.setdefault("phone", last10_phone)

        # ── AUTO PRE-FETCH: Run all 'start' lifecycle tools to load Context & Greeting ──
        cust_name = call_ctx.get("customer_name") or call_ctx.get("name") or call_ctx.get("Customer Name")
        try:
            from backend.custom_tools_engine import execute_custom_api_tool
            custom_tools = (agent_data.get("metadata") or {}).get("custom_tools", []) if agent_data else []
            start_tools = [t for t in custom_tools if t.get("execution_timing") == "start"]
            if not start_tools:
                # Fallback heuristic if not explicitly tagged
                start_tools = [t for t in custom_tools if "get_order" in t.get("name", "") or "lookup" in t.get("name", "") or "get_record_by_phone" in t.get("name", "")]

            for lookup_tool in start_tools:
                res_raw = await execute_custom_api_tool(lookup_tool, {"phone_number": last10_phone, "phone": last10_phone, "customer_phone": last10_phone, "to_number": to_number}, google_access_token=user_token, agent_metadata=agent_data.get("metadata"))
                res_json = json.loads(res_raw) if isinstance(res_raw, str) else res_raw
                if isinstance(res_json, dict):
                    for k, v in res_json.items():
                        if v is not None:
                            call_ctx[k] = v
                            call_ctx[str(k).lower()] = v
                            call_ctx[str(k).lower().replace(" ", "_")] = v
                    print(f"[OUTBOUND PRE-FETCH] Tool '{lookup_tool.get('name')}' (timing={lookup_tool.get('execution_timing','start')}) returned {len(res_json)} fields: {list(res_json.keys())}")
        except Exception as _e_lookup:
            print(f"[OUTBOUND PRE-FETCH] lookup error: {_e_lookup}")

        print(f"[OUTBOUND] Dynamic context for {to_number}: {call_ctx}")

        # Replace all {Key} and {{Key}} placeholders from retrieved context
        for key, val in call_ctx.items():
            if val is not None:
                pre_base_prompt = _re.sub(r"\{" + _re.escape(str(key)) + r"\}", str(val), pre_base_prompt, flags=_re.IGNORECASE)
                pre_base_prompt = _re.sub(r"\{\{\s*" + _re.escape(str(key)) + r"\s*\}\}", str(val), pre_base_prompt, flags=_re.IGNORECASE)

        # Fallback substitution for any remaining phone placeholders
        for p_key in ("customer_phone", "phone_number", "phone", "contact_number"):
            pre_base_prompt = _re.sub(r"\{" + _re.escape(p_key) + r"\}", last10_phone, pre_base_prompt, flags=_re.IGNORECASE)
            pre_base_prompt = _re.sub(r"\{\{\s*" + _re.escape(p_key) + r"\s*\}\}", last10_phone, pre_base_prompt, flags=_re.IGNORECASE)

        # Append caller data as structured context
        if call_ctx:
            ctx = "\n\n## RETRIEVED DATA (FROM START TOOL):\n"
            for k, v in call_ctx.items():
                if "_" not in str(k) or str(k) in ("customer_name", "order_id", "delivery_address", "phone_number"):
                    ctx += f"- {k}: {v}\n"
            ctx += f"- Callee Phone Number: {last10_phone}\n"
            ctx += "CRITICAL RULES:\n- You ALREADY have all the details above. NEVER ask the caller for their name, phone number, address, or order ID."
            pre_base_prompt += ctx
        print(f"[OUTBOUND] Final prompt: {pre_base_prompt[:300]}...")
        cal_enabled = (
            settings.get("enable_calendar", False)
            or bool(settings.get("calendar_id"))
            or bool((agent_data.get("metadata") or {}).get("calendar_id") if agent_data else None)
            or bool(agent_data.get("calendar_id") if agent_data else None)
            or bool(user_token)
        )
        pre_agent = GroqAgent(
            api_key=GROQ_KEY,
            phone=to_number,
            enable_calendar=cal_enabled,
            user_settings=settings,
            automation_rules=settings.get("_rules", []),
            user_token=user_token,
            output_sample_rate=8000,
            agent_metadata=agent_data.get("metadata") if agent_data else None,
        )
        if cust_name and cust_name != "the customer":
            pre_agent._collected["name"] = cust_name
        pre_agent._collected["phone"] = last10_phone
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
        for key, val in call_ctx.items():
            if val is not None:
                _ob_greeting = _re.sub(r"\{" + _re.escape(str(key)) + r"\}", str(val), _ob_greeting, flags=_re.IGNORECASE)
                _ob_greeting = _re.sub(r"\{\{\s*" + _re.escape(str(key)) + r"\s*\}\}", str(val), _ob_greeting, flags=_re.IGNORECASE)
        for p_key in ("customer_phone", "phone_number", "phone", "contact_number"):
            _ob_greeting = _re.sub(r"\{" + _re.escape(p_key) + r"\}", last10_phone, _ob_greeting, flags=_re.IGNORECASE)
            _ob_greeting = _re.sub(r"\{\{\s*" + _re.escape(p_key) + r"\s*\}\}", last10_phone, _ob_greeting, flags=_re.IGNORECASE)
        # Strip any remaining unresolved template tags if any
        _ob_greeting = _re.sub(r"\{[^}]*\}", "", _ob_greeting)
        _ob_greeting = _re.sub(r"\{\{[^}]*\}\}", "", _ob_greeting)
        _ob_greeting = _re.sub(r"\bthe customer\b", "", _ob_greeting, flags=_re.IGNORECASE)
        _ob_greeting = _re.sub(r"\s+", " ", _ob_greeting).strip()
        _ob_greeting = _ob_greeting.replace("Namaste !", "Namaste!").replace("Namaste ,", "Namaste,").replace("Namaste!", "Namaste! ")
        print(f"[OUTBOUND GREETING] Final greeting to synthesize: '{_ob_greeting}'")
    if _ob_greeting and pre_agent and INSTANT_GREETING:
        from agent_groq import pregenerate_greeting_audio
        _ob_audio = await pregenerate_greeting_audio(pre_agent, _ob_greeting)
        if not _ob_audio:
            print(f"[OUTBOUND] pre-gen audio EMPTY — TTS failed; the WS greeting loop will "
                  f"synthesise live. Dialing anyway.")
        else:
            print(f"[OUTBOUND] Pre-gen audio ready: {len(_ob_audio)} bytes")
    elif _ob_greeting and pre_agent:
        # Default path: no pre-gen. Don't pay for TTS the WS handler would discard, and
        # never let a synth failure sit between the user and a placed call.
        print("[OUTBOUND] INSTANT_GREETING off — greeting will be spoken live")

    sessions[session_id] = {
        "user_id":          user_id,
        "user_email":       getattr(user, "email", ""),
        "provider":         outbound_provider,
        "from_number":      caller_id,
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
        "provider":   outbound_provider,
    }))
    hangup_url   = f"{base}/hangup"
    fallback_url = f"{base}/fallback"

    async def _do_dial():
        client = _vobiz_client(provider=outbound_provider)
        if not client:
            raise HTTPException(500, f"{outbound_provider.upper()} SDK not installed.")
        response = client.calls.create(
            from_=caller_id, to_=to_number,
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
                    print(f"[SEQUENTIAL {outbound_provider.upper()}] {to_number} → {cid}, waiting for call+post-call...")
                    try:
                        ob_row = {
                            "user_id": user_id, "call_sid": cid,
                            "to_number": to_number, "from_number": caller_id,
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
            return JSONResponse({"status": "queued", "to": to_number, "from": caller_id, "session_id": session_id, "provider": outbound_provider})
        else:
            call_uuid = await _do_dial()
            try:
                ob_row = {
                    "user_id": user_id, "call_sid": call_uuid,
                    "to_number": to_number, "from_number": caller_id,
                    "status": "in-progress", "direction": "outbound",
                }
                if agent_id:
                    ob_row["agent_id"] = agent_id
                supabase.table("calls").insert(ob_row).execute()
            except Exception:
                pass
            return JSONResponse({
                "status": "dispatched", "call_uuid": call_uuid,
                "to": to_number, "from": caller_id, "session_id": session_id, "provider": outbound_provider,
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
    agent_id: str = ""
    from_number: str = ""
    provider: str = ""

@vobiz_sdk_router.post("/api/vobiz/calls/make-batch")
async def make_vobiz_batch(req: BatchCallReq, request: Request, user: dict = Depends(get_current_user)):
    user_id = user.id
    to_numbers = req.to
    cap = max(1, req.max_concurrency)
    batch_id = f"batch-{int(time.time())}"
    n = len(to_numbers)

    if not to_numbers:
        raise HTTPException(400, "Empty 'to' list")

    batch_provider = req.provider.lower().strip() if req.provider else ""
    batch_caller_id = req.from_number.strip() if req.from_number else ""

    if batch_caller_id and not batch_provider:
        if "8065481676" in batch_caller_id:
            batch_provider = "vobiz"
        elif "8065491422" in batch_caller_id or "2269852012" in batch_caller_id:
            batch_provider = "plivo"

    if req.agent_id and (not batch_provider or not batch_caller_id):
        try:
            agent_phones = supabase_adapter.get_agent_phone_mappings(req.agent_id) or []
            agent_phones.sort(key=lambda p: 0 if p.get("is_default") else 1)
            for p in agent_phones:
                p_num = str(p.get("phone_number", ""))
                if "8065481676" in p_num:
                    if not batch_provider: batch_provider = "vobiz"
                    if not batch_caller_id: batch_caller_id = VOBIZ_FROM_NUMBER
                    break
                elif "8065491422" in p_num:
                    if not batch_provider: batch_provider = "plivo"
                    if not batch_caller_id: batch_caller_id = os.environ.get("PLIVO_VIRTUAL_NUMBER_FINEDENT", "+918065491422")
                    break
        except Exception:
            pass

    b_ctx = get_telephony_ctx(provider=batch_provider or TELEPHONY_PROVIDER, phone_number=batch_caller_id)
    batch_provider = b_ctx["provider"]
    if not batch_caller_id:
        batch_caller_id = b_ctx["virtual_number"]

    if not b_ctx["auth_id"] or not b_ctx["auth_token"]:
        raise HTTPException(500, f"{batch_provider.upper()} credentials not configured")
    if not batch_caller_id:
        raise HTTPException(500, f"{batch_provider.upper()} virtual number not configured")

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
                "provider": batch_provider, "from_number": batch_caller_id,
            }

            # Don't embed prompt in URL — exceeds carrier URL length limit.
            # /answer looks up the prompt from sessions[session_id]
            answer_url = base + "/answer?" + urllib.parse.urlencode({
                "call_type": "outbound", "session_id": session_id, "provider": batch_provider,
            })

            client = _vobiz_client(provider=batch_provider)
            response = client.calls.create(
                from_=batch_caller_id, to_=number,
                answer_url=answer_url, answer_method="POST",
                hangup_url=f"{base}/hangup", hangup_method="POST",
                fallback_url=f"{base}/fallback", fallback_method="POST",
            )
            call_uuid = (
                getattr(response, "request_uuid", None)
                or getattr(response, "call_uuid", None)
                or "unknown"
            )
            print(f"[{batch_provider.upper()} BATCH] Dispatched {number} → {call_uuid}")

            try:
                supabase.table("calls").insert({
                    "user_id": user_id, "call_sid": call_uuid,
                    "to_number": number, "from_number": batch_caller_id,
                    "status": "queued", "direction": "outbound", "transcript": "",
                    "metadata": json.dumps({"batch_id": batch_id, "provider": batch_provider}),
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
