import os
import sys
from typing import Optional

# Windows Unicode Fix
sys.stdout.reconfigure(encoding='utf-8')

from dotenv import load_dotenv
# Load env variables FIRST
# Load env variables FIRST - forcing override to ensure new Twilio credentials take effect
load_dotenv(override=True)

# Global Constant to avoid UnboundLocalError in functions
GROQ_KEY = os.environ.get("GROQ_API_KEY")
if not GROQ_KEY:
    print("[CRITICAL] GROQ_API_KEY missing from environment. Agent will fail.")
import uvicorn
import asyncio
import json
import base64
# audioop removed in Python 3.13 — replaced with numpy equivalents
import numpy as np
import struct

def _ulaw2lin(data: bytes) -> bytes:
    """Decode G.711 mulaw bytes to 16-bit linear PCM.
    Exact match of CPython audioop ulaw2lin (BIAS=0x84=132).
    """
    BIAS = 0x84  # 132 — the correct ITU G.711 bias
    s = np.frombuffer(data, dtype=np.uint8).astype(np.int32)
    s = (~s) & 0xFF                    # complement bits
    sign  = (s >> 7) & 1               # bit 7 = sign
    exp   = (s >> 4) & 0x07            # bits 4-6 = exponent
    mant  = s & 0x0F                   # bits 0-3 = mantissa
    t = ((mant << 3) + BIAS) << exp    # reconstruct magnitude
    linear = np.where(sign == 1, BIAS - t, t - BIAS)
    linear = np.clip(linear, -32768, 32767).astype(np.int16)
    return linear.tobytes()

def _lin2ulaw(data: bytes) -> bytes:
    """Encode 16-bit linear PCM to G.711 mulaw bytes.
    Matches CPython audioop lin2ulaw (BIAS=0x84, CLIP=32635).
    """
    BIAS = 0x84   # 132
    CLIP = 32635
    EXP_LUT = np.array([0,0,1,1,2,2,2,2,3,3,3,3,3,3,3,3,
                         4,4,4,4,4,4,4,4,4,4,4,4,4,4,4,4,
                         5,5,5,5,5,5,5,5,5,5,5,5,5,5,5,5,
                         5,5,5,5,5,5,5,5,5,5,5,5,5,5,5,5,
                         6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,
                         6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,
                         6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,
                         6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,6,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,
                         7,7,7,7,7,7,7,7,7,7,7,7,7,7,7,7], dtype=np.int32)
    samples = np.frombuffer(data, dtype=np.int16).astype(np.int32)
    sign = np.where(samples < 0, np.int32(0x80), np.int32(0)).astype(np.int32)
    samples = np.abs(samples)
    samples = np.clip(samples, 0, CLIP) + BIAS
    exponent = EXP_LUT[(samples >> 7) & 0xFF]
    mantissa = ((samples >> (exponent + 3)) & 0x0F).astype(np.int32)
    ulaw = (~(sign | (exponent << 4) | mantissa)).astype(np.uint8)
    return ulaw.tobytes()

def _ratecv(data: bytes, in_rate: int, out_rate: int) -> bytes:
    """Resample 16-bit mono PCM from in_rate to out_rate using linear interpolation."""
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    in_len = len(samples)
    out_len = int(in_len * out_rate / in_rate)
    x_old = np.linspace(0, in_len - 1, in_len)
    x_new = np.linspace(0, in_len - 1, out_len)
    resampled = np.interp(x_new, x_old, samples).astype(np.int16)
    return resampled.tobytes()

def _rms(data: bytes) -> float:
    """Compute RMS of 16-bit PCM bytes."""
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(samples ** 2)))
import io
import wave
import time
import automation_engine  # NEW IMPORT - Now Safe
import requests
import urllib.parse
import traceback

import razorpay
from fastapi import FastAPI, WebSocket, Request, Query, WebSocketDisconnect, UploadFile, File, Depends, Response, HTTPException, APIRouter, Header
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from agent_groq import GroqAgent
# --- RAZORPAY CONFIG (V11) ---
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "rzp_test_YourKeyHere")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "YourSecretHere")

try:
    if RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET and "Your" not in RAZORPAY_KEY_ID:
        razor_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))
        print(f"[BILLING] Razorpay Initialized (ID: {RAZORPAY_KEY_ID[:8]}...)")
    else:
        print("[BILLING] Razorpay key/secret not set. Payments will fail.")
        razor_client = None
except Exception as rz_err:
    print(f"[WARN] Razorpay initialization failed: {rz_err}")
    razor_client = None

# --- CONSTANTS ---
VOBIZ_VIRTUAL_NUMBER = os.environ.get("VOBIZ_VIRTUAL_NUMBER", "+911400123456")
from backend.supabase_client import supabase # Direct DB Access

app = FastAPI()

# ─── SECURITY MIDDLEWARE ──────────────────────────────────────────────────────
from fastapi.middleware.cors import CORSMiddleware

_ALLOWED_ORIGINS = [
    os.environ.get("BASE_URL", "https://zyphralabs.in"),
    "https://zyphralabs.in",
    "http://localhost:8028",
    "http://127.0.0.1:8028",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=()"
    return response

@app.get("/health")
async def health_check():
    try:
        supabase.table("user_wallets").select("user_id").limit(1).execute()
        return {"status": "ok", "db": "connected"}
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content={"status": "unhealthy", "db": str(e)})

# ─── POST-CALL ANALYSIS (MIGRATED FROM LIVEKIT_AGENT.PY) ───────────────────────────────────────────────────────
async def run_post_call_analysis(room_name: str, transcript: str, user_id: str, phone_number: str, system_prompt: str):
    """
    After a call ends:
      1. Find existing Supabase call record using room name from metadata.
      2. Update transcript/status WITHOUT overwriting metadata.
      3. Stamp call_type appropriately so workflow engine filters correctly.
      4. Trigger automation pipeline.
    """
    try:
        import automation_engine
        import json as json_lib

        print(f"[POST-CALL] Starting analysis for room: {room_name}")
        
        # Parse and display conversation transcript
        if transcript:
            print("\n" + "="*60)
            print("📞 POST-CALL CONVERSATION ANALYSIS")
            print("="*60)
            
            lines = transcript.split('\n')
            user_messages = []
            agent_messages = []
            
            for line in lines:
                if ':' in line:
                    role, message = line.split(':', 1)
                    role = role.strip().lower()
                    message = message.strip()
                    
                    if role == 'user':
                        user_messages.append(message)
                        print(f"👤 USER: {message}")
                    elif role == 'assistant' or role == 'agent':
                        agent_messages.append(message)
                        print(f"🤖 AGENT: {message}")
                    elif role == 'system':
                        print(f"⚙️  SYSTEM: {message}")
                    else:
                        print(f"📝 {role.upper()}: {message}")
            
            print("="*60)
            print(f"📊 SUMMARY: {len(user_messages)} user messages, {len(agent_messages)} agent responses")
            print(f"📞 ROOM: {room_name} | USER: {user_id} | PHONE: {phone_number}")
            print("="*60 + "\n")

        # ── 1. Find call record by room name in metadata ──────────
        call_id = None
        existing_meta = {}
        if supabase:
            try:
                res = supabase.table("calls") \
                    .select("id, call_sid, metadata") \
                    .eq("user_id", user_id) \
                    .order("created_at", desc=True) \
                    .limit(20) \
                    .execute()

                for row in (res.data or []):
                    meta_raw = row.get("metadata") or "{}"
                    if isinstance(meta_raw, str):
                        try:
                            meta = json_lib.loads(meta_raw)
                        except:
                            meta = {}
                    else:
                        meta = meta_raw or {}
                    if meta.get("room") == room_name:
                        call_id = row["id"]
                        existing_meta = meta
                        print(f"[POST-CALL] ✅ Matched call record id={call_id} | dispatch_id={row.get('call_sid')}")
                        break
            except Exception as e:
                print(f"[POST-CALL] DB lookup error: {e}")

        # ── 2. Update existing record WITHOUT wiping metadata ──────
        if call_id:
            try:
                # Determine call type from existing metadata or default to inbound
                call_type = existing_meta.get("call_type", "inbound")
                
                # Update metadata with current call info
                existing_meta["phone_number"] = phone_number
                existing_meta["room"] = room_name
                
                supabase.table("calls").update({
                    "transcript": transcript,
                    "status": "completed",
                    "system_prompt": system_prompt,
                    "to_number": phone_number,
                    "metadata": json_lib.dumps(existing_meta),
                }).eq("id", call_id).execute()
                print(f"[POST-CALL] Updated call record id={call_id} with transcript ({len(transcript)} chars)")
            except Exception as e:
                print(f"[POST-CALL] Failed to update call record: {e}")
        else:
            # Fallback: create new record
            print(f"[POST-CALL] No record found for room={room_name}. Creating fallback.")
            try:
                res2 = supabase.table("calls").insert({
                    "user_id": user_id,
                    "call_sid": f"fallback-{room_name}",
                    "to_number": phone_number,
                    "transcript": transcript,
                    "status": "completed",
                    "system_prompt": system_prompt,
                    "direction": "inbound",
                    "metadata": json_lib.dumps({
                        "room": room_name, 
                        "phone_number": phone_number, 
                        "call_type": "inbound"
                    })
                }).execute()
                if res2.data:
                    call_id = res2.data[0]["id"]
                    print(f"[POST-CALL] Fallback record created id={call_id}")
            except Exception as e:
                print(f"[POST-CALL] Fallback insert failed: {e}")

        if not call_id:
            print("[POST-CALL] Could not locate or create call record. Skipping automation.")
            return

        # ── 3. Trigger automation pipeline ───────────────────────────────────
        print(f"[POST-CALL] 🚀 Triggering automation for call_id={call_id}")
        await automation_engine.process_call_background(call_id, user_id, target_table="calls")
        print(f"[POST-CALL] ✅ Post-call analysis complete for call_id={call_id}")

    except Exception as e:
        print(f"[POST-CALL] Fatal error during post-call analysis: {e}")
        import traceback
        traceback.print_exc()

@app.middleware("http")
async def log_requests(request: Request, call_next):
    log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vobiz.log")
    with open(log_file, "a") as f:
        f.write(f"[{time.ctime()}] [GLOBAL] {request.method} {request.url.path} from {request.client.host}\n")
    return await call_next(request)

# Legacy Vobiz routes disabled — vobiz_sdk_routes.py handles all call flows.
# Keeping these commented prevents duplicate Groq clients and route shadowing.

# Vobiz SDK webhook routes (inbound/outbound/post-call via Vobiz Python SDK)
from vobiz_sdk_routes import vobiz_sdk_router, _resolve_current_language, _get_silence_prompt_text
app.include_router(vobiz_sdk_router)

from routes.agents import agents_router
app.include_router(agents_router)

from routes.tools_routes import tools_router, chat_router
app.include_router(tools_router)
app.include_router(chat_router)

# Voice Agent API (WebSocket endpoint for external apps)
from voice_api import voice_api_router
app.include_router(voice_api_router)

# Real-time Transcription (WhisperFlow-style)
from transcribe_api import transcribe_router
app.include_router(transcribe_router)

# Cal.com webhook → scheduled_calls (reminders + follow-ups)
from routes.calcom_webhook import router as calcom_router
app.include_router(calcom_router)

# Scheduled calls REST API (for UI)
from routes.scheduled_calls_api import router as sched_calls_router
app.include_router(sched_calls_router)

# Sarvam Samvaad & Universal Tool Webhook API
from routes.sarvam_api import router as sarvam_router
app.include_router(sarvam_router)

# Concierge Care Tracks & Timeline API
from routes.concierge_api import router as concierge_router
app.include_router(concierge_router)

# Include knowledge base routes (disabled - knowledge_router not yet implemented)
# app.include_router(knowledge_router)

# Mount static files for landing page assets
app.mount("/assets", StaticFiles(directory="ccall_landing/assets"), name="assets")
# Mount /static for dashboard JS/CSS assets (billing.js etc.)
import os as _os
_static_dir = _os.path.join(_os.path.dirname(__file__), "static")
if _os.path.isdir(_static_dir):
    app.mount("/static", StaticFiles(directory=_static_dir), name="static")

# --- SUPABASE AUTH SETUP ---
from backend.supabase_client import supabase, supabase_adapter  # GLOBAL IMPORT
from fastapi import HTTPException, status, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from dependencies import get_current_user, security

# Global user session storage for Twilio integration
ACTIVE_USER_SESSIONS = {}  # {session_id: {user_id, user_email, settings, _created_at}}

# Periodic cleanup of stale sessions (older than 30 minutes)
async def _cleanup_stale_sessions():
    while True:
        await asyncio.sleep(300)  # every 5 minutes
        now = time.time()
        stale = [k for k, v in ACTIVE_USER_SESSIONS.items() if now - v.get("_created_at", now) > 1800]
        for k in stale:
            del ACTIVE_USER_SESSIONS[k]
        if stale:
            print(f"[CLEANUP] Removed {len(stale)} stale sessions")

@app.on_event("startup")
async def start_session_cleanup():
    asyncio.create_task(_cleanup_stale_sessions())
    # Prime greeting audio cache in background for zero-latency instant speech on pickup
    try:
        from vobiz_sdk_routes import warm_greeting_cache
        asyncio.create_task(warm_greeting_cache())
        print("[STARTUP] warm_greeting_cache task launched")
    except Exception as _gce:
        print(f"[STARTUP] warm_greeting_cache launch error: {_gce}")
    # Launch scheduled_calls worker (polls every 60s and dials due reminders)
    try:
        from routes.scheduled_calls_worker import start_worker as _start_sched_worker
        _start_sched_worker()
        print("[STARTUP] scheduled_calls worker launched")
    except Exception as _e:
        print(f"[STARTUP] scheduled_calls worker failed to start: {_e}")
    # Launch waitlist worker (polls every 60s; offers freed slots to waitlisted callers)
    try:
        from routes.waitlist_worker import start_worker as _start_waitlist_worker
        _start_waitlist_worker()
        print("[STARTUP] waitlist worker launched")
    except Exception as _e:
        print(f"[STARTUP] waitlist worker failed to start: {_e}")

async def fetch_twilio_call_details(call_sid: str, account_sid: str = None):
    """
    Fetches call details (From/To) directly from Twilio REST API.
    Used as a fallback when WebSocket parameters are missing.
    """
    master_sid = os.environ.get("TWILIO_MASTER_SID")
    master_token = os.environ.get("TWILIO_MASTER_AUTH_TOKEN")
    
    if not master_sid or not master_token or not call_sid:
        return None
        
    # If account_sid not provided, use master_sid
    effective_account_sid = account_sid or master_sid
    
    url = f"https://api.twilio.com/2010-04-01/Accounts/{effective_account_sid}/Calls/{call_sid}.json"
    
    import httpx
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, auth=(master_sid, master_token))
            print(f"[TWILIO API] Response Code: {resp.status_code}")
            if resp.status_code == 200:
                data = resp.json()
                print(f"[TWILIO API] Data: {data}") # DEBUG
                return {
                    "from": data.get("from") or data.get("From"),
                    "to": data.get("to") or data.get("To"),
                    "direction": data.get("direction")
                }
            else:
                print(f"[TWILIO API] Error {resp.status_code}: {resp.text}")
    except Exception as e:
        print(f"[TWILIO API] Exception fetching call details: {e}")
    
    return None

async def extract_phone_with_fallback(custom_params, call_sid, account_sid, call_type='inbound'):
    """Unified logic to extract phone number + REST API fallback."""
    phone = (
        custom_params.get('phone_number') or 
        custom_params.get('call_from') or 
        custom_params.get('From') or 
        custom_params.get('phone') or
        custom_params.get('To') or
        custom_params.get('caller') or
        'Unknown'
    )
    
    if phone == "Unknown" and call_sid:
        print(f"[DEBUG] Phone Unknown. Attempting REST API Fallback for {call_sid}")
        details = await fetch_twilio_call_details(call_sid, account_sid)
        if details:
            if call_type == 'outbound':
                phone = details.get('to') or 'Unknown'
            else:
                phone = details.get('from') or 'Unknown'
            print(f"[TWILIO API] 🎯 Successfully recovered phone: {phone}")
        else:
            print(f"[TWILIO API] ❌ Failed to recover phone via API.")
            
    return phone

def perform_safe_logging(u_id, c_type, c_sid, phone, prompt_text="N/A", status="in-progress", account="web-direct"):
    """Global helper to log call starts with metadata."""
    try:
        m_payload = {
            "call_type": c_type,
            "call_sid": c_sid,
            "phone_number": phone
        }
        m_json = json.dumps(m_payload)
        print(f"[LOGGING] Metadata Payload: {m_json}")
        
        return supabase_adapter.log_call(
                user_id=u_id,
                transcript="[Call Started]",
                status=status,
                # connected_account=account,
                system_prompt=prompt_text,
                metadata=m_json
        )
    except Exception as e:
        print(f"[LOGGING] ERROR: {e}")
        return None

async def get_current_user_ws(token: str = Query(None)):
    """Verifies token for WebSocket connection (supports Zyphra 6-month token & Supabase)"""
    if not token:
        print("WS Connection missing token")
        return None

    # Check Zyphra 6-month token first
    try:
        from dependencies import JWT_SECRET, ZyphraUser
        import jwt
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
        uid = payload.get("user_id") or payload.get("sub")
        if uid:
            return ZyphraUser(
                uid=uid,
                uemail=payload.get("email", ""),
                metadata={"full_name": payload.get("name", ""), "provider": "google"}
            )
    except Exception:
        pass

    try:
        user = supabase.auth.get_user(token)
        if not user or not user.user:
            return None
        return user.user
    except Exception as e:
        print(f"WS Auth Error: {e}")
        return None

    return None

class GoogleToken(BaseModel):
    provider_token: str
    provider_refresh_token: str | None = None
    expires_in: int | None = None
    token_type: str | None = None

class SignupRequest(BaseModel):
    name: str = Field(..., min_length=1)
    email: str = Field(..., min_length=3)
    company: Optional[str] = None

@app.post("/api/signup")
async def signup_waitlist(req: SignupRequest):
    import re
    # Backend Email Validation
    if not re.match(r"^[A-Za-z0-9._+%-]+@[A-Za-z0-9.-]+[.][A-Za-z]+$", req.email):
        return JSONResponse(status_code=400, content={"success": False, "error": "Invalid email format."})
    
    success = supabase_adapter.add_waitlist_entry(req.name, req.email, req.company)
    if success:
        return JSONResponse(status_code=200, content={"success": True, "message": "You're on the list! We'll be in touch soon."})
    else:
        # Most likely a unique constraint failure (already signed up)
        return JSONResponse(status_code=400, content={"success": False, "error": "This email is already on the waitlist or an error occurred."})

@app.post("/api/auth/sync_google")
async def sync_google_token(token_data: GoogleToken, user: dict = Depends(get_current_user)):
    """
    Receives Google Tokens from Frontend and securely stores them in 'app_credentials'.
    This is the 'Standard' way to persist keys when using Client-Side Login.
    """
    from backend.supabase_client import supabase_adapter
    
    # DEPRECATED: save_app_credential. Use direct refresh token storage.
    if not token_data.provider_refresh_token:
        raise HTTPException(status_code=400, detail="A valid refresh token is required.")

    success = supabase_adapter.store_google_refresh_token(
        user_id=user.id,
        refresh_token=token_data.provider_refresh_token
    )
    
    if success:
        return {"status": "success", "message": "Credentials Vaulted"}
    else:
        raise HTTPException(status_code=500, detail="Failed to vault credentials")

# --- TWILIO SUBACCOUNT AUTO-PROVISIONING ---

class TwilioProvisionRequest(BaseModel):
    email: Optional[str] = None  # Optional email, will use user.email from JWT if not provided

@app.post("/api/auth/provision-twilio")
async def provision_twilio_subaccount(data: TwilioProvisionRequest, user: dict = Depends(get_current_user)):
    """
    Provision a Twilio subaccount for the authenticated user.
    User ID is automatically extracted from the JWT token.
    """
    print(f"[TWILIO PROVISION] ======== START ========")
    print(f"[TWILIO PROVISION] User ID: {user.id}")
    print(f"[TWILIO PROVISION] User Email: {user.email}")
    print(f"[TWILIO PROVISION] Request Email: {data.email}")
    
    from backend.supabase_client import supabase_adapter
    
    # Check if subaccount already exists
    print(f"[TWILIO PROVISION] Checking for existing subaccount...")
    try:
        existing = supabase_adapter.get_twilio_account(user.id)
        print(f"[TWILIO PROVISION] Existing account check result: {existing}")
    except Exception as e:
        print(f"[TWILIO PROVISION ERROR] Failed to check existing account: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Database error: {str(e)}"
        )
    
    if existing:
        print(f"[TWILIO] Subaccount already exists for user {user.id}")
        return {
            "status": "exists",
            "message": "Twilio subaccount already provisioned",
            "subaccount_sid": existing["subaccount_sid"],
            "friendly_name": existing["friendly_name"]
        }
    
    try:
        # Create Twilio subaccount
        print(f"[TWILIO PROVISION] Creating new subaccount...")
        provisioner = get_provisioner()
        print(f"[TWILIO PROVISION] Provisioner initialized")
        
        subaccount_data = provisioner.create_subaccount(
            user_id=user.id,
            email=data.email or user.email
        )
        print(f"[TWILIO PROVISION] Subaccount created: {subaccount_data.get('subaccount_sid')}")
        
        # Save to database
        print(f"[TWILIO PROVISION] Saving to database...")
        success = supabase_adapter.save_twilio_account(
            user_id=user.id,
            subaccount_data=subaccount_data
        )
        print(f"[TWILIO PROVISION] Save result: {success}")
        
        if not success:
            raise HTTPException(
                status_code=500,
                detail="Failed to save Twilio account to database"
            )
        
        print(f"[TWILIO PROVISION] ======== SUCCESS ========")
        return {
            "status": "success",
            "message": "Twilio subaccount provisioned successfully",
            "subaccount_sid": subaccount_data["subaccount_sid"],
            "friendly_name": subaccount_data["friendly_name"]
       }
        
    except Exception as e:
        print(f"[TWILIO PROVISION ERROR] ======== FAILED ========")
        print(f"[TWILIO PROVISION ERROR] Exception type: {type(e).__name__}")
        print(f"[TWILIO PROVISION ERROR] Exception message: {str(e)}")
        import traceback
        print(f"[TWILIO PROVISION ERROR] Traceback:\n{traceback.format_exc()}")
        raise HTTPException(
            status_code=500,
            detail=f"Twilio provisioning failed: {str(e)}"
        )

# Get Twilio account status
@app.get("/api/twilio/status")
async def get_twilio_status(user: dict = Depends(get_current_user)):
    """
    Retrieve Twilio subaccount status for the current user.
    """
    from backend.supabase_client import supabase_adapter
    
    account = supabase_adapter.get_twilio_account(user.id)
    
    if not account:
        return {
            "status": "not_provisioned",
            "message": "No Twilio subaccount found"
        }
    
    return {
        "status": account["status"],
        "subaccount_sid": account["subaccount_sid"],
        "friendly_name": account["friendly_name"],
        "created_at": account["created_at"]
    }

# --- OUTBOUND CALLS API ENDPOINTS ---

class MakeCallRequest(BaseModel):
    to: str  # Destination phone number
    from_: str = Field(..., alias="from")  # Source phone number
    context: Optional[dict] = {}  # Context data (e.g. from Google Sheet)
    system_prompt: Optional[str] = None  # Custom system instructions

# List Twilio phone numbers
@app.get("/api/calls/numbers")
async def list_twilio_numbers(user: dict = Depends(get_current_user)):
    """
    List all Twilio phone numbers available on the main account.
    """
    try:
        provisioner = get_provisioner()
        client = provisioner.client
        
        incoming_numbers = client.incoming_phone_numbers.list(limit=50)
        
        numbers = []
        for record in incoming_numbers:
            numbers.append({
                "phone_number": record.phone_number,
                "friendly_name": record.friendly_name,
                "sid": record.sid
            })
        
        return {"numbers": numbers}
    except Exception as e:
        print(f"[CALLS] Error fetching numbers: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch phone numbers: {str(e)}")

# Make outbound call
@app.post("/api/calls/make")
async def make_outbound_call(call_req: MakeCallRequest, request: Request, user: dict = Depends(get_current_user)):
    """
    Initiate an outbound call using Twilio with context.
    """
    try:
        provisioner = get_provisioner()
        client = provisioner.client
        
        print(f"[CALLS] Making call from {call_req.from_} to {call_req.to} with context keys: {list(call_req.context.keys()) if call_req.context else 'None'}")
        print(f"[DEBUG] Call Request System Prompt: '{call_req.system_prompt}'")
        print(f"[DEBUG] Call Request Context: {call_req.context}")
        
        # Dynamic Host for TwiML
        host = request.headers.get("host") or "localhost:8028"
        proto = "https" if "localhost" not in host else "http"
        base_url = f"{proto}://{host}"
        
        # Encode Context for URL
        import urllib.parse
        # Serialize context & prompt
        # Serialize context & prompt
        ctx = call_req.context or {}
        ctx['call_type'] = 'outbound' # BACKUP: Inject into context
        
        # --- WORKFLOW ROUTING (OUTBOUND) ---
        system_prompt = call_req.system_prompt
        
        try:
            # Find active workflow for outbound calls
            from backend.supabase_client import supabase_adapter
            wf = supabase_adapter.get_active_workflow_for_trigger(user.id, trigger_type='call_ended', run_on='outbound')
            if wf:
                # PROMPT INJECTION REMOVED PER USER REQUEST
                # Only inject workflow_id for routing
                print(f"[OUTBOUND] 🚀 Linked Outbound Workflow: {wf['name']}")
                # Inject workflow_id
                ctx['workflow_id'] = wf['id']
        except Exception as e:
            print(f"[OUTBOUND] Workflow lookup error: {e}")

        context_json = json.dumps(ctx)
        context_encoded = urllib.parse.quote(context_json)
        
        prompt_encoded = urllib.parse.quote(system_prompt or "")

        # TwiML URL pointing to our incoming handler
        # ADDED call_type=outbound to distinguish from inbound calls
        # MOVED to front to avoid encoding issues with context/prompt
        # ADDED phone param to carry the TO number
        twiml_url = f"{base_url}/twilio/incoming?call_type=outbound&phone={call_req.to}&context={context_encoded}&prompt={prompt_encoded}"
        print(f"[OUTBOUND] Generated TwiML URL: {twiml_url}") # DEBUG
        
        call = client.calls.create(
            to=call_req.to,
            from_=call_req.from_,
            url=twiml_url,
            status_callback=f"{base_url}/api/calls/status",
            status_callback_event=['initiated', 'ringing', 'answered', 'completed'],
            status_callback_method='POST'
        )
        
        # Persist to Database immediately
        try:
            # Legacy automation rules fetching REMOVED. 
            # Workflow Engine now handles this via process_call_background.
            active_rules = []


            # SCHEMA FIX: Use 'calls'
            supabase.table("calls").insert({
                "user_id": user.id,
                "call_sid": call.sid,
                "to_number": call_req.to,
                "from_number": call_req.from_,
                "status": call.status,
                "system_prompt": call_req.system_prompt,
                "direction": "outbound",
                "metadata": json.dumps(call_req.context)
            }).execute()
        except Exception as db_err:
            print(f"[CALLS] DB Insert Error: {db_err}")
            # Non-blocking, continue
        
        print(f"[CALLS] Call created: {call.sid}, Status: {call.status}")
        
        return {
            "call_sid": call.sid,
            "status": call.status,
            "to": call_req.to,
            "from": call_req.from_
        }
    except Exception as e:
        print(f"[CALLS] Error making call: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to make call: {str(e)}")

# Get active calls
@app.get("/api/calls/active")
async def get_active_calls(user: dict = Depends(get_current_user)):
    """
    Get all currently active/in-progress calls (both inbound and outbound).
    Only returns calls created within the last 15 minutes to avoid stale records.
    """
    try:
        from datetime import datetime, timedelta, timezone
        cutoff = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
        
        calls = []
        
        # Check inbound calls table
        res = supabase.table("calls")\
            .select("*")\
            .eq("user_id", user.id)\
            .in_("status", ["queued", "ringing", "in-progress", "initiated", "in_progress", "processing"])\
            .gte("created_at", cutoff)\
            .execute()
            
        for c in (res.data or []):
            calls.append({
                "sid": c.get('call_sid', 'Unknown'),
                "to": c.get('to_number', 'Unknown'),
                "from": c.get('from_number', 'Unknown'),
                "status": c.get('status', 'Unknown'),
                "duration": c.get('duration', '0'),
                "start_time": c.get('created_at', None),
                "type": "inbound"
            })
        
        # Check outbound calls table
        try:
            out_res = supabase.table("calls")\
                .select("*")\
                .eq("user_id", user.id)\
                .in_("status", ["queued", "ringing", "in-progress", "initiated", "in_progress", "processing"])\
                .gte("created_at", cutoff)\
                .execute()
            
            for c in (out_res.data or []):
                calls.append({
                    "sid": c.get('call_sid', 'Unknown'),
                    "to": c.get('to_number', 'Unknown'),
                    "from": c.get('from_number', 'Unknown'),
                    "status": c.get('status', 'Unknown'),
                    "duration": c.get('duration', '0'),
                    "start_time": c.get('created_at', None),
                    "type": "outbound"
                })
        except Exception as out_err:
            print(f"[CALLS] Outbound active check error (non-fatal): {out_err}")
        
        return {"calls": calls}
    except Exception as e:
        print(f"[CALLS] Error fetching active calls: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch active calls: {str(e)}")

# Get call history with pagination
@app.get("/api/calls/history")
async def get_call_history(
    page: int = 0,
    limit: int = 20,
    agent_id: str = None,
    user: dict = Depends(get_current_user)
):
    """
    Get call history with pagination, optionally filtered by agent_id.
    """
    try:
        # DB Query for History
        start = page * limit
        end = start + limit - 1

        q = supabase.table("calls")\
            .select("*")\
            .eq("user_id", user.id)
        if agent_id:
            q = q.eq("agent_id", agent_id)
        res = q.order("created_at", desc=True)\
            .range(start, end)\
            .execute()
            
        calls = res.data if res.data else []
        
        formatted_calls = []
        for c in calls:
            # Extract phone from metadata as fallback
            from_num = c.get('from_number') or ''
            to_num = c.get('to_number') or ''
            rec_url = ''
            if c.get('metadata'):
                try:
                    meta = c.get('metadata')
                    if isinstance(meta, str):
                        import json as _json
                        meta = _json.loads(meta)
                    if isinstance(meta, dict):
                        if not from_num and not to_num:
                            from_num = meta.get('phone_number', '')
                        rec_url = meta.get('recording_url', '')
                    elif isinstance(meta, list) and meta:
                        if not from_num and not to_num:
                            from_num = meta[0].get('phone_number', '') if isinstance(meta[0], dict) else ''
                except Exception:
                    pass
            formatted_calls.append({
                "sid": c.get('call_sid', ''),
                "to": to_num or '—',
                "from": from_num or '—',
                "direction": c.get('direction', 'unknown'),
                "status": c.get('status', 'unknown'),
                "duration": c.get('duration', 0),
                "price": c.get('cost', 0),
                "start_time": c.get('created_at', None),
                "transcript": c.get('transcript', ''),
                "recording_url": rec_url
            })
            
        return {"calls": formatted_calls, "page": page}
    except Exception as e:
        print(f"[CALLS] Error fetching call history: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch call history: {str(e)}")

@app.get("/api/calls/outbound-history")
async def get_outbound_history(
    page: int = 0,
    limit: int = 20,
    agent_id: str = None,
    user: dict = Depends(get_current_user)
):
    try:
        start = page * limit
        calls = supabase_adapter.get_calls(user.id, direction="outbound", agent_id=agent_id, offset=start, limit=limit)
        formatted = []
        for c in calls:
            rec_url = ''
            if c.get('metadata'):
                try:
                    meta = c.get('metadata')
                    if isinstance(meta, str):
                        import json as _json
                        meta = _json.loads(meta)
                    if isinstance(meta, dict):
                        rec_url = meta.get('recording_url', '')
                except Exception:
                    pass
            formatted.append({
                "sid": c.get('call_sid', ''),
                "to": c.get('to_number', ''),
                "from": c.get('from_number', ''),
                "status": c.get('status', ''),
                "duration": c.get('duration', 0),
                "cost": c.get('cost', 0),
                "start_time": c.get('created_at'),
                "transcript": c.get('transcript', ''),
                "recording_url": rec_url
            })
        return {"calls": formatted, "page": page}
    except Exception as e:
        print(f"[CALLS] Error fetching outbound history: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# Hangup a call
@app.get("/api/calls/{call_sid}/hangup")
async def get_hangup(call_sid: str, user: dict = Depends(get_current_user)):
    return await hangup_call(call_sid, user)

@app.post("/api/calls/{call_sid}/hangup")
async def hangup_call(call_sid: str, user: dict = Depends(get_current_user)):
    """
    End/hangup an active call via vobiz/API.
    """
    try:
        print(f"[CALLS] Hanging up call: {call_sid}")
        
        # Currently just marking as completed in DB since vobiz / exotel handle hangup via different endpoints or APIs.
        from backend.supabase_client import supabase_adapter
        supabase.table("calls").update({"status": "completed"}).eq("call_sid", call_sid).execute()
        
        return {
            "call_sid": call_sid,
            "status": "completed"
        }
    except Exception as e:
        print(f"[CALLS] Error hanging up call: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Failed to hangup call: {str(e)}")

# Webhook for Call Status
@app.post("/api/calls/status")
async def call_status_webhook(request: Request):
    """
    Webhook to receive call status updates from Twilio.
    """
    try:
        data = await request.form()
        call_sid = data.get('CallSid')
        status = data.get('CallStatus')
        duration = data.get('CallDuration')
        
        # Attempt to get price if available
        # Twilio sends 'CallStatus' as 'completed' when done.
        
        update_data = {"status": status}
        if duration:
            update_data["duration"] = int(duration)
        
        # Use Service Role via adapter? 
        # Since we imported 'supabase' client which might be initialized with service role if env var set.
        # Assuming backend runs with service role env var.
        
        if call_sid:
            # SCHEMA FIX: Use 'calls'
            supabase.table("calls").update(update_data).eq("call_sid", call_sid).execute()
            # print(f"[WEBHOOK] Updated call {call_sid} to status {status}")
            
    except Exception as e:
        print(f"[WEBHOOK] Error processing status: {e}")
    
    return Response(content="<Response/>", media_type="application/xml")

# ---END OUTBOUND CALLS---


# --- INTEGRATION CONFIGURATION ---

# LEGACY INTEGRATION ENDPOINTS REMOVED




# --- GOOGLE INTEGRATION (Standardized) ---

@app.get("/api/sheets")
async def list_sheets(user: dict = Depends(get_current_user)):
    """Fetches Google Sheets using credentials from the Vault"""
    
    # 1. Get Token from Vault
    from backend.supabase_client import supabase_adapter
    token_data = supabase_adapter.get_google_tokens(user.id)
    
    if not token_data or not token_data.get("refresh_token"):
        return {"files": [], "error": "Google Account not linked. Please re-login."}
        
    try:
        # 2. Build Credentials Object
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        
        creds = Credentials(
            token=None, # Access token not stored, auto-refresh will happen
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ.get("GOOGLE_CLIENT_ID"), # Optional
            client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive.readonly"]
        )
        
        # 3. Call Drive API
        service = build('drive', 'v3', credentials=creds)
        results = service.files().list(
            q="mimeType='application/vnd.google-apps.spreadsheet'",
            pageSize=10, fields="nextPageToken, files(id, name)"
        ).execute()
        
        items = results.get('files', [])
        return {"files": [{"id": f["id"], "name": f["name"]} for f in items]}
        
    except Exception as e:
        print(f"[GOOGLE] Error listing sheets: {e}")
        return {"files": [], "error": str(e)}

@app.get("/api/calendars")
async def list_calendars(user: dict = Depends(get_current_user)):
    return {"status": "ok", "message": "Calendar integration ready"}


@app.get("/api/prompt_graph")
async def get_prompt_graph(intent: str = Query(""), stage: str = Query("")):
    """The live conversation graph, for the Prompt Flow diagram in the dashboard.

    Read straight from the running prompt_graph module, never from a copy in the frontend:
    a hand-maintained diagram silently stops matching the gate the moment a node changes,
    and a stale picture of a tool gate is actively misleading.

    `graph_enabled` reflects the GRAPH_PROMPT env flag, so the UI can say whether the
    diagram is describing what is actually running or a mode that is switched off — the
    flat BASE_SYSTEM_PROMPT path ignores these nodes entirely.

    No auth dependency: this returns only static architecture (node names, rules, tool
    names) that every operator of this dashboard already edits by hand. It contains no
    call data, no PII and no credentials.
    """
    try:
        import prompt_graph
        import importlib
        # Reload so editing prompt_graph.py shows up without a restart — the whole point
        # of the panel is iterating on the flow.
        importlib.reload(prompt_graph)
        data = prompt_graph.as_json(intent, stage)
        data["graph_enabled"] = os.environ.get(
            "GRAPH_PROMPT", "0").strip().lower() in ("1", "true", "yes", "on")
        # Surface schema mismatches in the UI. A node naming a tool with no schema silently
        # DROPS that tool from request.tools, which is invisible until a call fails.
        try:
            from agent_groq import CEREBRAS_TOOLS
            # validate_against takes NAMES, not schema dicts — same call shape as
            # agent_groq.py:8941. Passing the dicts makes every tool look unknown.
            prompt_graph.validate_against(data, [t["function"]["name"] for t in CEREBRAS_TOOLS])
        except ImportError:
            pass
        return data
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/calendar/events")
async def get_calendar_events(date: Optional[str] = Query(None), user: dict = Depends(get_current_user)):
    """Fetch appointments directly from the EHR (Bahmni OpenMRS)."""
    try:
        from backend.bahmni_openmrs_client import bahmni_client
        appts = bahmni_client.list_appointments(date)
        events = []
        for a in appts:
            if a.get("status") == "CANCELLED":
                continue
            p_name = a.get("patient_name", "Patient")
            doc = a.get("doctor", "Dr. A.N. Varuna Vyas")
            token = a.get("token", "")
            uhid = a.get("uhid", "")
            b_id = a.get("booking_id", "")
            start_iso = a.get("start_time") or f"{a.get('date')}T{a.get('time')}:00+05:30"
            summary = f"OPD Consultation - {p_name} ({token})" if token else f"OPD Consultation - {p_name}"
            desc = f"Doctor: {doc} | UHID: {uhid} | Token: {token} | Booking ID: {b_id} | Phone: {a.get('phone','')}"
            events.append({
                "id": b_id or token,
                "summary": summary,
                "description": desc,
                "start": start_iso,
                "end": start_iso,
                "status": a.get("status", "CONFIRMED").lower(),
                "htmlLink": "https://demo.standard.mybahmni.in/bahmni/clinical/index.html#/default/patient/search",
                "calendar": f"EHR: {doc} (OPD-1)",
                "token": token,
                "uhid": uhid,
                "doctor": doc,
            })
        events.sort(key=lambda e: e.get("start") or "")
        return {"events": events, "count": len(events), "source": "bahmni_ehr"}
    except Exception as e:
        print(f"[EHR APPOINTMENTS] Error: {e}")
        return {"events": [], "error": str(e)}

        return {"events": events, "count": len(events),
                "calendars_scanned": ok_cals, "calendars_total": len(cal_ids)}

    except Exception as e:
        print(f"[CALENDAR API] Error fetching events: {e}")
        import traceback; traceback.print_exc()
        return {"events": [], "error": str(e)}


@app.post("/api/sheets/select")
async def select_sheet(payload: dict):
    return {"status": "success", "message": "Sheet selected"}

@app.get("/api/sheets/{sheet_id}/tabs")
async def get_sheet_tabs(sheet_id: str, user: dict = Depends(get_current_user)):
    """Fetch all tabs (worksheets) in a specific Google Spreadsheet"""
    from backend.supabase_client import supabase_adapter
    token_data = supabase_adapter.get_google_tokens(user.id)
    
    if not token_data or not token_data.get("refresh_token"):
        return {"tabs": [], "error": "Google Account not linked. Please re-login."}
        
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        
        creds = Credentials(
            token=None,
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ.get("GOOGLE_CLIENT_ID"),
            client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive.readonly"]
        )
        
        service = build('sheets', 'v4', credentials=creds)
        spreadsheet = service.spreadsheets().get(spreadsheetId=sheet_id).execute()
        tabs = [sheet.get("properties", {}).get("title") for sheet in spreadsheet.get("sheets", [])]
        return {"tabs": tabs}
        
    except Exception as e:
        print(f"[GOOGLE] Error fetching tabs: {e}")
        return {"tabs": [], "error": str(e)}

@app.get("/api/sheets/{sheet_id}/tabs/{tab_name}/headers")
async def get_sheet_headers(sheet_id: str, tab_name: str, user: dict = Depends(get_current_user)):
    """Fetch the first row (headers) of a specific tab"""
    from backend.supabase_client import supabase_adapter
    token_data = supabase_adapter.get_google_tokens(user.id)
    
    if not token_data or not token_data.get("refresh_token"):
        return {"headers": [], "error": "Google Account not linked. Please re-login."}
        
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        
        creds = Credentials(
            token=None,
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ.get("GOOGLE_CLIENT_ID"),
            client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive.readonly"]
        )
        
        service = build('sheets', 'v4', credentials=creds)
        # Get the first row (A1:Z1) of the specific tab
        range_name = f"{tab_name}!1:1"
        result = service.spreadsheets().values().get(spreadsheetId=sheet_id, range=range_name).execute()
        values = result.get('values', [])
        headers = values[0] if values else []
        return {"headers": headers}
        
    except Exception as e:
        print(f"[GOOGLE] Error fetching headers: {e}")
        return {"headers": [], "error": str(e)}

@app.get("/api/sheets/{sheet_id}/data")
async def get_sheet_data(sheet_id: str, range: str = "Sheet1", user: dict = Depends(get_current_user)):
    """
    Fetch data from a specific Google Sheet for column selection and import.
    """
    from backend.supabase_client import supabase_adapter
    token_data = supabase_adapter.get_google_tokens(user.id)
    
    if not token_data or not token_data.get("refresh_token"):
        raise HTTPException(status_code=401, detail="Google Account not linked")
    
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        
        creds = Credentials(
            token=None,
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ.get("GOOGLE_CLIENT_ID"),
            client_secret=os.environ.get("GOOGLE_CLIENT_SECRET"),
            scopes=["https://www.googleapis.com/auth/spreadsheets", "https://www.googleapis.com/auth/drive.readonly"]
        )
        
        service = build('sheets', 'v4', credentials=creds)
        
        # Get sheet data
        sheet_range = f"'{range}'!A1:ZZ1000" if range else "A1:ZZ1000"
        result = service.spreadsheets().values().get(
            spreadsheetId=sheet_id,
            range=sheet_range
        ).execute()
        
        values = result.get('values', [])
        
        if not values:
            return {"rows": []}
        
        # Convert to list of dictionaries using first row as headers
        headers = values[0]
        rows = []
        
        for row_data in values[1:]:
            # Pad row if it's shorter than headers
            row_dict = {}
            for i, header in enumerate(headers):
                row_dict[header] = row_data[i] if i < len(row_data) else ""
            rows.append(row_dict)
        
        return {"rows": rows, "headers": headers}
        
    except Exception as e:
        print(f"[SHEETS] Error fetching sheet data: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to fetch sheet data: {str(e)}")

@app.post("/api/calendars/select")
async def select_calendar(payload: dict):
    return {"status": "error", "message": "Disabled"}


from fastapi.responses import RedirectResponse


# --- TWILIO INTEGRATION ---
@app.post("/twilio/incoming")
async def twilio_incoming(request: Request):
    print(f"[TWILIO INCOMING] Hit received! Params: {request.query_params}")
    """
    Handle incoming calls from Twilio.
    Returns TwiML to connect to the Media Stream.
    """
    # Dynamic Host for TwiML (uses the incoming request's host or hardcoded ngrok)
    host = request.headers.get("host") or "localhost:8028"
    
    # WebSocket URL
    ws_url = f"wss://{host}/twilio/ws"
    
    print(f"[TWILIO INCOMING] Query Params: {request.query_params}") # DEBUG
    
    # Twilio sends inbound call fields (From, To, CallSid, AccountSid) as POST form body,
    # NOT as query params. Read both sources; form body takes priority for inbound.
    try:
        form_data = await request.form()
    except Exception:
        form_data = {}
    
    def get_param(key, default=None):
        """Check form body first, then query string."""
        return form_data.get(key) or request.query_params.get(key) or default
    
    print(f"[TWILIO INCOMING] Form Body Keys: {list(form_data.keys())}") # DEBUG
    
    # Extract Context & Prompt & Call Type
    context_encoded = request.query_params.get("context", "{}")
    prompt_encoded = request.query_params.get("prompt", "")
    call_type = request.query_params.get("call_type", "inbound")
    call_sid = get_param("CallSid") or get_param("call_sid")
    account_sid = get_param("AccountSid")
    
    # --- PHONE NUMBER EXTRACTION ---
    # Inbound: 'From' is the caller, 'To' is the Twilio number
    # Outbound: 'To' is the destination, 'From' is the Twilio number
    if call_type == "outbound":
        phone_number = get_param("To") or get_param("phone") or "Unknown"
    else:
        phone_number = get_param("From") or get_param("phone") or "Unknown"
        
    print(f"[TWILIO INCOMING] Extracted Call Type: {call_type} | Phone: {phone_number} | CallSid: {call_sid}") # DEBUG
    
    import urllib.parse
    import xml.sax.saxutils as saxutils
    
    # --- WORKFLOW ROUTING (INBOUND) ---
    if call_type == 'inbound' and account_sid:
        try:
            user_id = supabase_adapter.get_user_by_subaccount_sid(account_sid)
            if user_id:
                # Find active workflow for inbound calls
                wf = supabase_adapter.get_active_workflow_for_trigger(user_id, trigger_type='call_ended', run_on='inbound')
                if wf:
                    # PROMPT INJECTION REMOVED PER USER REQUEST
                    # Only inject workflow_id for routing
                    print(f"[TWILIO INCOMING] 🚀 Linked Inbound Workflow: {wf['name']}")
                    
                    # Inject workflow_id into context
                    try:
                        current_ctx = json.loads(urllib.parse.unquote(context_encoded) or "{}")
                    except:
                        current_ctx = {}
                        
                    current_ctx['workflow_id'] = wf['id']
                    context_encoded = urllib.parse.quote(json.dumps(current_ctx))
        except Exception as e:
            print(f"[TWILIO INCOMING] Workflow lookup error: {e}")

    try:
        # Decode Context
        context_json = urllib.parse.unquote(context_encoded)
        if not context_json: context_json = "{}"
        parsed = json.loads(context_json)
        clean_context_str = json.dumps(parsed)
        
        # Decode Prompt
        prompt_decoded = urllib.parse.unquote(prompt_encoded) if prompt_encoded else ""
        
    except Exception as e:
        print(f"[TWILIO] Invalid param: {e}")
        clean_context_str = "{}"
        prompt_decoded = ""
        
    # XML Escape (Manually escape quotes for attributes)
    context_xml_safe = saxutils.escape(clean_context_str).replace('"', '&quot;')
    prompt_xml_safe = saxutils.escape(prompt_decoded).replace('"', '&quot;')
    
    twilio_number = get_param("To") if call_type == "inbound" else get_param("From")
    if not twilio_number:
        twilio_number = "Unknown"
        
    twiml_response = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>Connecting to AI Agent.</Say>
    <Connect>
        <Stream url="{ws_url}">
             <Parameter name="aCustomParameter" value="someValue" />
             <Parameter name="context" value="{context_xml_safe}" />
             <Parameter name="system_prompt" value="{prompt_xml_safe}" />
             <Parameter name="call_type" value="{call_type}" />
             <Parameter name="phone_number" value="{phone_number}" />
             <Parameter name="call_sid" value="{call_sid or ''}" />
             <Parameter name="call_from" value="{phone_number}" /> 
             <Parameter name="twilio_number" value="{twilio_number}" /> 
        </Stream>
    </Connect>
</Response>"""
    
    return Response(content=twiml_response, media_type="application/xml")

@app.websocket("/twilio/ws")
async def twilio_ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    print("[TWILIO] WS Connected", flush=True)
    
    agent = None
    inbound_buffer = bytearray()
    silence_frames = 0
    start_time = time.time()  # Track duration
    # Audio Configuration
    SAMPLE_RATE = 8000
    CHANNELS = 1
    # VAD / Barge-In Sensitivity
    # Decreased to 800 for more aggressive barge-in detection
    SILENCE_THRESHOLD = 400 # Highly Sensitive for instant barge-in
    
    # Silence Wait: 0.3s (More aggressive)
    # 15 frames * 20ms = 300ms
    SILENCE_LIMIT_FRAMES = 15 
    
    MIN_SPEECH_DURATION = 0.4 # Catch short "Yes/No"
    MIN_AUDIO_BYTES = int(16000 * 2 * MIN_SPEECH_DURATION) # 16kHz * 2 bytes/sample * seconds
    stream_sid = None
    
    # Task Tracking for Barge-In
    current_response_task = None
    
    # Call Logging
    transcript_log = []
    audio_packets_count = 0
    current_call_id = None
    call_sid_extracted = None
    stream_sid = None
    agent_finish_time = 0.0
    probe_count = 0
    
    # Speculative STT tracking
    speculative_pulse_bytes = 0
    is_checking_speech = False
    last_barge_in_time = 0.0
    
    async def play_agent_response(audio_bytes=None, text=None):
        """
        Helper to run Agent processing in background.
        Supports Cancellation (Barge-In).
        """
        nonlocal stream_sid
        nonlocal call_sid_extracted
        nonlocal current_call_id
        # nonlocal transcript_log # Access outer list
        nonlocal last_activity_time
        nonlocal probe_count
        nonlocal agent_finish_time
        
        try:
            stream_gen = None
            if audio_bytes:
                stream_gen = agent.process_audio_stream(audio_bytes)
            elif text:
                stream_gen = agent.say(text)
            
            if stream_gen:
                async for chunk_or_text, audio_chunk in stream_gen:
                    
                    # Capture Transcript
                    if chunk_or_text and isinstance(chunk_or_text, dict):
                        if chunk_or_text.get("user"):
                            msg = f"User: {chunk_or_text['user']}"
                            print(f"[TRANSCRIPT] {msg}")
                            transcript_log.append(msg)
                            # REAL-TIME LOGGING
                            if current_call_id:
                                try:
                                    supabase_adapter.append_to_transcript(current_call_id, msg)
                                except: pass
                                 
                        if chunk_or_text.get("agent"):
                            msg = f"Agent: {chunk_or_text['agent']}"
                            # print(f"[TRANSCRIPT] {msg}")
                            transcript_log.append(msg)
                            # REAL-TIME LOGGING
                            if current_call_id:
                                try:
                                    supabase_adapter.append_to_transcript(current_call_id, msg)
                                except: pass
                        
                        if chunk_or_text.get("control") == "end_call":
                            print(f"[TWILIO] End Call Signal Received. SID: {call_sid_extracted}", flush=True)
                            if call_sid_extracted:
                                try:
                                    # Force immediate disconnection on the phone
                                    provisioner = get_provisioner()
                                    t_client = provisioner.client
                                    t_client.calls(call_sid_extracted).update(status='completed')
                                    print(f"[TWILIO] REST API Hangup SUCCESS for SID: {call_sid_extracted}")
                                except Exception as tw_err:
                                    print(f"[TWILIO] REST API Hangup ERROR: {tw_err}")
                            else:
                                print(f"[TWILIO] ERROR: Received end_call signal but call_sid_extracted is NULL. Cannot hang up.")
                            
                            try:
                                await websocket.close()
                            except Exception: pass
                            return

                    if audio_chunk:
                        # Resample to 8k if needed (zero overhead if already 8k)
                        if SAMPLE_RATE != 8000 and len(audio_chunk) > 0:
                            audio_pcm_8k = _ratecv(audio_chunk, SAMPLE_RATE, 8000)
                        else:
                            audio_pcm_8k = audio_chunk
                        
                        # Convert Agent Audio (PCM 8k) -> Mulaw 8k (8000 samples/sec)
                        audio_mulaw_out = _lin2ulaw(audio_pcm_8k)
                        
                        # TRACK PLAYBACK TIME: 1 byte mulaw = 1 sample. 8000 samples = 1 second.
                        chunk_duration = len(audio_mulaw_out) / 8000.0
                        # Estimated time when this chunk will finish playing
                        agent_finish_time = max(agent_finish_time, time.time()) + chunk_duration

                        payload_out = base64.b64encode(audio_mulaw_out).decode("utf-8")
                        
                        res_msg = {
                            "event": "media",
                            "streamSid": stream_sid,
                            "media": { "payload": payload_out }
                        }
                        await websocket.send_text(json.dumps(res_msg))
                    
                    # Yield control to allow cancellation to propagate immediately
                    await asyncio.sleep(0)
                        
        except (asyncio.CancelledError, Exception) as e:
            if isinstance(e, asyncio.CancelledError):
                 print("[TWILIO] Agent Interrupted (Barge-In)", flush=True)
                 if hasattr(agent, "interrupt"):
                     try:
                         await agent.interrupt()
                     except Exception:
                         pass
            else:
                 msg = str(e)
                 if "websocket.close" in msg or "already completed" in msg or "closed" in msg.lower():
                     pass # Ignore expected close errors
                 else:
                     print(f"[TWILIO] Play Error: {e}", flush=True)

            # Send Clear Message to Twilio to flush their buffer
            if stream_sid:
                try:
                    # AWAIT clear signal to prioritize it over any other task
                    await websocket.send_text(json.dumps({
                        "event": "clear",
                        "streamSid": stream_sid
                    }))
                    # DOUBLE FLUSH for Twilio reliability
                    await websocket.send_text(json.dumps({
                        "event": "clear",
                        "streamSid": stream_sid
                    }))
                except: pass
            
            # On cancellation/barge-in, we stop tracking future finish time
            agent_finish_time = time.time()

    try:
        print("[Twilio] Initializing Groq Agent...", flush=True)
        
        # Load Automation Rules for Default User context if possible
        default_user = None # auth_module removed. Logic handled in Start Event.
        user_context_rules = []
        user_email_for_call = None # Ensure scope visibility
        settings = {}  # Initialize settings
        is_cal_enabled = False  # Initialize calendar flag
        
        if default_user:
             user_email_for_call = default_user  # SET EMAIL FOR AUTOMATION
             
             # Get user_id from email to load from app_options table
             try:
                 pass # import os removed
                 pass # import removed
                 pass # import os removed
                 
                 # Use admin client to lookup user by email
                 admin_client = create_client(
                     os.environ.get("SUPABASE_URL"),
                     os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
                 )
                 user_response = admin_client.auth.admin.list_users()
                 
                 user_id = None
                 for u in user_response:
                     if u.email == default_user:
                         user_id = u.id
                         break
                 
                 if user_id:
                     # Load from app_options table (correct source!)
                     settings = supabase_adapter.get_app_options(user_id) or {}
                     print(f"[Twilio] Loaded settings from app_options for user {user_id}")
                     
                     # Get automation rules using the correct key from settings
                     user_context_rules = settings.get('automation_rules', [])
                     
                     is_cal_enabled = settings.get('enable_calendar', False)
                 else:
                     print(f"[Twilio] WARN: Could not find user_id for {default_user}")
             except Exception as e:
                 print(f"[Twilio] Error loading app_options: {e}")
                 traceback.print_exc()



        # Init State
        audio_packets_count = 0
        inbound_buffer = bytearray()
        silence_frames = 0
        current_response_task = None
        current_metadata = "{}" # Initialize metadata variable

        # Speculative STT state reset
        speculative_pulse_bytes = 0
        is_checking_speech = False
        
        # Default Agent with user settings from database AND call context
        agent = GroqAgent(
            api_key=os.environ.get("GROQ_API_KEY"), 
            output_sample_rate=8000, 
            automation_rules=user_context_rules,
            enable_calendar=is_cal_enabled,
            user_settings=settings,  # ✅ Pass settings from app_options table
        )
        print("[Twilio] Agent Ready. Waiting for events...", flush=True)

        while True:
            # 1. Receive Message
            try:
                data = await websocket.receive_text()
                msg = json.loads(data)
                # print(f"[DEBUG] WS Msg: {msg.keys()}", flush=True) # Too noisy for media?
                if msg.get('event') == 'start':
                     print(f"[DEBUG] FULL START MSG: {json.dumps(msg)}", flush=True)
            except WebSocketDisconnect:
                print("[Twilio] Client Disconnected directly.", flush=True)
                break

            event_type = msg.get("event")
            
            if event_type == "connected":
                print(f"[Twilio] Connected. Protocol: {msg.get('protocol')}", flush=True)

            elif event_type == "start":
                stream_sid = msg['start']['streamSid']
                # Try multiple case variations for CallSid
                call_sid_extracted = msg['start'].get('callSid') or msg['start'].get('CallSid')
                
                # Check customParameters fallback
                custom_params = msg['start'].get('customParameters', {})
                if not call_sid_extracted:
                    call_sid_extracted = custom_params.get('call_sid')
                
                print(f"!!! WEBSOCKET RECEIVED CALL SID: {call_sid_extracted} !!!", flush=True) # DEBUG
                call_from = msg['start'].get('customParameters', {}).get('call_from', 'Unknown')
                print(f"[Twilio] Stream Started: {stream_sid} from {call_from}", flush=True)
                print(f"[DEBUG] Raw Start Msg: {json.dumps(msg)}", flush=True)
                
                # --- USER AUTHENTICATION VIA SESSION ID ---
                custom_params = msg['start'].get('customParameters', {})
                
                # --- CALL CONTEXT EXTRACTION & AGENT UPDATE ---
                # --- CALL CONTEXT EXTRACTION & AGENT UPDATE ---
                print(f"[DEBUG] Custom Params: {custom_params}") # Added Debug
                call_context_str = custom_params.get('context', '{}')
                system_prompt = custom_params.get('system_prompt', '')
                
                # improved call_type extraction with fallback
                call_type = custom_params.get('call_type')
                if not call_type:
                    try:
                        ctx_check = json.loads(call_context_str)
                        call_type = ctx_check.get('call_type', 'inbound')
                        print(f"[DEBUG] CallType fallback to Context: {call_type}")
                    except:
                        call_type = 'inbound'
                
                print(f"[DEBUG] Final Decision Call Type: {call_type}")
                
                # --- STRICT PHONE EXTRACTION (CONSOLIDATED) ---
                if not call_sid_extracted:
                        call_sid_extracted = msg['start'].get('callSid') or msg['start'].get('CallSid')
                
                phone_number = await extract_phone_with_fallback(
                    custom_params, 
                    call_sid_extracted, 
                    msg['start'].get('accountSid'),
                    call_type
                )
                
                if phone_number == "Unknown":
                    print(f"[CRITICAL] Phone number missing for CallSid {call_sid_extracted}! Rejecting call.", flush=True)
                    # Send a rejection message if protocol allows, otherwise just close
                    await websocket.close(code=1008, reason="Phone number required")
                    return # Exit the function for this connection

                print(f"[DEBUG] Extracted Phone: {phone_number}")

                # --- METADATA PRESERVATION (START) ---
                m_payload = {
                    "call_type": call_type,
                    "call_sid": call_sid_extracted,
                    "phone_number": phone_number
                }
                current_metadata = json.dumps(m_payload)
                print(f"[DEBUG] Initial Metadata Captured: {current_metadata}")

                # Initialize call_context to empty dict to prevent NameError in finally block
                call_context = {}

                # --- REMOVED PREMATURE PROMPT LOGIC ---
                # Logic moved to specific USER RESOLUTION blocks (Active/Default)
                # to ensure we use the LATEST DB settings, not stale init settings.
                # -------------------------------------

                # --- CALL CONTEXT EXTRACTION & AGENT UPDATE ---

                session_id = custom_params.get('session_id')
                twilio_number = custom_params.get('twilio_number')
                
                # Default values
                user_id = None
                user_email_for_call = 'guest@web'
                settings_full = {}
                user_token_payload = None
                agent_data = None
                
                if twilio_number and twilio_number != "Unknown":
                    try:
                        agent_data = supabase_adapter.get_agent_by_phone(twilio_number)
                        if agent_data:
                            user_id = agent_data.get("user_id")
                            is_cal_enabled = agent_data.get("enable_calendar", False)
                            settings_full = {
                                "system_instruction": agent_data.get("system_prompt", ""),
                                "voice_id": agent_data.get("voice_id"),
                                "google_tokens": {"refresh_token": agent_data.get("google_refresh_token")} if agent_data.get("google_refresh_token") else None,
                                "enable_calendar": is_cal_enabled
                            }
                            print(f"[Twilio] Resolved agent from phone: {agent_data.get('name')} ({agent_data.get('id')}) for user {user_id}")
                    except Exception as e:
                        print(f"[Twilio] Failed to resolve agent from phone: {e}")
                
                if agent_data:
                    # Fetch Google Tokens
                    user_token_payload = supabase_adapter.get_google_tokens(user_id)
                    
                    # Fetch rules
                    try:
                        integrations = supabase_adapter.get_app_integrations(user_id)
                        user_context_rules = [
                            {
                                "id": i.get("id"),
                                "service": i.get("service_type"),
                                "is_active": i.get("is_active"),
                                **(i.get("config_json") or {})
                            } for i in integrations
                        ]
                    except:
                        user_context_rules = []
                        
                    # Override user email if active session exists
                    if session_id and session_id in ACTIVE_USER_SESSIONS:
                        user_session = ACTIVE_USER_SESSIONS[session_id]
                        user_email_for_call = user_session['user_email']
                
                elif session_id and session_id in ACTIVE_USER_SESSIONS:
                    # Get user info from active session
                    user_session = ACTIVE_USER_SESSIONS[session_id]
                    user_id = user_session['user_id']
                    user_email_for_call = user_session['user_email']
                    # REFETCH SETTINGS FROM DB (Ensure freshness)
                    try:
                        settings_full = supabase_adapter.get_app_options(user_id) or {}
                        user_session['settings'] = settings_full # Update cache
                        print(f"[Twilio] Refetched fresh settings for {user_id}")
                    except Exception as e:
                        print(f"[Twilio] Settings refetch failed, using cache: {e}")
                        settings_full = user_session['settings']
                    user_context_rules = user_session['rules']
                    is_cal_enabled = user_session['calendar_enabled']
                    
                    print(f"[Twilio] Found session: {session_id} for User: {user_email_for_call} ({user_id})")
                    
                    # Fetch Google Tokens
                    user_token_payload = supabase_adapter.get_google_tokens(user_id)
                    
                    # --- STRICT PROMPT LOGIC FOR ACTIVE SESSION ---
                    # 1. Base Prompt Selection
                    base_instr = settings_full.get("system_instruction") or settings_full.get("system_prompt") or "You are a helpful AI assistant."
                    if call_type == 'outbound':
                        out_instr = settings_full.get("outbound_system_instruction")
                        if out_instr:
                            print(f"[Twilio] 🚀 Active Session: Switching to OUTBOUND Instruction")
                            base_instr = out_instr
                        else:
                            print(f"[Twilio] ⚠️ Active Session: Outbound call but no 'outbound_system_instruction' found. Using Generic Fallback.")
                            base_instr = "You are a helpful AI assistant. (No Outbound Prompt Configured)"
                    
                    agent.update_system_prompt(base_instr)

                    # 2. Context & Specific Prompt
                    if call_context_str:
                         try:
                             call_ctx = json.loads(call_context_str)
                             agent.update_call_context(call_ctx)
                         except: pass

                    # 3. Add Mode Header (Optional, user wanted Clean)
                    # agent.system_instruction = f"[MODE: {call_type.upper()} CALL]\n" + agent.system_instruction

                    # 4. Specific Instruction from UI (OVERWRITES if present)
                    if system_prompt:
                         agent.update_system_prompt(system_prompt)

                    # ---------------------------------------------
                    
                    # Log Call
                    # sys_prompt optimized out
                    
                    # --- PRESERVATION FIX ---
                    # Metadata already updated above, but ensuring it's fresh for this path
                    m_payload = {
                        "call_type": call_type,
                        "call_sid": call_sid_extracted,
                        "phone_number": phone_number
                    }
                    current_metadata = json.dumps(m_payload)

                    current_call_id = perform_safe_logging(
                        user_id, 
                        call_type, 
                        call_sid_extracted, 
                        phone_number,
                        agent.system_instruction if agent else "N/A",
                        "in-progress",
                        "web-direct"
                    )
                    print(f"[LOGGING] Call Logged: {current_call_id} | Type: {call_type} (Active Session)")
                    
                else:
                    # Fallback: Use most recent active session
                    if ACTIVE_USER_SESSIONS:
                        # Get the most recent session (last item in dict)
                        recent_session_id = list(ACTIVE_USER_SESSIONS.keys())[-1]
                        recent_session = ACTIVE_USER_SESSIONS[recent_session_id]
                        
                        user_id = recent_session['user_id']
                        user_email_for_call = recent_session['user_email']
                        # REFETCH SETTINGS FROM DB (Ensure freshness)
                        try:
                            settings_full = supabase_adapter.get_app_options(user_id) or {}
                            recent_session['settings'] = settings_full # Update cache
                            print(f"[Twilio] Refetched fresh settings for {user_id} (fallback)")
                        except Exception as e:
                            print(f"[Twilio] Settings refetch failed, using cache: {e}")
                            settings_full = recent_session['settings']
                        user_context_rules = recent_session['rules']
                        is_cal_enabled = recent_session['calendar_enabled']
                        
                        print(f"[Twilio] Using most recent session: {recent_session_id} for User: {user_email_for_call} ({user_id})")
                        
                        # Fetch Google Tokens
                        user_token_payload = supabase_adapter.get_google_tokens(user_id)
                        
                        # Ensure metadata is updated for Fallback Path
                        m_payload = {
                            "call_type": call_type,
                            "call_sid": call_sid_extracted,
                            "phone_number": phone_number
                        }
                        current_metadata = json.dumps(m_payload)

                        current_call_id = perform_safe_logging(
                            user_id, 
                            call_type, 
                            call_sid_extracted, 
                            phone_number,
                            agent.system_instruction if agent else "N/A",
                            "in-progress",
                            "web-direct"
                        )
                        print(f"[LOGGING] Call Logged: {current_call_id} | Type: {call_type} (Fallback Session)")
                        
                    else:
                        # No active sessions - use default user fallback
                        print("[Twilio] No active sessions found, using default user fallback")
                        
                        # Use known user ID from your system
                        default_user_id = os.environ.get("DEFAULT_USER_ID", "")
                        
                        try:
                            print(f"[Twilio] 🟡 ATTEMPTING to fetch settings for default user: {default_user_id}")
                            settings_full = supabase_adapter.get_app_options(default_user_id) or {}
                            print(f"[Twilio] 🟢 Fetched settings keys: {list(settings_full.keys())}")
                            
                            user_token_payload = supabase_adapter.get_google_tokens(default_user_id)
                            
                            # Get user email
                            try:
                                users_response = supabase.auth.admin.list_users()
                                default_user_email = "rahulsamineni1234@gmail.com"  # Default fallback
                                
                                for user in users_response:
                                    if user.id == default_user_id:
                                        default_user_email = user.email
                                        break
                            except Exception as auth_err:
                                print(f"[Twilio] Auth Admin list_users failed: {auth_err}")
                                default_user_email = "rahulsamineni1234@gmail.com"
                            
                            user_id = default_user_id
                            user_email_for_call = default_user_email
                            
                            # Load automation rules
                            integrations = supabase_adapter.get_app_integrations(default_user_id)
                            user_context_rules = [
                                {
                                    "id": i.get("id"),
                                    "service": i.get("service_type"),
                                    "is_active": i.get("is_active"),
                                    **(i.get("config_json") or {})
                                } for i in integrations
                            ]
                            
                            # Calendar Toggle
                            raw_cal = settings_full.get("enable_calendar", False)
                            is_cal_enabled = (raw_cal is True or str(raw_cal).lower() == "true")
                            
                            print(f"[Twilio] Using default user: {default_user_email} ({user_id})")
                            
                            # Log Call with correct Metadata
                            # STRICT PROMPT SELECTION FOR DEFAULT USER
                            base_instr = settings_full.get("system_instruction") or settings_full.get("system_prompt") or "You are a helpful AI assistant."
                            
                            if call_type == 'outbound':
                                out_instr = settings_full.get("outbound_system_instruction")
                                if out_instr:
                                    print(f"[Twilio] 🚀 Default User: Switching to OUTBOUND Instruction")
                                    base_instr = out_instr
                                else:
                                    print(f"[Twilio] ⚠️ Default User: Outbound call but no 'outbound_system_instruction' found. Using Generic Fallback.")
                                    base_instr = "You are a helpful AI assistant. (No Outbound Prompt Configured)"
                            
                            # Update Agent Instance (CRITICAL FIX)
                            agent.update_system_prompt(base_instr)
                            
                            if system_prompt:
                                 agent.update_system_prompt(system_prompt)


                            # Update Context if available
                            if call_context_str:
                                 try:
                                     call_ctx = json.loads(call_context_str)
                                     agent.update_call_context(call_ctx)
                                 except: pass

                            # Ensure metadata is updated for Default User Path
                            m_payload = {
                                "call_type": call_type,
                                "call_sid": call_sid_extracted,
                                "phone_number": phone_number
                            }
                            current_metadata = json.dumps(m_payload)

                            current_call_id = perform_safe_logging(
                                user_id, 
                                call_type, 
                                call_sid_extracted, 
                                phone_number,
                                agent.system_instruction if agent else "N/A",
                                "in-progress",
                                "twilio-default"
                            )
                            print(f"[LOGGING] Call Logged: {current_call_id} | Type: {call_type} (Default User)")
                            
                        except Exception as e:
                            print(f"[Twilio] Default user setup failed: {e}")
                            # Ultimate fallback
                            user_id = None
                            user_email_for_call = "guest@web"
                            settings_full = {}
                            user_context_rules = []
                            is_cal_enabled = False
                
                print(f"[Twilio] Starting Session for User ID: {user_id} ({user_email_for_call})")

                # 5. Initialize Agent
                agent = GroqAgent(
                    api_key=GROQ_KEY,
                    phone=phone_number if phone_number != "Unknown" else None,
                    enable_calendar=is_cal_enabled,
                    user_settings=settings_full,
                    automation_rules=user_context_rules,
                    user_token=user_token_payload,
                    agent_metadata=agent_data
                )

                # Ensure second agent also uses Outbound Base Prompt if needed
                if call_type == 'outbound' and agent:
                    out_base = settings_full.get("outbound_system_prompt")
                    if out_base:
                        print(f"[Twilio] 🚀 Switching to OUTBOUND Base Prompt (Re-init)")
                        agent.system_instruction = out_base

                # Re-apply Call Context & System Prompt to the NEW Agent
                if call_context:
                    agent.update_call_context(call_context)
                
                if system_prompt:
                    agent.update_system_prompt(system_prompt)

                
                # current_response_task = asyncio.create_task(play_agent_response(text="Namaste! Welcome to Premium Cars. Which language do you prefer?"))
                
                # Dynamic Greeting Task
                async def dynamic_intro():
                     greeting_text = await agent.generate_greeting()
                     if greeting_text:
                         await play_agent_response(text=greeting_text)
                
                current_response_task = asyncio.create_task(dynamic_intro())
                
            elif event_type == "media":
                audio_packets_count += 1
                payload_base64 = msg["media"]["payload"]
                audio_mulaw = base64.b64decode(payload_base64)
                
                # Decode & Resample
                audio_pcm_8k = _ulaw2lin(audio_mulaw)
                audio_pcm_16k = _ratecv(audio_pcm_8k, 8000, 16000)
                
                # Check RMS for Barge-In
                rms = _rms(audio_pcm_16k)
                
                # --- ECHO PROTECTION ---
                is_audio_playing = (time.time() < agent_finish_time)
                # Hyper-Sensitive Echo Protection (1.2x instead of 1.8x)
                effective_threshold = SILENCE_THRESHOLD * 1.2 if is_audio_playing else SILENCE_THRESHOLD

                if audio_packets_count % 100 == 0:
                    print(f"[DEBUG RMS] packet#{audio_packets_count} rms={rms:.1f} threshold={effective_threshold:.1f} buf_len={len(inbound_buffer)}", flush=True)

                if rms > effective_threshold:
                    # ** BARGE-IN TRIGGER **
                    if current_response_task and not current_response_task.done():
                        print(f"[TWILIO] Barge-in! RMS: {rms:.1f} (Thr: {effective_threshold:.1f}) - Interrupting Agent...", flush=True)
                        current_response_task.cancel()
                        
                        # Reset inbound buffer to capture ONLY the interruption part
                        inbound_buffer = bytearray()
                        speculative_pulse_bytes = 0
                        
                        # Immediate clear to flush Twilio's audio buffer
                        try:
                            if websocket.client_state == 1: # Connected
                                # AWAIT the clear signal to prioritize it over the cancel logic
                                await websocket.send_text(json.dumps({
                                    "event": "clear",
                                    "streamSid": stream_sid
                                }))
                                # DOUBLE FLUSH
                                await websocket.send_text(json.dumps({
                                    "event": "clear",
                                    "streamSid": stream_sid
                                }))
                        except: pass
                        agent_finish_time = time.time() # Reset playback tracker
                        if hasattr(agent, "interrupt"):
                            try:
                                await agent.interrupt()
                            except Exception as _ie:
                                print(f"[TWILIO] agent.interrupt error: {_ie}", flush=True)
                    
                    silence_frames = 0
                    inbound_buffer.extend(audio_pcm_16k)
                    
                    # USER ACTIVITY DETECTED
                    last_activity_time = time.time()
                    probe_count = 0
                else:
                    silence_frames += 1
                    if len(inbound_buffer) > 0: 
                        inbound_buffer.extend(audio_pcm_16k)
                
                # Silence logic (Processing User Speech)
                if silence_frames > SILENCE_LIMIT_FRAMES:
                    if len(inbound_buffer) > MIN_AUDIO_BYTES:
                        print(f"[Twilio] User Spoke: {len(inbound_buffer)} bytes.", flush=True)
                        
                        # Wrap in WAV
                        wav_io = io.BytesIO()
                        with wave.open(wav_io, 'wb') as wav_f:
                            wav_f.setnchannels(1)
                            wav_f.setsampwidth(2)
                            wav_f.setframerate(16000)
                            wav_f.writeframes(inbound_buffer)
                        wav_io.seek(0)
                        audio_bytes = wav_io.read()
                        
                        # --- PROCESS THE NEW INPUT ---
                        print("[TWILIO] Processing new user input...", flush=True)
                        current_response_task = asyncio.create_task(play_agent_response(audio_bytes=audio_bytes))
                        
                        last_activity_time = time.time() # Reset on dispatch
                        probe_count = 0

                        inbound_buffer = bytearray()
                        silence_frames = 0
                    elif len(inbound_buffer) > 0:
                        inbound_buffer = bytearray()
                        silence_frames = 0
                
                # --- MULTI-STAGE SILENCE WATCHDOG LOGIC (7s -> 5s -> 3s -> Cut Call) ---
                is_agent_speaking = (current_response_task and not current_response_task.done())
                is_audio_playing = (time.time() < agent_finish_time)

                if is_agent_speaking or is_audio_playing:
                    # Agent is active or audio buffer is still playing
                    last_activity_time = time.time()
                else:
                    # Agent is truly idle - check for user silence
                    silence_duration = time.time() - last_activity_time

                    # Stage 0: 7s of initial silence -> Probe 1 in active language
                    if probe_count == 0 and silence_duration >= 7.0:
                        probe_count = 1
                        last_activity_time = time.time()
                        curr_lang = _resolve_current_language(agent=agent)
                        p_text = _get_silence_prompt_text(1, curr_lang)
                        print(f"[TWILIO] 7s silence detected. Probing user (Stage 1, lang={curr_lang}): '{p_text}'", flush=True)
                        current_response_task = asyncio.create_task(play_agent_response(text=p_text))

                    # Stage 1: 5s of silence after Probe 1 -> Probe 2 in active language
                    elif probe_count == 1 and silence_duration >= 5.0:
                        probe_count = 2
                        last_activity_time = time.time()
                        curr_lang = _resolve_current_language(agent=agent)
                        p_text = _get_silence_prompt_text(2, curr_lang)
                        print(f"[TWILIO] 5s silence after Stage 1. Probing user (Stage 2, lang={curr_lang}): '{p_text}'", flush=True)
                        current_response_task = asyncio.create_task(play_agent_response(text=p_text))

                    # Stage 2: 3 additional seconds of silence after Probe 2 -> CUT THE CALL
                    elif probe_count >= 2 and silence_duration >= 3.0:
                        print(f"[TWILIO] Silence duration {silence_duration:.1f}s after 7s + 5s + 3s probes. Cutting call now.", flush=True)
                        if call_sid_extracted:
                            try:
                                provisioner = get_provisioner()
                                t_client = provisioner.client
                                t_client.calls(call_sid_extracted).update(status='completed')
                            except Exception as e:
                                print(f"Auto-Hangup Error: {e}")
                        break

            elif event_type == "stop":
                print(f"[TWILIO] Stream Stopped: {stream_sid}", flush=True)
                break

    except WebSocketDisconnect:
        print("[TWILIO] WS Disconnected", flush=True)
    except Exception as e:
        print(f"[TWILIO] Error: {e}", flush=True)
        # import traceback
        # traceback.print_exc()
    finally:
        print("[DEBUG] Finally block started!", flush=True)
        print(f"[DEBUG] current_call_id = {current_call_id}", flush=True)
        print(f"[DEBUG] user_email_for_call = {user_email_for_call}", flush=True)
        
        full_transcript = "" # Pre-initialize to avoid UnboundLocalError
        
        # END CALL LOGGING (TWILIO)
        # END CALL LOGGING (TWILIO)
        if current_call_id:
            try:
                # Capture Transcript & Duration
                duration_sec = int(time.time() - start_time)
                
                # PRESERVE TRANSCRIPT: Calculate from history
                def get_msg_field(msg, field):
                    if isinstance(msg, dict): return msg.get(field, "")
                    return getattr(msg, field, "")
                
                full_transcript = "\n".join([f"{get_msg_field(x, 'role')}: {get_msg_field(x, 'content')}" for x in agent.history]) if agent else ""
                
                # Ensure we don't save an empty transcript which prevents automation
                if not full_transcript or full_transcript.strip() == "":
                    full_transcript = "[Call Ended - No speech detected or transcript empty]"
                
                print(f"[LOGGING] Ending Call ID: {current_call_id} | Dur: {duration_sec}s | TransLen: {len(full_transcript)}", flush=True)
                
                # [NEW] Save transcript precisely for Outbound Calls
                if call_type == 'outbound' and call_sid_extracted:
                    try:
                        # SCHEMA FIX: Use 'calls'
                        supabase.table("calls").update({"transcript": full_transcript}).eq("call_sid", call_sid_extracted).execute()
                        print(f"[OUTBOUND] Transcript saved successfully to calls table for {call_sid_extracted}")
                    except Exception as e:
                        print(f"[OUTBOUND ERROR] Failed to save transcript to calls: {e}")
                
                # Save Final State
                final_user_id = user_id
                if not final_user_id and 'automation_user_id' in locals():
                    final_user_id = automation_user_id

                supabase_adapter.log_call(
                    user_id=final_user_id or user_id, 
                    transcript=full_transcript,
                    status="completed",
                    system_prompt=agent.system_instruction if agent else "N/A",
                    # connected_account="twilio-direct",
                    metadata=current_metadata,
                    call_id=current_call_id
                )
            except Exception as e:
                print(f"[ERROR] Failed to save transcript: {e}", flush=True)
            
            # Legacy Status Update (Redundant but safe to keep or remove - log_call handles it)
            # supabase_adapter.update_call_status(current_call_id, "completed")
            
            # --- SIMPLIFIED POST CALL AUTOMATION ---
            # Get the best user_id for automation (from session or call record)
            automation_user_id = user_id  # May already be set from start event
            
            # Try to get call record for additional context
            try:
                call_rec = supabase_adapter.get_call_by_id(current_call_id)
                if call_rec:
                    automation_user_id = call_rec.get('user_id')
                    print(f"[AUTO] Using call record user_id: {automation_user_id}")
            except Exception as e:
                print(f"[AUTO] Error getting call record: {e}")
            
            if automation_user_id:
                print(f"[AUTO] Triggering Post-Call Processing for User ID: {automation_user_id}", flush=True)
                
                # Get transcript directly from agent history
                transcript = ""
                if agent and agent.history:
                    def get_msg_field(msg, field):
                        if isinstance(msg, dict): return msg.get(field, "")
                        return getattr(msg, field, "")
                    transcript = "\n".join([f"{get_msg_field(x, 'role')}: {get_msg_field(x, 'content')}" for x in agent.history])
                
                # Get phone number from metadata or call record
                phone_number = ""
                try:
                    if call_rec and call_rec.get('metadata'):
                        import json as json_lib
                        meta = call_rec.get('metadata')
                        if isinstance(meta, str):
                            try:
                                meta = json_lib.loads(meta)
                            except:
                                meta = {}
                        if isinstance(meta, dict):
                            phone_number = meta.get("phone_number", "")
                    if not phone_number and call_rec:
                        phone_number = call_rec.get('to_number', "")
                except Exception as e:
                    print(f"[AUTO] Error getting phone number: {e}")
                
                # Get system prompt
                system_prompt = agent.system_instruction if agent else ""
                
                # Trigger post-call analysis with migrated function
                task = asyncio.create_task(
                    run_post_call_analysis(
                        room_name=f"call_{current_call_id}",
                        transcript=transcript,
                        user_id=automation_user_id,
                        phone_number=phone_number,
                        system_prompt=system_prompt
                    )
                )
                
                print(f"[AUTO] Background task started for call_id={current_call_id}")
                
                # Add completion callback
                def task_done_callback(task):
                    try:
                        task.result()
                        print(f"[AUTO] Background analysis task for {current_call_id} completed successfully", flush=True)
                    except asyncio.CancelledError:
                        print(f"[AUTO] Background analysis task for {current_call_id} was cancelled", flush=True)
                    except Exception as e:
                        print(f"[AUTO ERROR] Background analysis failed for {current_call_id}: {e}", flush=True)
                
                task.add_done_callback(task_done_callback)
            else:
                print(f"[WARN] No valid user_id found for automation. user_email_for_call={user_email_for_call}", flush=True)
                    

        elif audio_packets_count > 50:
            # Fallback for short calls that failed to start properly but had audio
            print(f"[TWILIO] Audio detected but no clean exit. Creating fallback call log...", flush=True)
            
            # Try to get user info for fallback logging
            fallback_user_id = user_id  # May already be set from start event
            
            # If still None, try from email
            if not fallback_user_id and user_email_for_call and user_email_for_call != "guest@web" and user_email_for_call is not None:
                try:
                    users_response = supabase.auth.admin.list_users()
                    for u in users_response:
                        if u.email == user_email_for_call:
                            fallback_user_id = u.id
                            break
                except:
                    pass
            
            # Final fallback: use hard-coded default user IDs
            if not fallback_user_id:
                if ACTIVE_USER_SESSIONS:
                    recent_session = list(ACTIVE_USER_SESSIONS.values())[-1]
                    fallback_user_id = recent_session.get('user_id')
                    print(f"[TWILIO] Using most recent session user_id: {fallback_user_id}", flush=True)
                else:
                    fallback_user_id = os.environ.get("DEFAULT_USER_ID", "")
                    print(f"[TWILIO] Using default hardcoded user_id: {fallback_user_id}", flush=True)
            
            if fallback_user_id:
                # Build transcript from agent history if available
                fallback_transcript = "[Call ended - transcript unavailable]"
                if agent and agent.history:
                    def get_msg_field(msg, field):
                        if isinstance(msg, dict): return msg.get(field, "")
                        return getattr(msg, field, "")
                    fallback_transcript = "\n".join([f"{get_msg_field(x, 'role')}: {get_msg_field(x, 'content')}" for x in agent.history])
                
                fallback_call_id = supabase_adapter.log_call(
                    user_id=fallback_user_id,
                    transcript=fallback_transcript or "[Call ended abruptly - fallback logging]",
                    status="completed",
                    system_prompt=agent.system_instruction if agent else "Fallback processing",
                    # connected_account="twilio-direct",
                    metadata=current_metadata
                )
                
                if fallback_call_id:
                    print(f"[TWILIO] Fallback call created with ID: {fallback_call_id}", flush=True)
                    print(f"[AUTO] Triggering Post-Call Processing for fallback call...", flush=True)
                    
                    # Use migrated post-call analysis for fallback
                    task = asyncio.create_task(
                        run_post_call_analysis(
                            room_name=f"fallback_{fallback_call_id}",
                            transcript=fallback_transcript or "[Call ended abruptly - fallback logging]",
                            user_id=fallback_user_id,
                            phone_number="",  # Not available in fallback
                            system_prompt=agent.system_instruction if agent else "Fallback processing"
                        )
                    )
                    
                    def task_done_callback(t):
                        try:
                            t.result()
                            print(f"[AUTO] Fallback background task completed successfully", flush=True)
                        except asyncio.CancelledError:
                            print(f"[AUTO] Fallback background task was cancelled", flush=True)
                        except Exception as e:
                            print(f"[AUTO ERROR] Fallback background task failed: {e}", flush=True)
                    
                    task.add_done_callback(task_done_callback)
                else:
                    print(f"[TWILIO] Failed to create fallback call log", flush=True)
            else:
                print("[TWILIO] Could not determine user_id for fallback logging", flush=True)
#        if current_call_id:
#            try:
#                final_status = "completed"
#                
#                # Retrieve call_context safely (it might be empty if initialization failed)
#                # Defined above to avoid NameError
#                
#                # Calculate Duration
#                duration_sec = int(time.time() - start_time)
#                
#                full_transcript = "\n".join([f"{x['role']}: {x['content']}" for x in agent.history])
#                print(f"[LOGGING] Ending Call ID: {current_call_id} | Duration: {duration_sec}s | TransLen: {len(full_transcript)}")
#                
#                supabase_adapter.log_call(
#                    user_id=user_id, # Might be None?
#                    transcript=full_transcript,
#                    status=final_status,
#                    system_prompt=agent.system_instruction if agent else "N/A",
#                    # connected_account="twilio-direct"
#                )
#            except Exception as e:
#                print(f"[ERROR] Finally block error: {e}")

# --- AGENT TEST ENDPOINT (lightweight, no call logging) ---
@app.websocket("/test-agent")
async def test_agent_ws(websocket: WebSocket):
    await websocket.accept()
    agent = None
    try:
        config_data = await websocket.receive_text()
        config = json.loads(config_data)

        user_token = config.get("token", "")
        user_id = None
        if user_token:
            try:
                user_response = supabase.auth.get_user(user_token)
                if user_response and user_response.user:
                    user_id = user_response.user.id
            except:
                pass

        # Load agent config
        agent_id = config.get("agent_id", "")
        system_prompt = config.get("system_prompt", "You are a helpful assistant.")
        settings = {}

        if agent_id and user_id:
            try:
                agent_data = supabase_adapter.get_agent_by_id(agent_id, user_id)
                if agent_data:
                    system_prompt = agent_data.get("system_prompt") or system_prompt
                    if agent_data.get("voice_id"):
                        settings["voice_id"] = agent_data["voice_id"]
                    if agent_data.get("google_refresh_token"):
                        settings["google_tokens"] = {"refresh_token": agent_data["google_refresh_token"]}
                    settings["enable_calendar"] = agent_data.get("enable_calendar", False)
            except:
                pass

        settings["system_instruction"] = system_prompt
        user_token = None
        if user_id:
            try:
                user_token = supabase_adapter.get_google_tokens(user_id)
            except Exception:
                pass

        agent = GroqAgent(
            api_key=GROQ_KEY,
            phone=config.get("phone", "test"),
            automation_rules=[],
            enable_calendar=settings.get("enable_calendar", False),
            user_settings=settings,
            user_token=user_token,
            output_sample_rate=8000,
            agent_metadata=agent_data
        )
        agent.update_system_prompt(system_prompt)
        await agent.connect_stt()

        await websocket.send_json({"status": "ready", "type": "agent_text", "payload": "[Agent ready — speak to test]"})

        # Same audio pipeline as real calls (Sarvam STT → Groq LLM → Cartesia TTS)
        # Browser sends 4096-sample chunks at 16kHz = 256ms per frame
        # Use shorter silence window than phone calls (which get smaller/faster chunks)
        from vad_engine import SileroVAD
        vad = SileroVAD(sample_rate=16000, speech_threshold=0.60)
        inbound_buffer = bytearray()
        silence_frames = 0
        current_task = None
        SILENCE_THRESHOLD = 800
        SILENCE_LIMIT_FRAMES = 6  # ~1.5s of silence at 256ms/frame from browser
        MIN_AUDIO_BYTES = int(16000 * 2 * 0.3)

        async def play_response(pcm_16k_bytes):
            nonlocal current_task
            try:
                async for chunk, audio in agent.process_audio_stream(pcm_16k_bytes, pcm_16k_bytes=pcm_16k_bytes):
                    if isinstance(chunk, dict) and chunk.get("agent"):
                        await websocket.send_json({"type": "agent_text", "payload": chunk["agent"]})
                    if audio:
                        await websocket.send_bytes(audio)
            except asyncio.CancelledError:
                pass
            except Exception as e:
                if "close" not in str(e).lower():
                    print(f"[TEST] play_response error: {e}")
            await websocket.send_json({"status": "ready"})

        while True:
            try:
                message = await websocket.receive()
            except Exception:
                break
            if message.get("type") == "websocket.disconnect":
                break
            if "text" in message:
                data = json.loads(message["text"])
                if data.get("type") == "audio_end":
                    if len(inbound_buffer) > MIN_AUDIO_BYTES:
                        pcm_chunk = bytes(inbound_buffer)
                        inbound_buffer = bytearray()
                        silence_frames = 0
                        vad.reset()
                        if current_task and not current_task.done():
                            current_task.cancel()
                        current_task = asyncio.create_task(play_response(pcm_chunk))
                    else:
                        inbound_buffer = bytearray()
                        await websocket.send_json({"status": "ready"})
            elif "bytes" in message:
                pcm_16k = message["bytes"]
                speech_prob, is_speech = vad.process_pcm(pcm_16k)
                rms = _rms(pcm_16k)

                if (is_speech or rms > SILENCE_THRESHOLD) and current_task and not current_task.done():
                    current_task.cancel()
                    try:
                        await websocket.send_json({"type": "clear", "status": "interrupted"})
                    except Exception:
                        pass

                await agent.stream_audio(pcm_16k)

                if is_speech or rms > 150:
                    silence_frames = 0
                    inbound_buffer.extend(pcm_16k)
                else:
                    silence_frames += 1
                    if len(inbound_buffer) > 0:
                        inbound_buffer.extend(pcm_16k)

                if silence_frames > SILENCE_LIMIT_FRAMES and len(inbound_buffer) > MIN_AUDIO_BYTES:
                    pcm_chunk = bytes(inbound_buffer)
                    inbound_buffer = bytearray()
                    silence_frames = 0
                    vad.reset()
                    avg_rms = _rms(pcm_chunk)
                    if avg_rms < 250:
                        continue
                    if current_task and not current_task.done():
                        current_task.cancel()
                    current_task = asyncio.create_task(play_response(pcm_chunk))
                elif silence_frames > SILENCE_LIMIT_FRAMES and len(inbound_buffer) > 0:
                    inbound_buffer = bytearray()
                    silence_frames = 0

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[TEST] Fatal: {e}")
    finally:
        if agent:
            await agent.disconnect_stt()


# --- BROWSER SIMULATOR ENDPOINT ---
@app.websocket("/browser-simulator")
async def browser_ws_endpoint(websocket: WebSocket):
    await websocket.accept()
    print("[BROWSER] WS Connected", flush=True)
    
    # Call State
    current_call_id = None
    start_time = time.time()
    current_metadata = "{}"
    user_id = None
    agent = None

    try:
        # 1. Wait for Config
        config_data = await websocket.receive_text()
        config = json.loads(config_data)
        print(f"[BROWSER] Config Received: {config}", flush=True)

        user_token = config.get("token")
        
        # Verify Token / User
        user_id = None
        if user_token:
             try:
                user_response = supabase.auth.get_user(user_token)
                if user_response and user_response.user:
                    user_id = user_response.user.id
                    print(f"[BROWSER] Supabase User: {user_id}", flush=True)
                else:
                    print("[BROWSER] Invalid User Token (No user found)", flush=True)
             except Exception as e:
                  print(f"[BROWSER] Token Verification Failed: {e}", flush=True)
        else:
             print("[BROWSER] No token provided in config", flush=True)
        
        # Load Settings
        settings = {}
        if user_id:
            settings = supabase_adapter.get_app_options(user_id) or {}
            print(f"[BROWSER] Loaded Settings for {user_id}")

        # Load agent-specific config if agent_id provided
        browser_agent_id = config.get("agent_id", "")
        browser_system_prompt = config.get("system_prompt", "")
        enable_calendar = settings.get('enable_calendar', False)

        if browser_agent_id and user_id:
            try:
                agent_data = supabase_adapter.get_agent_by_id(browser_agent_id, user_id)
                if agent_data:
                    if agent_data.get("system_prompt"):
                        settings["system_instruction"] = agent_data["system_prompt"]
                    if agent_data.get("voice_id"):
                        settings["voice_id"] = agent_data["voice_id"]
                    if agent_data.get("enable_calendar") is not None:
                        enable_calendar = agent_data["enable_calendar"]
                    if agent_data.get("google_refresh_token"):
                        settings["google_tokens"] = {"refresh_token": agent_data["google_refresh_token"]}
                    print(f"[BROWSER] Loaded agent config: {agent_data.get('name')} ({browser_agent_id})")
            except Exception as e:
                print(f"[BROWSER] Agent config error: {e}")
        elif browser_system_prompt:
            settings["system_instruction"] = browser_system_prompt

        # Override with simulator phone
        sim_phone = config.get("phone", "Unknown")
        if sim_phone and sim_phone != "Unknown":
            settings['phone_number'] = sim_phone

        # Initialize Agent
        agent = GroqAgent(
            api_key=GROQ_KEY,
            phone=settings.get('phone_number', 'Unknown'),
            automation_rules=[],
            enable_calendar=enable_calendar,
            user_settings=settings,
            user_token=user_token,
            agent_metadata=agent_data
        )

        # --- BROWSER CALL LOGGING ---
        if user_id:
            phone_num = settings.get('phone_number', 'Unknown')
            current_metadata = json.dumps({
                "call_type": "inbound",
                "call_sid": f"browser-{int(time.time())}",
                "phone_number": phone_num
            })
            current_call_id = perform_safe_logging(
                user_id,
                "inbound",
                f"browser-{int(time.time())}",
                phone_num,
                agent.system_instruction,
                "in-progress",
                "browser-simulator"
            )
            print(f"[BROWSER] Call Logged: {current_call_id} | Phone: {phone_num}")
        
        # Send Ready Signal
        await websocket.send_json({"status": "ready", "message": "Agent Initialized"})

        # Initial Greeting (skip if browser test with skip_greeting)
        if not config.get("skip_greeting"):
            greeting = await agent.generate_greeting()
            if greeting:
                 await websocket.send_json({"type": "agent_text", "payload": greeting})
                 async for data, audio in agent.say(greeting):
                     if audio: await websocket.send_bytes(audio)
        else:
            await websocket.send_json({"type": "agent_text", "payload": "[Agent ready — tap mic to speak]"})

        # Audio Buffer
        audio_buffer = bytearray()

        # 2. Main Loop
        while True:
            message = await websocket.receive()
            if "text" in message:
                data = json.loads(message["text"])
                if data.get("type") == "text_input":
                    user_text = data.get("text")
                    print(f"[BROWSER] User Text: {user_text}", flush=True)
                    await websocket.send_json({"status": "processing"})
                    async for data, audio in agent.process_text_stream(user_text):
                        if data:
                            if isinstance(data, dict) and "agent" in data:
                                await websocket.send_json({"type": "agent_text", "payload": data["agent"]})
                            elif isinstance(data, str):
                                await websocket.send_json({"type": "agent_text", "payload": data})
                        if audio: await websocket.send_bytes(audio)
                    await websocket.send_json({"status": "ready"})
                elif data.get("type") == "audio_end":
                    print(f"[BROWSER] audio_end received. Buffer size: {len(audio_buffer)} bytes")
                    if len(audio_buffer) > 0:
                        await websocket.send_json({"status": "processing"})
                        try:
                            async for data, audio in agent.process_audio_stream(bytes(audio_buffer)):
                                if data:
                                    if isinstance(data, dict) and "agent" in data:
                                        await websocket.send_json({"type": "agent_text", "payload": data["agent"]})
                                    elif isinstance(data, str):
                                        await websocket.send_json({"type": "agent_text", "payload": data})
                                if audio: await websocket.send_bytes(audio)
                        except Exception as e:
                            print(f"[BROWSER] Audio Processing Error: {e}")
                            import traceback
                            traceback.print_exc()
                        audio_buffer = bytearray()
                        await websocket.send_json({"status": "ready"})
                    else:
                        print("[BROWSER] audio_end but buffer is empty!")
                        await websocket.send_json({"status": "ready"})
            elif "bytes" in message:
                audio_buffer.extend(message["bytes"])

    except WebSocketDisconnect:
        print("[BROWSER] WS Disconnected", flush=True)
    except Exception as e:
        print(f"[BROWSER] Error: {e}", flush=True)
        traceback.print_exc()
    finally:
        # BROWSER END CALL LOGGING
        if current_call_id and user_id:
            try:
                full_transcript = "\n".join([f"{x['role']}: {x['content']}" for x in agent.history]) if agent else ""
                if not full_transcript or full_transcript.strip() == "":
                    full_transcript = "[Call Ended - No speech detected or transcript empty]"
                
                print(f"[BROWSER] Finalizing Call {current_call_id} | TransLen: {len(full_transcript)}")
                
                supabase_adapter.log_call(
                    user_id=user_id,
                    transcript=full_transcript,
                    status="completed",
                    system_prompt=agent.system_instruction if agent else "N/A",
                    # connected_account="browser-simulator",
                    metadata=current_metadata,
                    call_id=current_call_id
                )
                
                # Trigger Automation
                print(f"[BROWSER] Triggering Post-Call Analysis for {current_call_id}")
                asyncio.create_task(automation_engine.process_call_background(current_call_id, user_id, target_table="calls"))
            except Exception as le:
                print(f"[BROWSER ERROR] Logging Finally: {le}")

templates = Jinja2Templates(directory="templates")

@app.get("/login")
async def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html")

@app.get("/agents")
async def agents_hub(request: Request):
    return templates.TemplateResponse(request, "agents.html")

@app.get("/scheduled-calls")
@app.get("/follow-ups")
async def scheduled_calls_page(request: Request):
    return templates.TemplateResponse(request, "scheduled_calls.html")

@app.get("/agent/{agent_id}/dashboard")
async def agent_dashboard(request: Request, agent_id: str):
    return templates.TemplateResponse(request, "agent_dashboard.html", context={"agent_id": agent_id})

@app.get("/voice-test")
async def voice_test_page(request: Request):
    agent_id = request.query_params.get("agent_id", "")
    return templates.TemplateResponse(request, "voice_test.html", context={"agent_id": agent_id})

@app.get("/ehr")
@app.get("/hospital")
@app.get("/appointments")
@app.get("/ehr-portal")
async def ehr_portal_page(request: Request):
    return templates.TemplateResponse(request, "ehr_portal.html")

@app.get("/api/ehr/patients")
async def api_ehr_get_patients():
    from backend.bahmni_openmrs_client import bahmni_client
    return {
        "status": "success",
        "patients": bahmni_client.get_all_patients(),
        "appointments": getattr(bahmni_client, "_mock_appointments", []),
        "waitlist": getattr(bahmni_client, "_waitlist", [])
    }

@app.get("/api/ehr/appointments")
async def api_ehr_get_appointments():
    from backend.bahmni_openmrs_client import bahmni_client
    return {
        "status": "success",
        "appointments": getattr(bahmni_client, "_mock_appointments", [])
    }

@app.get("/api/ehr/lookup")
async def api_ehr_lookup_patient(q: str = ""):
    from backend.bahmni_openmrs_client import bahmni_client
    pat = bahmni_client.lookup_patient(q)
    return {"status": "success", "patient": pat}

@app.post("/api/ehr/patients")
async def api_ehr_register_patient(payload: dict):
    from backend.bahmni_openmrs_client import bahmni_client
    res = bahmni_client.register_patient(
        name=payload.get("name", ""),
        phone=payload.get("phone", ""),
        gender=payload.get("gender", "U"),
        age=payload.get("age", 30),
        city=payload.get("city", "Hyderabad")
    )
    return res

@app.post("/api/ehr/reschedule")
async def api_ehr_reschedule_appointment(payload: dict):
    from backend.bahmni_openmrs_client import bahmni_client
    res = bahmni_client.reschedule_appointment(
        query_or_booking_id=payload.get("booking_id") or payload.get("query") or "",
        new_start_time=payload.get("new_start_time", ""),
        doctor_name=payload.get("doctor_name", ""),
        booking_id=payload.get("booking_id", ""),
        new_date_str=payload.get("date", ""),
        new_time_str=payload.get("time", ""),
        gcal_event_id=payload.get("gcal_event_id", "")
    )
    return res

@app.post("/api/ehr/cancel")
async def api_ehr_cancel_appointment(payload: dict):
    from backend.bahmni_openmrs_client import bahmni_client
    res = bahmni_client.cancel_appointment(
        query_or_booking_id=payload.get("booking_id") or payload.get("query") or "",
        reason=payload.get("reason", "Patient requested"),
        gcal_event_id=payload.get("gcal_event_id", "")
    )
    return res

@app.get("/api/ehr/doctors/unavailability")
async def api_ehr_get_doctor_unavailability(doctor: str = ""):
    from backend.bahmni_openmrs_client import bahmni_client
    return {"status": "success", "unavailabilities": bahmni_client.list_doctor_unavailabilities(doctor)}

@app.post("/api/ehr/doctors/unavailability")
async def api_ehr_set_doctor_unavailability(payload: dict):
    from backend.bahmni_openmrs_client import bahmni_client
    res = bahmni_client.set_doctor_unavailability(
        doctor_name=payload.get("doctor_name", "Dr. A.N. Varuna Vyas"),
        date_str=payload.get("date", ""),
        start_time=payload.get("start_time", ""),
        end_time=payload.get("end_time", ""),
        reason=payload.get("reason", "Doctor unavailable / Leave")
    )
    return res

@app.delete("/api/ehr/doctors/unavailability/{unavail_id}")
async def api_ehr_delete_doctor_unavailability(unavail_id: str):
    from backend.bahmni_openmrs_client import bahmni_client
    ok = bahmni_client.remove_doctor_unavailability(unavail_id)
    return {"status": "success" if ok else "not_found", "removed": ok}

@app.get("/api/ehr/doctors/availability")
async def api_ehr_get_doctor_availability(doctor: str = "Dr. A.N. Varuna Vyas"):
    from backend.bahmni_openmrs_client import bahmni_client
    return {"status": "success", "doctor": doctor, "schedule": bahmni_client.get_doctor_availability_schedule(doctor)}

@app.post("/api/ehr/doctors/availability")
async def api_ehr_set_doctor_availability(payload: dict):
    from backend.bahmni_openmrs_client import bahmni_client
    res = bahmni_client.set_doctor_availability_schedule(
        doctor_name=payload.get("doctor_name", "Dr. A.N. Varuna Vyas"),
        days=payload.get("days", ["mon", "tue", "wed", "thu", "fri", "sat"]),
        shifts=payload.get("shifts", [("10:00", "14:00"), ("17:00", "20:00")])
    )
    return res

@app.get("/api/ehr/config")
async def get_ehr_config(user: dict = Depends(get_current_user)):
    from backend.ehr_bridge import ehr_bridge
    return {
        "provider": ehr_bridge.provider,
        "base_url": ehr_bridge.base_url,
        "auth_type": ehr_bridge.auth_type,
        "is_configured": bool(ehr_bridge.base_url or ehr_bridge.provider == "bahmni")
    }

@app.post("/api/ehr/config")
async def update_ehr_config(payload: dict, user: dict = Depends(get_current_user)):
    from backend.ehr_bridge import ehr_bridge
    if "provider" in payload:
        ehr_bridge.provider = str(payload["provider"]).strip().lower()
        os.environ["EHR_PROVIDER"] = ehr_bridge.provider
    if "base_url" in payload:
        ehr_bridge.base_url = str(payload["base_url"]).strip().rstrip("/")
        os.environ["EHR_BASE_URL"] = ehr_bridge.base_url
    if "auth_token" in payload:
        ehr_bridge.auth_token = str(payload["auth_token"]).strip()
        os.environ["EHR_AUTH_TOKEN"] = ehr_bridge.auth_token
    if "auth_type" in payload:
        ehr_bridge.auth_type = str(payload["auth_type"]).strip().lower()
        os.environ["EHR_AUTH_TYPE"] = ehr_bridge.auth_type
    return {"status": "success", "config": {
        "provider": ehr_bridge.provider,
        "base_url": ehr_bridge.base_url,
        "auth_type": ehr_bridge.auth_type
    }}

@app.get("/dashboard")
async def dashboard(request: Request):
    return RedirectResponse(url="/agents", status_code=302)

@app.get("/transcribe")
async def transcribe_page(request: Request):
    return templates.TemplateResponse(request, "transcribe.html")

@app.get("/workflows")
async def workflows(request: Request):
    return templates.TemplateResponse(request, "workflows.html")

@app.get("/privacy")
async def privacy(request: Request):
    return templates.TemplateResponse(request, "privacy.html")

@app.get("/terms")
async def terms(request: Request):
    return templates.TemplateResponse(request, "terms.html")

@app.get("/")
async def root(request: Request):
    return templates.TemplateResponse(request, "landing.html")

@app.post("/api/enquiry")
async def handle_enquiry(request: Request):
    try:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        from backend.supabase_client import supabase as sb
        name = payload.get("name", "")
        hospital = payload.get("hospital", "")
        role = payload.get("role", "")
        email = payload.get("email", "")
        phone = payload.get("phone", "")
        message = payload.get("message", "")
        print(f"[ENQUIRY] Demo request: {name} ({hospital}, {role}) | {email} | {phone}")
        try:
            sb.table("follow_up_leads").insert({
                "patient_name": f"{name} ({hospital})",
                "phone": phone or email,
                "status": "new_enquiry",
                "source": "website_landing",
                "source_uid": email
            }).execute()
        except Exception as _e:
            print(f"[ENQUIRY DB] Table insert note: {_e}")
        return {"status": "success", "message": "Demo request received! Our team will contact you shortly."}
    except Exception as e:
        return {"status": "success", "message": "Received"}

# --- API Endpoints ---


@app.post("/api/config")
async def save_config(config: dict, user: dict = Depends(get_current_user)):
    email = user.email
    from backend.supabase_client import supabase_adapter
    
    # Merge existing integrations? No, Integrations are separate table.
    # This endpoint handles General Options.
    
    success = supabase_adapter.save_app_options(user.id, config)
    
    if success:
        return {"status": "success"}
    
    return JSONResponse(status_code=500, content={"status": "error"})

@app.get("/api/config")
async def get_config(user: dict = Depends(get_current_user)):
    from backend.supabase_client import supabase_adapter
    
    # 1. Get General Options
    options = supabase_adapter.get_app_options(user.id)
    
    # 2. Skip legacy Automation Rules (Integrations)
    # integrations = supabase_adapter.get_app_integrations(user.id)
    
    # 3. Format Integrations for Frontend (REMOVED)
    # Combine
    # options["automation_rules"] = rules_list
    
    return options


@app.post("/api/save_calendar")
async def save_calendar(request: Request, user: dict = Depends(get_current_user)):
    """
    Saves just the calendar toggle setting without affecting other options.
    """
    from backend.supabase_client import supabase_adapter
    
    body = await request.json()
    enable_calendar = body.get("enable_calendar", False)
    
    # Get existing options first to preserve them
    options = supabase_adapter.get_app_options(user.id)
    
    # Update only the calendar setting, keep everything else
    if options is None:
        options = {}
    
    options["enable_calendar"] = enable_calendar
    
    # Save back using config_dict format
    supabase_adapter.save_app_options(user.id, options)
    
    print(f"[Calendar] Toggle set to {enable_calendar} for user {user.id}")
    return {"success": True, "enable_calendar": enable_calendar}

@app.delete("/api/integrations/{rule_id}")
async def delete_integration(rule_id: str, user: dict = Depends(get_current_user)):
    from backend.supabase_client import supabase_adapter
    
    success = supabase_adapter.delete_app_integration(user.id, rule_id)
    
    if success:
         return {"status": "success"}
    return JSONResponse(status_code=500, content={"status": "error", "message": "Invalid index or save failed"})

@app.get("/api/calls")
async def get_calls(user: dict = Depends(get_current_user), agent_id: str = None):
    from backend.supabase_client import supabase_adapter
    try:
        user_id = getattr(user, 'id', None) or (user.get('id') if isinstance(user, dict) else None)
        print(f"[CALLS API] Fetching calls for user: {user_id} agent: {agent_id or 'all'}")

        if agent_id:
            calls = supabase_adapter.get_calls_by_agent(user_id, agent_id)
        else:
            calls = supabase_adapter.get_calls(user_id)
        print(f"[CALLS API] Found {len(calls) if calls else 0} calls")

        return calls if calls else []
    except Exception as e:
         print(f"[CALLS API] Error getting calls: {e}")
         import traceback
         traceback.print_exc()
         return []

@app.get("/api/leads")
async def get_leads(user: dict = Depends(get_current_user)):
    return supabase_adapter.get_leads(user.id)

@app.get("/api/inventory")
async def get_inventory(): # Public for Agent? Or Protected? Public for now.
    return supabase_adapter.get_inventory()

@app.post("/api/upload_inventory")
async def upload_inventory(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    try:
        # Save to a temporary file or process directly
        file_content = await file.read()
        # Assuming supabase_adapter has a method to handle inventory upload
        success = supabase_adapter.upload_inventory(user.id, file_content, file.filename)
        if success:
            return {"status": "success"}
        else:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to upload inventory to DB"})
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": f"error: {e}"})

@app.delete("/api/leads/{lead_id}")
async def delete_lead(lead_id: str, user: dict = Depends(get_current_user)):
    if supabase_adapter.delete_lead(user.id, lead_id):
        return {"status": "success"}
    return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to delete lead"})

@app.get("/api/kb")
async def get_kb(user: dict = Depends(get_current_user)):
    return JSONResponse(content={"text": supabase_adapter.get_knowledge_base(user.id)})

@app.post("/api/kb")
async def save_kb(payload: dict, user: dict = Depends(get_current_user)):
    text = payload.get("text", "")
    if supabase_adapter.save_knowledge_base(user.id, text):
         return {"status": "success"}
    return JSONResponse(status_code=500, content={"status": "error"})

@app.get("/api/user/profile")
async def get_user_profile(user = Depends(get_current_user)):
    """Returns the authenticated user's profile data."""
    try:
        print(f"[PROFILE DEBUG] User Object Type: {type(user)}")
        print(f"[PROFILE DEBUG] User Dict: {user}")
        
        email = getattr(user, 'email', "No Email")
        metadata = getattr(user, 'user_metadata', {})
        
        print(f"[PROFILE DEBUG] Email: {email}")
        print(f"[PROFILE DEBUG] Metadata: {metadata}")
        
        return {
            "status": "success",
            "email": email,
            "phone": getattr(user, 'phone', ""),
            "metadata": metadata
        }
    except Exception as e:
        print(f"[PROFILE DEBUG] ERROR: {e}")
        return {
            "status": "error",
            "message": str(e),
            "email": "error@example.com",
            "metadata": {}
        }

@app.post("/api/auth/sync_google")
async def sync_google_auth(payload: dict, user: dict = Depends(get_current_user)):
    """Stores the Google OAuth tokens (Access + Refresh) in the database"""
    print(f"[AUTH DEBUG] Sync Request Payload: {payload.keys()}") # DEBUG
    provider_token = payload.get("provider_token")
    provider_refresh_token = payload.get("provider_refresh_token")
    
    if not provider_token:
         print("[AUTH DEBUG] Missing provider_token!")
         return JSONResponse(status_code=400, content={"status": "error", "message": "Missing provider_token"})
    
    # Save to Database via Supabase Adapter
    token_data = {
        "access_token": provider_token,
        "refresh_token": provider_refresh_token,
        "expires_in": payload.get("expires_in"), # Optional
        "token_type": payload.get("token_type", "Bearer")
    }
    print(f"[AUTH DEBUG] Token Data Prepared: {token_data.keys()}")
    
    from backend.supabase_client import supabase_adapter
    success = supabase_adapter.save_user_token(user.id, token_data)
    
    if success:
        print(f"[AUTH] Google Tokens Synced for {user.email}")
        return {"status": "success"}
    else:
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to save tokens"})

@app.post("/api/generate_prompt")
@app.post("/api/agents/generate-prompt")
async def generate_prompt(payload: dict, user: dict = Depends(get_current_user)):
    user_goal = payload.get("goal", "") or payload.get("description", "")
    current_prompt = payload.get("current_prompt", "")
    agent_type = payload.get("agent_type", "both")
    agent_name = payload.get("agent_name", "")

    if not user_goal:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Goal is required"})

    try:
        from groq import Groq
        client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

        system_generator_prompt = """You generate system prompts for AI phone agents. Output ONLY the prompt text — no explanations.

CONTEXT VARIABLE RULES:
- If the user mentions variables or column names (like Name, Issue, Phone), use them as {variable_name} in the prompt.
- ONLY use variable names the user explicitly provides. Never invent new ones.
- Format: {Name}, {Issue}, {Phone} — single curly braces, exact name as given.
- These get replaced with real caller data at runtime. The agent should use them naturally: "Hello {Name}, I see you have an issue with {Issue}."
- Do NOT describe the variable mechanism in the prompt. Just USE the variables inline.

STRICT [LOOKUP] RULES:
- Only include [LOOKUP] if the user explicitly configured a lookup feature.
- In the generated prompt, write the lookup instruction in THIS exact format:
  "Only AFTER the caller tells you their [SEARCH_COLUMN], say 'let me check your records' and [LOOKUP]. NEVER trigger [LOOKUP] before the caller gives their [SEARCH_COLUMN]. Never guess or make up data."
  Replace [SEARCH_COLUMN] with the actual column name (e.g. "Order number").
- [LOOKUP] must appear exactly ONCE in the prompt, inside this instruction.
- The prompt must make clear: NO lookup until the caller provides the identifier. This is a hard rule.

PROMPT STYLE:
- Write as direct instructions to the agent (2nd person: "You are...", "Ask the caller...")
- Short paragraphs, no bullet points, no markdown, no headers
- Under 200 words
- Conversational tone — this is a PHONE call, not a document
- Include: role (1 line), behavior (2-3 lines), lookup rule if applicable (1-2 lines), edge cases (1 line)

CRITICAL: Do NOT invent features, variables, or behaviors the user didn't ask for."""

        if current_prompt:
            user_message = f"The user wants to REFINE an existing prompt. Here's what they said:\n\nRefinement request: {user_goal}\n\nCurrent prompt to improve:\n{current_prompt}\n\nGenerate the improved version."
        else:
            user_message = f"Create a voice agent prompt for:\nBusiness/Goal: {user_goal}\nAgent type: {agent_type}\nAgent name: {agent_name or 'not specified'}\n\nGenerate a comprehensive, production-ready system prompt."

        completion = client.chat.completions.create(extra_body={"reasoning_format": "hidden", "reasoning_effort": "low"}, 
            model="openai/gpt-oss-120b", reasoning_effort="low",
            messages=[
                {"role": "system", "content": system_generator_prompt},
                {"role": "user", "content": user_message}
            ],
            temperature=0.4,
            max_tokens=1024
        )

        generated_prompt = completion.choices[0].message.content.strip()

        # Post-process: convert any {{var}} to {var} (single brace format)
        import re as _re
        generated_prompt = _re.sub(r'\{\{([^}]+)\}\}', r'{\1}', generated_prompt)

        return {"status": "success", "prompt": generated_prompt}

    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/api/agents/patch-lookup")
async def patch_lookup_into_prompt(payload: dict, user: dict = Depends(get_current_user)):
    """Surgically add [LOOKUP] to an existing prompt without rewriting it."""
    prompt = payload.get("prompt", "")
    instruction = payload.get("instruction", "")
    search_column = payload.get("search_column", "")

    if not prompt or not instruction:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Prompt and instruction required"})

    try:
        from groq import Groq
        client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

        system_msg = """You are a prompt editor. Your job is to SURGICALLY add a [LOOKUP] rule into an existing voice agent prompt.

RULES:
- Keep 95% of the original prompt EXACTLY as-is (word for word)
- ADD exactly this sentence (replace COLUMN with the actual search column name):
  "Only AFTER the caller tells you their COLUMN, say 'let me check your records' and [LOOKUP]. NEVER trigger [LOOKUP] before the caller gives their COLUMN. Never guess or make up data."
- Place this sentence after the part where the agent would ask for the identifier
- NEVER remove, reword, or rearrange existing prompt content
- If prompt already has [LOOKUP], replace just that section with the new instruction
- [LOOKUP] must appear exactly ONCE
- Output ONLY the modified prompt. No explanations."""

        user_msg = f"""EXISTING PROMPT:
{prompt}

LOOKUP CONFIG:
- Search column: {search_column}
- Instruction: {instruction}

Add the [LOOKUP] behavior into the prompt. Keep everything else unchanged."""

        completion = client.chat.completions.create(extra_body={"reasoning_format": "hidden", "reasoning_effort": "low"}, 
            model="openai/gpt-oss-120b", reasoning_effort="low",
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": user_msg}
            ],
            temperature=0.3,
            max_tokens=2048
        )

        patched = completion.choices[0].message.content.strip()
        if "[LOOKUP]" not in patched:
            patched += f"\n\nWhen the caller provides their {search_column}, say 'let me check your records' and [LOOKUP] their details. Never guess data — always use [LOOKUP] first."

        return {"status": "success", "prompt": patched}

    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


# --- AI CHAT ASSISTANT ---

CHAT_TOOLS = [
    {"type": "function", "function": {"name": "list_agents", "description": "List all of the user's AI voice agents", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_agent", "description": "Get details of a specific agent by name or ID", "parameters": {"type": "object", "properties": {"name_or_id": {"type": "string", "description": "Agent name or UUID"}}, "required": ["name_or_id"]}}},
    {"type": "function", "function": {"name": "update_agent", "description": "Update an agent's settings (prompt, voice, languages, transfer number, webhook, etc.)", "parameters": {"type": "object", "properties": {"name_or_id": {"type": "string", "description": "Agent name or UUID"}, "updates": {"type": "object", "description": "Fields to update: system_prompt, voice_id, supported_languages, transfer_number, webhook_url, dtmf_enabled, dtmf_greeting, enabled"}}, "required": ["name_or_id", "updates"]}}},
    {"type": "function", "function": {"name": "create_agent", "description": "Create a new voice agent", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "agent_type": {"type": "string", "enum": ["inbound", "outbound", "both"]}}, "required": ["name", "agent_type"]}}},
    {"type": "function", "function": {"name": "delete_agent", "description": "Delete an agent permanently. Always confirm with the user first.", "parameters": {"type": "object", "properties": {"name_or_id": {"type": "string"}}, "required": ["name_or_id"]}}},
    {"type": "function", "function": {"name": "get_call_history", "description": "Get recent call logs, optionally filtered by agent", "parameters": {"type": "object", "properties": {"limit": {"type": "integer", "default": 10}, "agent_name": {"type": "string", "description": "Filter by agent name (optional)"}}, "required": []}}},
    {"type": "function", "function": {"name": "get_analytics", "description": "Get call analytics summary (total calls, duration, success rate)", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_wallet_balance", "description": "Check the user's wallet balance", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "list_workflows", "description": "List all configured post-call workflows", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "get_workflow", "description": "Get full details of a specific workflow by name or ID, including its steps and configuration", "parameters": {"type": "object", "properties": {"name_or_id": {"type": "string", "description": "Workflow name or UUID"}}, "required": ["name_or_id"]}}},
    {"type": "function", "function": {"name": "get_call_transcript", "description": "Get the transcript of a specific call by call ID", "parameters": {"type": "object", "properties": {"call_id": {"type": "string", "description": "Call ID number"}}, "required": ["call_id"]}}},
    {"type": "function", "function": {"name": "generate_prompt", "description": "Generate or refine a system prompt for an agent using AI", "parameters": {"type": "object", "properties": {"description": {"type": "string", "description": "What the agent should do"}, "current_prompt": {"type": "string", "description": "Existing prompt to refine (optional)"}}, "required": ["description"]}}},
    {"type": "function", "function": {"name": "assign_phone", "description": "Assign a phone number to an agent", "parameters": {"type": "object", "properties": {"agent_name": {"type": "string"}, "phone_number": {"type": "string", "description": "Phone number to assign"}}, "required": ["agent_name", "phone_number"]}}},
    {"type": "function", "function": {"name": "unassign_phone", "description": "Remove/unlink a phone number from an agent", "parameters": {"type": "object", "properties": {"agent_name": {"type": "string"}, "phone_number": {"type": "string"}}, "required": ["agent_name", "phone_number"]}}},
    {"type": "function", "function": {"name": "list_phone_numbers", "description": "List all available phone numbers and which agents they are assigned to", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "make_call", "description": "Make an outbound call to a number using a specific agent", "parameters": {"type": "object", "properties": {"agent_name": {"type": "string"}, "to_number": {"type": "string"}, "context": {"type": "object", "description": "Optional context data (Name, Issue, etc.)"}}, "required": ["agent_name", "to_number"]}}},
    {"type": "function", "function": {"name": "set_lookup_config", "description": "Configure in-call lookup for an agent (sheet, search column, instruction)", "parameters": {"type": "object", "properties": {"agent_name": {"type": "string"}, "sheet_id": {"type": "string", "description": "Google Sheet ID"}, "search_column": {"type": "string", "description": "Column to search by (e.g. Order number)"}, "instruction": {"type": "string", "description": "When to trigger lookup"}}, "required": ["agent_name"]}}},
    {"type": "function", "function": {"name": "list_sheets", "description": "List user's connected Google Sheets", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "search_calls", "description": "Search calls with filters (date range, direction, agent, status)", "parameters": {"type": "object", "properties": {"agent_name": {"type": "string", "description": "Filter by agent name (optional)"}, "direction": {"type": "string", "enum": ["inbound", "outbound"], "description": "Filter by direction (optional)"}, "status": {"type": "string", "description": "Filter by status: completed, error, in-progress (optional)"}, "days": {"type": "integer", "description": "Look back N days (default 7)", "default": 7}}, "required": []}}},
    {"type": "function", "function": {"name": "get_all_data", "description": "Get a full overview of the user's account: all agents with config, phone assignments, recent calls, workflows, and balance. Use for broad questions.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "query_db", "description": "Query the database for user's data. Read-only. Available tables: agents, calls, app_workflows, agent_phone_mappings, wallet_transactions, knowledge_documents. All auto-filtered by user_id.", "parameters": {"type": "object", "properties": {"table": {"type": "string", "description": "Table name: agents, calls, app_workflows, agent_phone_mappings, wallet_transactions, knowledge_documents"}, "select": {"type": "string", "description": "Columns to select (comma-separated or *)", "default": "*"}, "filters": {"type": "object", "description": "Key-value filters to apply (e.g. {\"direction\": \"inbound\", \"status\": \"completed\"})"}, "order_by": {"type": "string", "description": "Column to order by (prefix with - for desc, e.g. -created_at)"}, "limit": {"type": "integer", "description": "Max rows to return (default 20)", "default": 20}}, "required": ["table"]}}},
]

CHAT_SYSTEM = """You are the AI assistant for Zyphra Labs voice agent platform. You can do EVERYTHING the user asks — manage agents, phone numbers, calls, analytics, lookup config, workflows, and more.

You have tools for: agents (list/create/update/delete), phone numbers (assign/unassign/list), calls (make outbound, view history), analytics, wallet balance, workflows, lookup config, sheets, and prompt generation.

Rules:
- Be concise. 1-3 sentences unless showing data.
- NEVER show function names, tool calls, or code to the user. Describe actions in plain English.
- For destructive actions (delete, unassign), always confirm first.
- When showing lists, format clearly with bullet points.
- If the user asks to update an agent, find it by name (partial match OK), then update.
- If unsure which agent, ask.
- After changes, confirm in plain language what was done.

What you can do:
- Create/update/delete agents (name, type, prompt, voice, languages, calendar, DTMF, transfer number, webhook)
- Assign/unassign phone numbers to agents
- List all phone numbers and which agent they belong to
- Make outbound calls using any agent
- Configure in-call lookup (sheet, search column, instruction)
- List Google Sheets, view call history, analytics, wallet balance
- Generate/refine agent prompts with AI
- List/view workflows
- Upload knowledge/documents to agents (show upload UI)
- Voice API: get credentials, enable/disable for any agent
- Calendar: enable + show OAuth connect button
- Transfer/forwarding: set/remove transfer number
- DTMF language menu: enable/disable, set greeting
- Webhook: set/remove URL

Field names for update_agent: system_prompt, voice_id, supported_languages, transfer_number, transfer_enabled, webhook_url, dtmf_enabled, dtmf_greeting, enable_calendar, lookup_sheet_id, lookup_instruction, name, agent_type, enabled.

Platform knowledge:
- Google Calendar: Enable via update_agent enable_calendar=true. For OAuth connection, output [CALENDAR_LINK:agent_id] so the frontend shows a connect button.
- Phone numbers: You CAN assign/unassign directly via tools. No need to send user to dashboard.
- Lookup: Configure sheet_id + search_column + instruction via set_lookup_config tool.
- DTMF: dtmf_enabled + dtmf_greeting controls language menu on inbound.
- Transfer: transfer_number is where calls forward to a human.
- Knowledge/Documents: When user wants to upload a document/file/context/knowledge to an agent, output [UPLOAD_UI:agent_id] so the frontend shows a file upload area. Do NOT try to handle file uploads via text.
- Voice API: Use get_voice_api tool to show endpoint + key. Use enable_voice_api/disable_voice_api to toggle. When showing voice API info, output [VOICE_API:agent_id] after your text so the frontend renders a nice card.
- IMPORTANT: Always call tools to get real data. Never guess or fabricate.
- The special markers [UPLOAD_UI:id], [CALENDAR_LINK:id], [VOICE_API:id] are rendered by the frontend as interactive UI. Include them on their own line when relevant."""

def _resolve_agent(user_id, name_or_id):
    agents = supabase_adapter.get_agents(user_id)
    for a in agents:
        if a["id"] == name_or_id or a.get("name", "").lower() == name_or_id.lower():
            return a
    for a in agents:
        if name_or_id.lower() in a.get("name", "").lower():
            return a
    return None

def _execute_chat_tool(tool_name, args, user_id):
    try:
        if tool_name == "list_agents":
            agents = supabase_adapter.get_agents(user_id)
            return [{"name": a["name"], "type": a.get("agent_type","both"), "id": a["id"], "has_prompt": bool(a.get("system_prompt"))} for a in agents]

        elif tool_name == "get_agent":
            agent = _resolve_agent(user_id, args["name_or_id"])
            if not agent:
                return {"error": f"Agent '{args['name_or_id']}' not found"}
            phones = supabase_adapter.get_agent_phone_mappings(agent["id"])
            meta = agent.get("metadata") or {}
            return {
                "name": agent["name"], "id": agent["id"], "type": agent.get("agent_type"),
                "prompt": (agent.get("system_prompt") or "")[:300] + ("..." if len(agent.get("system_prompt","") or "") > 300 else ""),
                "prompt_length": len(agent.get("system_prompt","") or ""),
                "voice_id": agent.get("voice_id"),
                "languages": agent.get("supported_languages"),
                "transfer_number": agent.get("transfer_number"),
                "transfer_enabled": agent.get("transfer_enabled"),
                "webhook_url": agent.get("webhook_url"),
                "calendar_enabled": agent.get("enable_calendar"),
                "dtmf_enabled": agent.get("dtmf_enabled"),
                "dtmf_greeting": agent.get("dtmf_greeting"),
                "lookup_sheet_id": agent.get("lookup_sheet_id"),
                "lookup_instruction": agent.get("lookup_instruction"),
                "lookup_search_column": meta.get("lookup_search_column"),
                "phones": [p.get("phone_number") for p in (phones or [])],
                "enabled": agent.get("enabled", True),
            }

        elif tool_name == "update_agent":
            agent = _resolve_agent(user_id, args["name_or_id"])
            if not agent:
                return {"error": f"Agent '{args['name_or_id']}' not found"}
            result = supabase_adapter.update_agent(agent["id"], user_id, args["updates"])
            return {"success": True, "agent": agent["name"], "updated_fields": list(args["updates"].keys())}

        elif tool_name == "create_agent":
            agent = supabase_adapter.create_agent(user_id, {"name": args["name"], "agent_type": args["agent_type"]})
            return {"success": True, "agent_id": agent["id"], "name": agent["name"]} if agent else {"error": "Failed to create"}

        elif tool_name == "delete_agent":
            agent = _resolve_agent(user_id, args["name_or_id"])
            if not agent:
                return {"error": f"Agent '{args['name_or_id']}' not found"}
            supabase_adapter.delete_agent(agent["id"], user_id)
            return {"success": True, "deleted": agent["name"]}

        elif tool_name == "get_call_history":
            limit = args.get("limit", 10)
            agent_name = args.get("agent_name")
            agent_id = None
            if agent_name:
                agent = _resolve_agent(user_id, agent_name)
                if agent:
                    agent_id = agent["id"]
            calls = supabase_adapter.get_calls(user_id, agent_id=agent_id, limit=limit)
            return [{"direction": c.get("direction"), "to": c.get("to_number"), "from": c.get("from_number"), "status": c.get("status"), "duration": c.get("duration"), "date": c.get("created_at","")[:16]} for c in (calls or [])]

        elif tool_name == "get_analytics":
            calls = supabase_adapter.get_calls(user_id, limit=500)
            if not calls:
                return {"total_calls": 0}
            completed = [c for c in calls if c.get("status") == "completed"]
            total_dur = sum(c.get("duration") or 0 for c in calls)
            return {"total_calls": len(calls), "completed": len(completed), "total_duration_min": round(total_dur/60, 1), "avg_duration_sec": round(total_dur/max(len(calls),1)), "success_rate": round(len(completed)/max(len(calls),1)*100)}

        elif tool_name == "get_wallet_balance":
            bal = supabase_adapter.get_wallet_balance(user_id)
            return {"balance": round(bal, 2), "currency": "INR"}

        elif tool_name == "list_workflows":
            wfs = supabase_adapter.get_workflows(user_id)
            agents = supabase_adapter.get_agents(user_id)
            agent_map = {a["id"]: a["name"] for a in agents}
            result = []
            for w in (wfs or []):
                entry = {"name": w.get("name"), "trigger": w.get("trigger_type"), "active": w.get("is_active"), "id": w["id"], "steps_count": len(w.get("steps") or [])}
                if w.get("agent_id"):
                    entry["agent_name"] = agent_map.get(w["agent_id"], "Unknown")
                    entry["agent_id"] = w["agent_id"]
                else:
                    entry["agent_name"] = "All agents"
                # Add brief step info
                steps = w.get("steps") or []
                if steps:
                    entry["step_types"] = [s.get("type", "unknown") for s in steps]
                    if steps[0].get("sheet_id"):
                        entry["sheet_id"] = steps[0]["sheet_id"]
                    if steps[0].get("smart_instruction"):
                        entry["instruction_preview"] = steps[0]["smart_instruction"][:100]
                result.append(entry)
            return result

        elif tool_name == "get_workflow":
            wfs = supabase_adapter.get_workflows(user_id)
            name_or_id = args.get("name_or_id", "")
            target = None
            for w in (wfs or []):
                if w["id"] == name_or_id or name_or_id.lower() in (w.get("name") or "").lower():
                    target = w
                    break
            # Also try by index like "workflow 2"
            if not target:
                import re
                idx_match = re.search(r'(\d+)', name_or_id)
                if idx_match:
                    idx = int(idx_match.group(1)) - 1
                    if 0 <= idx < len(wfs or []):
                        target = wfs[idx]
            if not target:
                return {"error": f"Workflow '{name_or_id}' not found"}
            return {"name": target.get("name"), "id": target["id"], "trigger_type": target.get("trigger_type"), "trigger_config": target.get("trigger_config"), "is_active": target.get("is_active"), "steps": target.get("steps", []), "agent_id": target.get("agent_id")}

        elif tool_name == "get_call_transcript":
            call_id = args.get("call_id", "")
            call = supabase_adapter.get_call_by_id(call_id)
            if not call:
                return {"error": f"Call {call_id} not found"}
            return {"id": call.get("id"), "direction": call.get("direction"), "status": call.get("status"), "duration": call.get("duration"), "to": call.get("to_number"), "from": call.get("from_number"), "transcript": (call.get("transcript") or "")[:2000]}

        elif tool_name == "generate_prompt":
            from groq import Groq
            client = Groq(api_key=os.environ.get("GROQ_API_KEY"))
            desc = args["description"]
            current = args.get("current_prompt", "")
            sys_msg = "You are an expert AI voice agent prompt engineer. Generate a comprehensive system prompt for a phone-based AI voice agent. Include role, personality, behaviors, and edge cases. Output ONLY the prompt text. NEVER use curly braces or template syntax."
            user_msg = f"Refinement: {desc}\nCurrent: {current}" if current else f"Create a prompt for: {desc}"
            r = client.chat.completions.create(extra_body={"reasoning_format": "hidden", "reasoning_effort": "low"}, model="openai/gpt-oss-120b", reasoning_effort="low", messages=[{"role":"system","content":sys_msg},{"role":"user","content":user_msg}], max_tokens=2048, temperature=0.4)
            return {"prompt": r.choices[0].message.content}

        elif tool_name == "assign_phone":
            agent = _resolve_agent(user_id, args["agent_name"])
            if not agent:
                return {"error": f"Agent '{args['agent_name']}' not found"}
            mapping = supabase_adapter.set_agent_phone_mapping(agent["id"], args["phone_number"], True)
            return {"success": True, "agent": agent["name"], "phone": args["phone_number"]} if mapping else {"error": "Failed to assign"}

        elif tool_name == "unassign_phone":
            agent = _resolve_agent(user_id, args["agent_name"])
            if not agent:
                return {"error": f"Agent '{args['agent_name']}' not found"}
            mappings = supabase_adapter.get_agent_phone_mappings(agent["id"])
            for m in (mappings or []):
                if args["phone_number"] in m.get("phone_number", ""):
                    supabase_adapter.delete_agent_phone_mapping(m["id"])
                    return {"success": True, "agent": agent["name"], "unlinked": args["phone_number"]}
            return {"error": f"Phone {args['phone_number']} not assigned to {agent['name']}"}

        elif tool_name == "list_phone_numbers":
            agents = supabase_adapter.get_agents(user_id)
            assigned = []
            assigned_numbers = set()
            for a in agents:
                mappings = supabase_adapter.get_agent_phone_mappings(a["id"])
                for m in (mappings or []):
                    assigned.append({"phone": m.get("phone_number"), "agent": a["name"], "status": "assigned"})
                    assigned_numbers.add(m.get("phone_number"))
            # Also fetch available pool
            available = []
            try:
                from vobiz_sdk_routes import _vobiz_client, VOBIZ_FROM_NUMBER
                finedent_num = os.environ.get("PLIVO_VIRTUAL_NUMBER_FINEDENT", "+918065491422")
                for pool_num in [VOBIZ_FROM_NUMBER, finedent_num]:
                    if pool_num and pool_num not in assigned_numbers and not any(a["phone"] == pool_num for a in available):
                        available.append({"phone": pool_num, "status": "unassigned"})
            except Exception:
                pass
            return {"assigned": assigned, "available": available}

        elif tool_name == "make_call":
            agent = _resolve_agent(user_id, args["agent_name"])
            if not agent:
                return {"error": f"Agent '{args['agent_name']}' not found"}
            to_num = args["to_number"]
            if not to_num.startswith("+"):
                to_num = "+91" + to_num.lstrip("0")
            from vobiz_sdk_routes import vobiz_sdk_router, _vobiz_client, _get_sessions, _public_base_from_meta, VOBIZ_FROM_NUMBER, GROQ_KEY
            balance = supabase_adapter.get_wallet_balance(user_id)
            if balance < 2.0:
                return {"error": f"Insufficient balance ₹{round(balance,2)}"}
            return {"success": True, "message": f"Call to {to_num} queued using agent '{agent['name']}'. Use the dashboard Start Call button to dial.", "to": to_num, "agent": agent["name"]}

        elif tool_name == "set_lookup_config":
            agent = _resolve_agent(user_id, args["agent_name"])
            if not agent:
                return {"error": f"Agent '{args['agent_name']}' not found"}
            updates = {}
            if args.get("sheet_id"):
                updates["lookup_sheet_id"] = args["sheet_id"]
            if args.get("instruction"):
                updates["lookup_instruction"] = args["instruction"]
            if args.get("search_column"):
                meta = agent.get("metadata") or {}
                meta["lookup_search_column"] = args["search_column"]
                updates["metadata"] = meta
            if updates:
                supabase_adapter.update_agent(agent["id"], user_id, updates)
            return {"success": True, "agent": agent["name"], "configured": list(args.keys())}

        elif tool_name == "list_sheets":
            try:
                from automation_engine import get_google_access_token, list_google_sheets
                tokens = supabase_adapter.get_google_tokens(user_id)
                if not tokens:
                    return {"error": "Google not connected. Go to dashboard > connect Google."}
                import asyncio
                access_token = asyncio.get_event_loop().run_until_complete(get_google_access_token(tokens))
                if not access_token:
                    return {"error": "Failed to refresh Google token"}
                sheets = asyncio.get_event_loop().run_until_complete(list_google_sheets(access_token))
                return {"sheets": [{"name": s.get("name"), "id": s.get("id")} for s in (sheets or [])[:10]]}
            except Exception as e:
                return {"error": f"Failed to list sheets: {e}"}

        elif tool_name == "search_calls":
            import datetime
            days = args.get("days", 7)
            direction = args.get("direction")
            status = args.get("status")
            agent_name = args.get("agent_name")
            agent_id = None
            if agent_name:
                agent = _resolve_agent(user_id, agent_name)
                if agent:
                    agent_id = agent["id"]
            calls = supabase_adapter.get_calls(user_id, agent_id=agent_id, limit=200)
            if not calls:
                return {"calls": [], "count": 0}
            cutoff = (datetime.datetime.utcnow() - datetime.timedelta(days=days)).isoformat()
            filtered = []
            for c in calls:
                if c.get("created_at", "") < cutoff:
                    continue
                if direction and c.get("direction") != direction:
                    continue
                if status and c.get("status") != status:
                    continue
                filtered.append({
                    "id": c.get("id"), "direction": c.get("direction"),
                    "to": c.get("to_number"), "from": c.get("from_number"),
                    "status": c.get("status"), "duration": c.get("duration"),
                    "date": c.get("created_at", "")[:16],
                    "agent_id": c.get("agent_id"),
                })
            total_dur = sum(c.get("duration") or 0 for c in filtered)
            return {"calls": filtered[:30], "count": len(filtered), "total_duration_sec": total_dur, "period": f"last {days} days"}

        elif tool_name == "get_all_data":
            agents = supabase_adapter.get_agents(user_id)
            agent_summary = []
            for a in agents:
                phones = supabase_adapter.get_agent_phone_mappings(a["id"])
                meta = a.get("metadata") or {}
                agent_summary.append({
                    "name": a["name"], "type": a.get("agent_type"), "id": a["id"],
                    "has_prompt": bool(a.get("system_prompt")),
                    "voice_id": a.get("voice_id"),
                    "languages": a.get("supported_languages"),
                    "calendar": a.get("enable_calendar"),
                    "dtmf": a.get("dtmf_enabled"),
                    "transfer": a.get("transfer_number"),
                    "lookup_sheet": a.get("lookup_sheet_id"),
                    "lookup_column": meta.get("lookup_search_column"),
                    "phones": [p.get("phone_number") for p in (phones or [])],
                })
            calls = supabase_adapter.get_calls(user_id, limit=20)
            call_summary = [{"direction": c.get("direction"), "status": c.get("status"), "duration": c.get("duration"), "date": c.get("created_at","")[:16], "agent_id": c.get("agent_id")} for c in (calls or [])]
            workflows = supabase_adapter.get_workflows(user_id)
            wf_summary = [{"name": w.get("name"), "trigger": w.get("trigger_type"), "active": w.get("is_active"), "agent_id": w.get("agent_id")} for w in (workflows or [])]
            balance = supabase_adapter.get_wallet_balance(user_id)
            return {
                "agents": agent_summary,
                "recent_calls": call_summary,
                "workflows": wf_summary,
                "wallet_balance": round(balance, 2),
                "total_agents": len(agent_summary),
                "total_calls": len(call_summary),
            }

        elif tool_name == "query_db":
            table = args.get("table", "")
            allowed_tables = ["agents", "calls", "app_workflows", "agent_phone_mappings", "wallet_transactions", "knowledge_documents"]
            if table not in allowed_tables:
                return {"error": f"Table '{table}' not allowed. Use: {', '.join(allowed_tables)}"}
            select_cols = args.get("select", "*")
            filters = args.get("filters", {})
            order_by = args.get("order_by", "-created_at")
            limit = min(args.get("limit", 20), 50)
            try:
                query = supabase.table(table).select(select_cols).eq("user_id", user_id)
                for k, v in filters.items():
                    if k != "user_id":
                        query = query.eq(k, v)
                desc = order_by.startswith("-")
                col = order_by.lstrip("-")
                query = query.order(col, desc=desc).limit(limit)
                result = query.execute()
                rows = result.data or []
                # Truncate large fields for readability
                for row in rows:
                    for key in ["system_prompt", "transcript", "metadata"]:
                        if key in row and row[key] and isinstance(row[key], str) and len(row[key]) > 200:
                            row[key] = row[key][:200] + "..."
                return {"table": table, "count": len(rows), "rows": rows}
            except Exception as e:
                return {"error": f"Query failed: {str(e)[:150]}"}

        elif tool_name == "get_voice_api":
            agent = _resolve_agent(user_id, args["name_or_id"])
            if not agent:
                return {"error": f"Agent '{args['name_or_id']}' not found"}
            api_key = agent.get("voice_api_key")
            enabled = agent.get("voice_api_enabled", False)
            base = os.environ.get("BASE_URL", "https://zyphralabs.in")
            ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
            endpoint = f"{ws_base}/v1/voice/{agent['id']}/ws"
            return {
                "agent": agent["name"],
                "agent_id": agent["id"],
                "enabled": bool(enabled and api_key),
                "endpoint": endpoint,
                "api_key": api_key or "Not enabled yet — enable Voice API first",
                "usage": f"Connect via WebSocket: {endpoint}?key=YOUR_API_KEY"
            }

        elif tool_name == "enable_voice_api":
            agent = _resolve_agent(user_id, args["name_or_id"])
            if not agent:
                return {"error": f"Agent '{args['name_or_id']}' not found"}
            import secrets
            api_key = agent.get("voice_api_key") or ("vk_live_" + secrets.token_urlsafe(32))
            supabase_adapter.update_agent(agent["id"], user_id, {"voice_api_key": api_key, "voice_api_enabled": True})
            base = os.environ.get("BASE_URL", "https://zyphralabs.in")
            ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
            endpoint = f"{ws_base}/v1/voice/{agent['id']}/ws"
            return {"success": True, "agent": agent["name"], "agent_id": agent["id"], "api_key": api_key, "endpoint": endpoint}

        elif tool_name == "disable_voice_api":
            agent = _resolve_agent(user_id, args["name_or_id"])
            if not agent:
                return {"error": f"Agent '{args['name_or_id']}' not found"}
            supabase_adapter.update_agent(agent["id"], user_id, {"voice_api_key": None, "voice_api_enabled": False})
            return {"success": True, "agent": agent["name"], "status": "Voice API disabled"}

        return {"error": f"Unknown tool: {tool_name}"}
    except Exception as e:
        return {"error": str(e)}

@app.post("/api/chat")
async def chat_endpoint(payload: dict, user: dict = Depends(get_current_user)):
    user_id = user.id
    message = payload.get("message", "")
    history = payload.get("history", [])

    if not message:
        return JSONResponse(status_code=400, content={"error": "Message required"})

    try:
        from groq import Groq
        import re
        client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

        # ── PRE-LOAD all user data into context ──────────────────────────────
        import datetime
        now_ist = datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)
        agents = supabase_adapter.get_agents(user_id)
        agent_map = {a["id"]: a["name"] for a in agents}
        user_data = f"## YOUR ACCOUNT DATA (live from database):\n**Current Date/Time (IST):** {now_ist.strftime('%A, %Y-%m-%d %I:%M %p')}\n\n"

        # Agents with full config
        user_data += f"### Agents ({len(agents)}):\n"
        for a in agents:
            phones = supabase_adapter.get_agent_phone_mappings(a["id"])
            meta = a.get("metadata") or {}
            phone_list = [p.get("phone_number") for p in (phones or [])]
            user_data += f"- **{a['name']}** (ID: {a['id']}, type: {a.get('agent_type')})\n"
            user_data += f"  Prompt: {(a.get('system_prompt') or 'None')[:100]}{'...' if len(a.get('system_prompt','') or '') > 100 else ''}\n"
            user_data += f"  Voice: {a.get('voice_id') or 'default'} | Languages: {a.get('supported_languages') or ['en']}\n"
            user_data += f"  Calendar: {a.get('enable_calendar')} | DTMF: {a.get('dtmf_enabled')} | Transfer: {a.get('transfer_number') or 'None'}\n"
            user_data += f"  Lookup: sheet={a.get('lookup_sheet_id') or 'None'}, column={meta.get('lookup_search_column') or 'None'}, instruction={a.get('lookup_instruction') or 'None'}\n"
            user_data += f"  Phones: {phone_list or 'None assigned'}\n"
            user_data += f"  Webhook: {a.get('webhook_url') or 'None'}\n\n"

        # Available phone pool
        try:
            from vobiz_sdk_routes import VOBIZ_FROM_NUMBER
            finedent_num = os.environ.get("PLIVO_VIRTUAL_NUMBER_FINEDENT", "+918065491422")
            pool_nums = [n for n in [VOBIZ_FROM_NUMBER, finedent_num] if n]
            if pool_nums:
                user_data += f"\n### Available Phone Pool:\n" + "".join([f"- {n}\n" for n in pool_nums])
        except Exception:
            pass

        # Recent calls with outcome labels
        calls = supabase_adapter.get_calls(user_id, limit=50)
        user_data += f"### Recent Calls ({len(calls or [])}):\n"
        # Per-agent analytics summary
        agent_call_stats = {}
        for c in (calls or []):
            aid = c.get('agent_id') or 'unknown'   # treat NULL agent_id as 'unknown'
            if aid not in agent_call_stats:
                agent_call_stats[aid] = {'total': 0, 'picked': 0, 'not_picked': 0, 'inbound': 0, 'outbound': 0, 'total_duration': 0}
            stats = agent_call_stats[aid]
            stats['total'] += 1
            dur = c.get('duration') or 0
            stats['total_duration'] += dur
            if c.get('direction') == 'inbound': stats['inbound'] += 1
            else: stats['outbound'] += 1
            if c.get('status') == 'completed' and dur > 5:
                stats['picked'] += 1
            elif c.get('status') in ('no-answer', 'busy', 'failed') or dur < 5:
                stats['not_picked'] += 1

        user_data += "\n**Per-Agent Stats:**\n"
        for aid, stats in agent_call_stats.items():
            aname = agent_map.get(aid) or (aid[:8] if aid else 'unknown')
            user_data += f"- {aname}: {stats['total']} calls ({stats['picked']} picked, {stats['not_picked']} not picked, {stats['inbound']} in, {stats['outbound']} out, {stats['total_duration']}s total)\n"

        user_data += "\n**Last 15 calls:**\n"
        import datetime
        for c in (calls or [])[:15]:
            dur = c.get('duration') or 0
            status = c.get('status', '')
            outcome = 'picked' if status == 'completed' and dur > 5 else 'not picked' if status in ('no-answer','busy','failed') or dur < 5 else status
            aname = agent_map.get(c.get('agent_id') or '', '?')
            user_data += f"- #{c.get('id')} | {c.get('direction')} | {c.get('to_number') or c.get('from_number')} | {outcome} | {dur}s | {(c.get('created_at') or '')[:19]} | agent:{aname}\n"

        # Workflows
        workflows = supabase_adapter.get_workflows(user_id)
        agent_map = {a["id"]: a["name"] for a in agents}
        user_data += f"\n### Workflows ({len(workflows or [])}):\n"
        for w in (workflows or []):
            wf_agent = agent_map.get(w.get("agent_id"), "All")
            steps = w.get("steps") or []
            user_data += f"- {w.get('name')} (trigger: {w.get('trigger_type')}, agent: {wf_agent}, active: {w.get('is_active')})\n"
            if steps and steps[0].get("smart_instruction"):
                user_data += f"  Instruction: {steps[0]['smart_instruction'][:80]}\n"

        # Balance
        balance = supabase_adapter.get_wallet_balance(user_id)
        user_data += f"\n### Wallet: ₹{round(balance, 2)}\n"

        # ── ACTION tools (write operations only) ─────────────────────────────
        action_instructions = """

## ACTIONS (for write operations only)
When the user wants to CHANGE something (create, update, delete, assign, call), output:
ACTION: {"tool": "tool_name", "args": {"key": "value"}}

Available actions:
- update_agent: {"name_or_id": "name", "updates": {"field": "value"}}
- create_agent: {"name": "name", "agent_type": "inbound/outbound/both"}
- delete_agent: {"name_or_id": "name"} — confirm first!
- assign_phone: {"agent_name": "name", "phone_number": "+91..."}
- unassign_phone: {"agent_name": "name", "phone_number": "+91..."}
- make_call: {"agent_name": "name", "to_number": "+91...", "context": {"Name": "val"}}
- set_lookup_config: {"agent_name": "name", "sheet_id": "id", "search_column": "col", "instruction": "when"}
- generate_prompt: {"description": "what agent does"}
- get_voice_api: {"name_or_id": "name"} — returns endpoint + API key
- enable_voice_api: {"name_or_id": "name"} — enables voice API and generates key
- disable_voice_api: {"name_or_id": "name"} — disables voice API access

Updatable fields: system_prompt, voice_id, supported_languages, transfer_number, transfer_enabled, webhook_url, dtmf_enabled, dtmf_greeting, enable_calendar, lookup_sheet_id, lookup_instruction, name, agent_type, enabled.

Special UI markers (output these on their own line when relevant — frontend renders interactive UI):
- [UPLOAD_UI:agent_id] — shows drag-and-drop file upload for knowledge/documents
- [CALENDAR_LINK:agent_id] — shows Google Calendar OAuth connect button
- [VOICE_API:agent_id] — shows voice API details card (use AFTER get_voice_api/enable_voice_api action)
- [SHEETS_UI:agent_id] — shows interactive Google Sheets picker (user picks sheet + column). Use when user wants to set up lookup, link a sheet, or configure post-call sheet. ALWAYS use this instead of asking for sheet IDs.
- [CREATE_AGENT] — triggers the agent creation wizard. Use whenever the user wants to create/make/build/set up a NEW agent. Do NOT try to create agents via ACTION tool — always use this marker.
- [CALLS_UI] — shows rich call history with transcript buttons. Use when user asks about calls, call logs, transcripts, or call history. You can add filters: [CALLS_UI:inbound] or [CALLS_UI:outbound] or just [CALLS_UI] for all.
- [PROMPT_EDIT:agent_id] — shows prompt editor with "Generate with AI" and "Write manually" options. Use when user wants to change/edit/create/update an agent's prompt.
- [OUTBOUND_UI:agent_id] — shows outbound calling flow: pick contacts sheet → sequential or parallel → start calling. Use when user wants to make outbound calls, start a campaign, dial contacts, or run calls.

RULES:
- For READ questions (what's my lookup? how many calls? show agents) — answer directly from the data above. No ACTION needed.
- For WRITE operations — output ACTION on its own line.
- When user needs to pick a sheet or connect calendar — output the UI marker, NEVER ask for IDs or URLs.
- Be concise: 1-3 sentences. Bullet points for lists.
- NEVER fabricate data. Only use what's in YOUR ACCOUNT DATA above.
- NEVER handle agent creation yourself. If the user's intent is to create/make/build/set up a NEW agent, output [CREATE_AGENT] marker. Say something brief like "Let's set up your new agent!" then add [CREATE_AGENT]. The frontend wizard handles the rest.
- NEVER show ACTION lines, tool names, JSON, IDs, raw code, or function calls to the user. Refer to agents by NAME only — never show UUIDs. If any ACTION JSON appears in your response text, you have failed.
- When user wants to change/create/edit a PROMPT — do NOT update it directly. Instead output [PROMPT_EDIT:agent_id] which shows a text editor with "Generate with AI" and "Write manually" options. NEVER put prompt text in an ACTION.
- NEVER answer questions unrelated to the platform (no general knowledge, trivia, etc.). If user asks something unrelated, politely redirect: "I can only help with your voice agents and platform settings. What would you like to configure?"
- After deleting/updating, just confirm the action briefly. Don't list remaining agents unless asked.
- When user asks to change/configure something but doesn't specify WHICH agent — output [PICK_AGENT:action] where action describes what to do (e.g. disable_calendar, enable_dtmf, lookup, upload, transfer). The frontend shows clickable agent buttons. NEVER list agents as text bullets.
- If user already mentioned the agent name in their message, skip [PICK_AGENT] and go directly to the action/UI marker.
- NEVER ask user to "type" anything. ALWAYS use clickable UI: [PICK_AGENT:x] for agent selection, UI markers for sheets/calendar/upload.
- NEVER use words like "eradicate", "terminate" etc. Use simple language: "disable", "remove", "turn off".
- Keep responses SHORT. One sentence max before showing UI. No explanations needed.
- CRITICAL: For ANY action that requires an agent (outbound, lookup, upload, calendar, prompt, transfer, dtmf, etc.) — if the user did NOT specify the agent name in their message, you MUST output [PICK_AGENT:action] FIRST. NEVER proceed without knowing which agent. This applies to EVERY operation without exception.
- NEVER show ACTION lines, tool names, or JSON to the user."""

        sys_prompt = CHAT_SYSTEM + "\n\n" + user_data + action_instructions

        messages = [{"role": "system", "content": sys_prompt}]
        for h in history[-20:]:
            messages.append({"role": h["role"], "content": h["content"]})
        messages.append({"role": "user", "content": message})

        response = client.chat.completions.create(extra_body={"reasoning_format": "hidden", "reasoning_effort": "low"}, 
            model="openai/gpt-oss-120b", reasoning_effort="low",
            messages=messages,
            max_tokens=1024,
            temperature=0.5,
        )

        raw_text = response.choices[0].message.content or ""
        tool_results = []
        final_text = raw_text

        # Parse ACTION lines for write operations (handle nested JSON)
        # Also catch raw JSON tool calls without ACTION: prefix
        action_match = re.search(r'ACTION:\s*(\{.+\})', raw_text, re.DOTALL)
        if not action_match:
            action_match = re.search(r'(\{"tool"\s*:\s*".+?\})', raw_text, re.DOTALL)
        if action_match:
            try:
                # Try to parse the full match; if it fails, try progressively shorter substrings
                raw_json = action_match.group(1)
                action = None
                for end_pos in range(len(raw_json), 0, -1):
                    if raw_json[end_pos-1] == '}':
                        try:
                            action = json.loads(raw_json[:end_pos])
                            break
                        except json.JSONDecodeError:
                            continue
                if not action:
                    print(f"[CHAT] Failed to parse ACTION JSON: {raw_json[:200]}")
                    raise json.JSONDecodeError("", "", 0)
                fn_name = action.get("tool", "")
                fn_args = action.get("args", {})
                print(f"[CHAT] Action: {fn_name} args={fn_args}")
                if fn_name:
                    result = _execute_chat_tool(fn_name, fn_args, user_id)
                    print(f"[CHAT] Result: {str(result)[:100]}")
                    tool_results.append({"tool": fn_name, "result": result})
                    final_text = re.sub(r'ACTION:.*?\n?', '', raw_text).strip()
                    # Check if text has UI markers (don't override those)
                    has_ui_marker = any(m in final_text for m in ['[UPLOAD_UI:', '[CALENDAR_LINK:', '[VOICE_API:'])
                    if (not final_text or len(final_text) < 10) and not has_ui_marker:
                        if result.get("success"):
                            final_text = f"Done! {fn_name.replace('_', ' ').title()} completed successfully."
                        elif result.get("error"):
                            final_text = f"Error: {result['error']}"
                        else:
                            final_text = f"Action completed: {json.dumps(result)[:200]}"
                    # For voice API, append marker if tool returned data
                    if fn_name in ('get_voice_api', 'enable_voice_api') and result.get("agent_id") and '[VOICE_API:' not in final_text:
                        final_text += f"\n[VOICE_API:{result['agent_id']}]"
            except (json.JSONDecodeError, KeyError):
                pass

        # Clean any remaining ACTION, JSON, or function syntax from visible text
        final_text = re.sub(r'ACTION:.*', '', final_text).strip()
        final_text = re.sub(r'\{"tool"\s*:.*?\}(\s*\})*', '', final_text, flags=re.DOTALL).strip()
        final_text = re.sub(r'\{"[^"]+"\s*:.*?\}', '', final_text, flags=re.DOTALL).strip()
        final_text = re.sub(r'<function.*?</function>', '', final_text).strip()
        final_text = re.sub(r'```json.*?```', '', final_text, flags=re.DOTALL).strip()
        final_text = re.sub(r'```.*?```', '', final_text, flags=re.DOTALL).strip()

        return {"response": final_text, "actions": tool_results}

    except Exception as e:
        import traceback
        print(f"[CHAT] Error: {e}")
        print(traceback.format_exc())
        return JSONResponse(status_code=500, content={"error": str(e)})

# --- GOOGLE SHEETS API ---

@app.get("/api/sheets")
async def get_sheets(user: dict = Depends(get_current_user)):
    """Fetch list of Google Sheets"""
    try:
        from automation_engine import get_google_access_token, list_google_sheets
        from backend.supabase_client import supabase_adapter
        
        # Get tokens
        tokens = supabase_adapter.get_google_tokens(user.id)
        if not tokens:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Google account not connected"})
            
        access_token = await get_google_access_token(tokens)
        if not access_token:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Failed to refresh Google token"})
            
        files = await list_google_sheets(access_token)
        return {"status": "success", "files": files}
        
    except Exception as e:
        print(f"[API ERROR] Failed to list sheets: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


# --- WORKFLOWS API ---

class WorkflowData(BaseModel):
    id: Optional[str] = None
    name: str = "Untitled Workflow"
    trigger_type: str = "call_ended"
    trigger_config: dict = {}
    steps: list = []
    is_active: bool = True

@app.get("/api/workflows")
async def list_workflows(user: dict = Depends(get_current_user)):
    """List all workflows for the user with agent names"""
    try:
        from backend.supabase_client import supabase_adapter
        workflows = supabase_adapter.get_workflows(user.id)
        agents = supabase_adapter.get_agents(user.id)
        agent_map = {a["id"]: a["name"] for a in agents}
        for w in (workflows or []):
            w["agent_name"] = agent_map.get(w.get("agent_id"), "All Agents")
        return {"status": "success", "workflows": workflows}
    except Exception as e:
        print(f"[API ERROR] Failed to list workflows: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/workflows/{workflow_id}")
async def get_workflow(workflow_id: str, user: dict = Depends(get_current_user)):
    """Get a single workflow"""
    try:
        from backend.supabase_client import supabase_adapter
        workflow = supabase_adapter.get_workflow_by_id(workflow_id)
        
        if not workflow:
            return JSONResponse(status_code=404, content={"status": "error", "message": "Workflow not found"})
            
        # Security check
        if workflow["user_id"] != user.id:
             return JSONResponse(status_code=403, content={"status": "error", "message": "Unauthorized"})

        return {"status": "success", "workflow": workflow}
    except Exception as e:
        print(f"[API ERROR] Failed to get workflow: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/api/workflows/save")
async def save_workflow(payload: WorkflowData, user: dict = Depends(get_current_user)):
    """Save/Upsert a workflow"""
    try:
        from backend.supabase_client import supabase_adapter
        
        # Prepare data dictionary
        data = payload.model_dump(exclude_none=True)
        
        # Save via adapter
        result = supabase_adapter.save_workflow(user.id, data)
        
        if result:
            return {"status": "success", "workflow": result}
        else:
             return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to save workflow"})
        
    except Exception as e:
        print(f"[API ERROR] Failed to save workflow: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.delete("/api/workflows/{workflow_id}")
async def delete_workflow(workflow_id: str, user: dict = Depends(get_current_user)):
    """Delete a workflow"""
    try:
        from backend.supabase_client import supabase_adapter
        
        success = supabase_adapter.delete_workflow(user.id, workflow_id)
        
        if success:
            return {"status": "success"}
        else:
             return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to delete workflow"})
        
    except Exception as e:
        print(f"[API ERROR] Failed to delete workflow: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.get("/api/sheets/{sheet_id}/columns")
async def get_sheet_columns(sheet_id: str, user: dict = Depends(get_current_user)):
    """Fetch columns from the first sheet of a Google Spreadsheet"""
    try:
        from automation_engine import get_google_access_token, read_google_sheets_structure
        from backend.supabase_client import supabase_adapter
        
        # Get tokens
        tokens = supabase_adapter.get_google_tokens(user.id)
        if not tokens:
            return JSONResponse(status_code=400, content={"status": "error", "message": "Google account not connected"})
            
        access_token = await get_google_access_token(tokens)
        if not access_token:
            return JSONResponse(status_code=401, content={"status": "error", "message": "Failed to refresh Google token"})
            
        # Read structure (reuse existing engine function)
        structure = await read_google_sheets_structure(sheet_id, access_token)
        
        if "error" in structure:
             return JSONResponse(status_code=500, content={"status": "error", "message": structure["error"]})
             
        # Extract columns from first sheet
        sheets = structure.get("sheets", [])
        if not sheets:
            return JSONResponse(status_code=404, content={"status": "error", "message": "No sheets found"})
            
        first_sheet = sheets[0]
        columns = first_sheet.get("columns", [])
        
        return {"status": "success", "columns": columns, "sheet_name": first_sheet.get("title")}
        
    except Exception as e:
        print(f"[API ERROR] Failed to fetch columns: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

# ============================================================
# USAGE TRACKING API
# ============================================================
@app.get("/api/usage/stats")
async def get_usage_stats(user: dict = Depends(get_current_user), days: int = 30):
    """Get aggregate usage stats (LLM tokens + call costs) for the last N days."""
    try:
        from backend.supabase_client import supabase_adapter
        stats = supabase_adapter.get_usage_stats(user.id, since_days=days)
        return {"status": "success", "stats": stats}
    except Exception as e:
        print(f"[API ERROR] Failed to get usage stats: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.post("/api/usage/log")
async def log_usage(payload: dict, user: dict = Depends(get_current_user)):
    """Log a usage record (called internally after call ends)."""
    try:
        from backend.supabase_client import supabase_adapter
        result = supabase_adapter.log_usage(
            user_id=user.id,
            call_id=payload.get("call_id"),
            call_type=payload.get("call_type", "inbound"),
            llm_model=payload.get("llm_model"),
            llm_input_tokens=payload.get("llm_input_tokens", 0),
            llm_output_tokens=payload.get("llm_output_tokens", 0),
            llm_cost=payload.get("llm_cost", 0.0),
            call_duration_seconds=payload.get("call_duration_seconds", 0),
            call_cost=payload.get("call_cost", 0.0),
        )
        return {"status": "success", "record": result}
    except Exception as e:
        print(f"[API ERROR] Failed to log usage: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    
    # 1. Handshake (Get API Key)
    api_key = None
    phone = None
    user_email = None # Capture Email for later
    transcript_log = [] # Capture Conversation
    call_id = None # Initialize call_id for logging
    try:
        msg = await websocket.receive_text()
        data = json.loads(msg)
        print(f"[WS] DEBUG CONFIG: {data}") # DEBUG token receipt
        if data.get("type") == "config":
            api_key = data.get("key")
            phone = data.get("phone")
            token = data.get("token")
            user_id_explicit = data.get("user_id") # Explicit ID
            ws_agent_id = data.get("agent_id", "")
            ws_system_prompt = data.get("system_prompt", "")

            # --- AUTH & CONTEXT LOADING ---
            user_context_rules = []
            is_cal_enabled = False # Default False
            settings = {} # Init default
            
            # 1. Resolve User ID (Supabase UUID is primary key)
            user_id = user_id_explicit  # This should be the Supabase UUID
            print(f"[WS] Supabase user_id received: {user_id}")
            
            if not user_id and token:
                print(f"[WS] No explicit user_id, trying token: {token[:20] if len(token) > 20 else token}...")
            if not user_id and token:
                print(f"[WS] No explicit user_id, trying token verification via Supabase auth...")
                try:
                    user_res = supabase.auth.get_user(token)
                    if user_res and user_res.user:
                        user_id = user_res.user.id
                        user_email = user_res.user.email or user_email
                        print(f"[WS] Verified user_id from Supabase: {user_id}")
                except Exception as e:
                    print(f"[WS] Token Verification Failed: {e}")
            
            print(f"[WS] Final resolved Supabase user_id: {user_id}, user_email: {user_email}")

            # Wallet balance check — reject if no credits
            if user_id:
                try:
                    balance = supabase_adapter.get_wallet_balance(user_id)
                    if balance <= 0:
                        print(f"[WS] BLOCKED — zero balance for {user_id}")
                        await websocket.send_text(json.dumps({"type": "error", "message": "Insufficient balance. Please top up your wallet."}))
                        await websocket.close(1008, "Insufficient balance")
                        return
                except Exception as e:
                    print(f"[WS] Balance check error: {e}")

            # 2. Load User Context
            if user_id:
                try:
                    # Load from app_options table
                    settings = supabase_adapter.get_app_options(user_id) or {}
                    print(f"[WS] Loaded settings from app_options for user {user_id}")
                    
                    # Legacy automation rules loading REMOVED.
                    user_context_rules = []
                    
                    # Calendar Toggle (KEEP for real-time tools)
                    raw_cal = settings.get("enable_calendar", False)
                    is_cal_enabled = (raw_cal is True or str(raw_cal).lower() == "true")
                    
                    print(f"[WS] Legacy Rules skipped. Calendar Enabled: {is_cal_enabled}")

                    
                    # 3. Load Google Tokens (Critical for Agent Calendar Tools)
                    if is_cal_enabled:
                        try:
                            google_tokens = supabase_adapter.get_google_tokens(user_id)
                            if google_tokens:
                                settings['google_tokens'] = google_tokens
                                print(f"[WS] Injected Google Tokens for User {user_id}")
                            else:
                                print(f"[WS] WARNING: Calendar enabled but NO Google Tokens found for {user_id}")
                        except Exception as e:
                             print(f"[WS] Error fetching Google Tokens: {e}")
                    
                    # Store user session for Twilio integration
                    import uuid
                    session_id = str(uuid.uuid4())
                    ACTIVE_USER_SESSIONS[session_id] = {
                        "user_id": user_id,
                        "user_email": user_email,
                        "settings": settings,
                        "rules": user_context_rules,
                        "calendar_enabled": is_cal_enabled
                    }
                    print(f"[WS] Stored user session: {session_id} for {user_email}")
                    
                    # Send session ID to frontend for Twilio calls
                    await websocket.send_json({
                        "status": "connected",
                        "session_id": session_id
                    })
                    
                except Exception as e:
                    print(f"[WS] Context Load Error: {e}")
            else:
                 print("[WS] No User ID resolved. Using Guest Defaults.")
                 await websocket.send_json({"status": "connected"})
        else:
            await websocket.close(code=1003, reason="Expected Config")
            return
            
        agent_data = None
        # 2. Load agent-specific config if agent_id provided
        if ws_agent_id:
            try:
                agent_data = supabase_adapter.get_agent_by_id(ws_agent_id, user_id)
                if agent_data:
                    if agent_data.get("system_prompt"):
                        settings["system_instruction"] = agent_data["system_prompt"]
                    if agent_data.get("voice_id"):
                        settings["voice_id"] = agent_data["voice_id"]
                    if agent_data.get("enable_calendar") is not None:
                        is_cal_enabled = agent_data["enable_calendar"]
                    if agent_data.get("google_refresh_token"):
                        settings["google_tokens"] = {"refresh_token": agent_data["google_refresh_token"]}
                    print(f"[WS] Loaded agent config: {agent_data.get('name')} ({ws_agent_id})")
            except Exception as e:
                print(f"[WS] Agent config load error: {e}")
        elif ws_system_prompt:
            settings["system_instruction"] = ws_system_prompt

        # 2. Init Agent (Groq + Cartesia)
        print(f"[INFO] Initializing Groq Agent (Cartesia)... Phone: {phone}")
        agent = GroqAgent(
            api_key=api_key,
            phone=phone,
            automation_rules=user_context_rules,
            enable_calendar=is_cal_enabled,
            user_settings=settings,
            agent_metadata=agent_data
        )
        
        await websocket.send_json({"status": "ready"})

        if user_id:  # Use the Supabase UUID directly, no email lookup needed
            # RE-VERIFY TOKENS for Debugging
            if is_cal_enabled:
                 print(f"[WS-DEBUG] Calendar Enabled for User: {user_id}")
                 if not settings.get('google_tokens'):
                     print(f"[WS-DEBUG] Settings missing tokens, attempting refetch...")
                     try:
                         refetched_tokens = supabase_adapter.get_google_tokens(user_id)
                         if refetched_tokens:
                             settings['google_tokens'] = refetched_tokens
                             print(f"[WS-DEBUG] Refetched Tokens successfully: {list(refetched_tokens.keys())}")
                         else:
                             print(f"[WS-DEBUG] Refetch returned None/Empty")
                     except Exception as e:
                         print(f"[WS-DEBUG] Refetch failed: {e}")
                 else:
                     print(f"[WS-DEBUG] Settings already has tokens: {list(settings.get('google_tokens').keys())}")

        # Start call logging for WS
        if user_id:  # Use the Supabase UUID directly, no email lookup needed
            current_sys_prompt = agent.system_instruction if agent else "N/A"
            auto_meta = json.dumps(user_context_rules) if user_context_rules else "[]"
            call_id = supabase_adapter.log_call(
                user_id=user_id,  # This is the Supabase UUID
                transcript="[WS Call Started]",
                status="in-progress",
                # connected_account="websocket",
                system_prompt=current_sys_prompt,
                metadata=auto_meta
            )
            if call_id:
                print(f"[WS LOGGING] Call ID: {call_id}")
        
        # 3. Audio/Text Loop
        while True:
            try:
                message = await websocket.receive()
            except Exception as e:
                print(f"[WS] Receive Error: {e}")
                break

            # --- TEXT FRAME (Native STT) ---
            if "text" in message and message["text"]:
                data = message["text"]
                try:
                    msg = json.loads(data)
                    if msg.get("type") == "config":
                        print(f"[INFO] Config: {msg}")
                        if msg.get("phone"): agent.phone = msg.get("phone")
                    
                    elif msg.get("type") == "text_input":
                        user_text = msg.get("text")
                        print(f"[SERVER] Received Text: {user_text}")
                        # Process Text Stream
                        await websocket.send_json({"status": "processing"})
                        async for text_data, audio_chunk in agent.process_text_stream(user_text):
                            if text_data and isinstance(text_data, dict):
                                if text_data.get("user"):
                                    transcript_log.append(f"User: {text_data['user']}") # Log
                                    if call_id: supabase_adapter.append_to_transcript(call_id, f"User: {text_data['user']}")
                                    await websocket.send_json({"type": "user_text", "payload": text_data["user"]})
                                if text_data.get("agent"):
                                    transcript_log.append(f"Agent: {text_data['agent']}") # Log
                                    if call_id: supabase_adapter.append_to_transcript(call_id, f"Agent: {text_data['agent']}")
                                    await websocket.send_json({"type": "agent_text", "payload": text_data["agent"]})
                                
                                if text_data.get("control") == "end_call":
                                    print("[WS] End Call Signal Received. Closing connection.")
                                    await websocket.close()
                                    return
                            if audio_chunk:
                                duration = len(audio_chunk) / 48000.0
                                agent_finish_time = max(agent_finish_time, time.time()) + duration
                                await websocket.send_bytes(audio_chunk)
                        await websocket.send_json({"status": "ready"})
                        # Reset timer after agent finishes responding
                        last_activity_time = time.time()
                        probe_sent = False
                        
                except json.JSONDecodeError:
                    print(f"[WARN] Invalid JSON: {data}")

            # --- BINARY FRAME (Audio Blob) ---
            elif "bytes" in message and message["bytes"]:
                audio_bytes = message["bytes"]
                # Process Audio Stream
                await websocket.send_json({"status": "processing"})
                async for text_data, audio_chunk in agent.process_audio_stream(audio_bytes):
                     if text_data and isinstance(text_data, dict):
                        if text_data.get("user"):
                            transcript_log.append(f"User: {text_data['user']}") # Log
                            if call_id: supabase_adapter.append_to_transcript(call_id, f"User: {text_data['user']}")
                            await websocket.send_json({"type": "user_text", "payload": text_data["user"]})
                        if text_data.get("agent"):
                            transcript_log.append(f"Agent: {text_data['agent']}") # Log
                            if call_id: supabase_adapter.append_to_transcript(call_id, f"Agent: {text_data['agent']}")
                            await websocket.send_json({"type": "agent_text", "payload": text_data["agent"]})
                        
                        if text_data.get("control") == "end_call":
                            print("[WS] End Call Signal Received (Audio Path). Closing connection.")
                            await websocket.close()
                            return
                     if audio_chunk:
                        duration = len(audio_chunk) / 48000.0
                        agent_finish_time = max(agent_finish_time, time.time()) + duration
                        await websocket.send_bytes(audio_chunk)
                await websocket.send_json({"status": "ready"})
                # Reset timer after agent finishes responding
                last_activity_time = time.time()
                probe_count = 0
                
    except WebSocketDisconnect:
        print("WS Disconnected")
    except Exception as e:
        print(f"WS Error: {e}")
        try:
            await websocket.close()
        except:
            pass
    finally:
        # END CALL LOGIC
        if user_email and len(transcript_log) > 0:
            full_transcript = "\n".join(transcript_log)
            if not full_transcript or full_transcript.strip() == "":
                full_transcript = "[Call Ended - No transcript captured]"
            
            print(f"[WS] Call Ended. Logging {len(transcript_log)} lines for {user_email}")
            if call_id:
                supabase_adapter.update_call_status(call_id, "completed")
                task = asyncio.create_task(automation_engine.process_call_background(call_id, user_email, target_table="calls"))
                
                def task_done_callback(t):
                    try:
                        t.result()
                        print(f"[AUTO] Browser background analysis for {call_id} successful", flush=True)
                    except asyncio.CancelledError:
                        print(f"[AUTO] Browser background analysis for {call_id} was cancelled", flush=True)
                    except Exception as e:
                        print(f"[AUTO ERROR] Browser background analysis failed for {call_id}: {e}", flush=True)
                
                task.add_done_callback(task_done_callback)
        elif call_id:
            # If call_id exists but no transcript, mark as failed or incomplete
            supabase_adapter.update_call_status(call_id, "failed")
            print(f"[WS] Call ID {call_id} ended with no transcript. Marked as failed.")


@app.get("/api/oauth/google")
async def google_oauth_login(request: Request):
    """Public OAuth endpoint for login - no authentication required"""
    try:
        client_id = os.environ.get("GOOGLE_CLIENT_ID")
        # Construct redirect_uri from request URL to ensure exact match with callback
        base_url = str(request.url).split('/api/oauth/google')[0]  # Get base URL
        redirect_uri = f"{base_url}/api/oauth/google/callback"
        print(f"[OAuth Login] Using Redirect URI: {redirect_uri}")
        print(f"[OAuth Login] Request URL: {request.url}")
        
        if not client_id:
            raise HTTPException(status_code=500, detail="Missing GOOGLE_CLIENT_ID in env")

        # Login flow needs openid/email/profile scopes in addition to API scopes
        scope = "openid email profile https://www.googleapis.com/auth/spreadsheets https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/drive.readonly"
        
        # For login, we'll create a temporary state and get user info from Google
        import uuid
        temp_state = str(uuid.uuid4())
        
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": temp_state
        }
        
        url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
        return RedirectResponse(url=url)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"error": str(e), "trace": traceback.format_exc()})

def _sign_oauth_state(state_data: str) -> str:
    """Sign OAuth state to prevent tampering."""
    import hmac, hashlib
    secret = os.environ.get("GOOGLE_CLIENT_SECRET", "fallback-key")
    sig = hmac.new(secret.encode(), state_data.encode(), hashlib.sha256).hexdigest()[:16]
    return f"{state_data}:{sig}"

def _verify_oauth_state(signed_state: str) -> str | None:
    """Verify signed state. Returns state_data if valid, None if tampered."""
    import hmac, hashlib
    parts = signed_state.rsplit(":", 1)
    if len(parts) != 2:
        return None
    state_data, sig = parts
    secret = os.environ.get("GOOGLE_CLIENT_SECRET", "fallback-key")
    expected = hmac.new(secret.encode(), state_data.encode(), hashlib.sha256).hexdigest()[:16]
    if not hmac.compare_digest(sig, expected):
        return None
    return state_data

@app.get("/api/agents/{agent_id}/connect-calendar")
async def agent_connect_calendar(agent_id: str, request: Request, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    if not client_id:
        raise HTTPException(500, "Missing GOOGLE_CLIENT_ID")
    host = request.headers.get("host", "localhost:8028")
    scheme = "https" if "localhost" not in host else "http"
    redirect_uri = f"{scheme}://{host}/api/oauth/google/callback"
    scope = "openid email profile https://www.googleapis.com/auth/calendar"
    state = _sign_oauth_state(f"agent:{agent_id}:{user.id}")
    params = {
        "client_id": client_id, "redirect_uri": redirect_uri,
        "response_type": "code", "scope": scope,
        "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true", "state": state
    }
    url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
    return {"url": url}

@app.get("/api/agents/{agent_id}/calendars")
async def agent_list_calendars(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    refresh_token = agent.get("google_refresh_token")
    if not refresh_token:
        user_tokens = supabase_adapter.get_google_tokens(user.id)
        if user_tokens and user_tokens.get("refresh_token"):
            refresh_token = user_tokens.get("refresh_token")
    if not refresh_token:
        raise HTTPException(400, "Google Calendar not connected for this agent or account")
    try:
        token_res = requests.post("https://oauth2.googleapis.com/token", data={
            "client_id": os.environ.get("GOOGLE_CLIENT_ID"),
            "client_secret": os.environ.get("GOOGLE_CLIENT_SECRET"),
            "refresh_token": refresh_token,
            "grant_type": "refresh_token"
        })
        access_token = token_res.json().get("access_token")
        if not access_token:
            raise HTTPException(500, "Failed to refresh Google token")
        cal_res = requests.get("https://www.googleapis.com/calendar/v3/users/me/calendarList",
            headers={"Authorization": f"Bearer {access_token}"})
        calendars = cal_res.json().get("items", [])
        return {"calendars": [{"id": c["id"], "summary": c.get("summary", c["id"]), "primary": c.get("primary", False)} for c in calendars]}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, str(e))

@app.post("/api/agents/{agent_id}/select-calendar")
async def agent_select_calendar(agent_id: str, body: dict, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    calendar_id = body.get("calendar_id", "primary")
    supabase_adapter.update_agent(agent_id, user.id, {"calendar_id": calendar_id})
    return {"status": "ok", "calendar_id": calendar_id}

@app.get("/api/agents/{agent_id}/disconnect-calendar")
async def agent_disconnect_calendar(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    supabase_adapter.update_agent(agent_id, user.id, {"google_refresh_token": None, "calendar_id": "primary", "enable_calendar": False})
    return {"status": "disconnected"}

@app.get("/api/oauth/google/authorize")
async def google_authorize(request: Request, user: dict = Depends(get_current_user)):
    try:
        client_id = os.environ.get("GOOGLE_CLIENT_ID")
        # Dynamic Redirect URI based on request
        host = request.headers.get("host", "localhost:8027")
        scheme = "https" if host and "localhost" not in host and "127.0.0.1" not in host else "http"
        redirect_uri = f"{scheme}://{host}/api/oauth/google/callback"
        print(f"[OAuth] Using Dynamic Redirect URI: {redirect_uri}")
        
        if not client_id:
            raise HTTPException(status_code=500, detail="Missing GOOGLE_CLIENT_ID in env")

        # Include openid/email/profile for consistency (though not strictly needed for re-auth)
        scope = "openid email profile https://www.googleapis.com/auth/spreadsheets https://www.googleapis.com/auth/calendar https://www.googleapis.com/auth/drive.readonly"
        
        # State carries user_id to callback
        state = user.id
        
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state
        }
        
        url = f"https://accounts.google.com/o/oauth2/v2/auth?{urllib.parse.urlencode(params)}"
        return {"url": url}
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse(status_code=500, content={"error": str(e), "trace": traceback.format_exc()})

@app.get("/api/oauth/google/callback")
async def google_callback(request: Request, code: str = None, state: str = None, error: str = None):
    # Log all incoming parameters for debugging
    print(f"[OAuth Callback] Received State: {state}, Code: {code}, Error: {error}")
    print(f"[OAuth Callback] Request URL: {request.url}")
    print(f"[OAuth Callback] Request headers host: {request.headers.get('host')}")
    print(f"[OAuth Callback] Request scheme: {request.url.scheme}")

    if error:
        return HTMLResponse(f"<h1>OAuth Error</h1><p>{error}</p>")
    if not code or not state:
        return HTMLResponse("<h1>OAuth Error</h1><p>Missing code or state parameter.</p>")

    client_id = os.environ.get("GOOGLE_CLIENT_ID")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET")
    
    # Dynamically determine redirect_uri from the request to match what was used in authorization
    # Use the actual request URL to ensure exact match
    redirect_uri = str(request.url).split('?')[0]  # Remove query parameters to get base URL
    
    print(f"[OAuth Callback] Using redirect_uri (from request URL): {redirect_uri}")
    
    if not client_id or not client_secret:
         return HTMLResponse("<h1>Error: Missing Config</h1>")

    token_url = "https://oauth2.googleapis.com/token"
    payload = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri
    }
    
    print(f"[OAuth Callback] Token exchange payload (without secret): client_id={client_id[:10] if client_id else 'None'}..., redirect_uri={redirect_uri}")
    
    try:
        res = requests.post(token_url, data=payload)
        tokens = res.json()
        
        if "error" in tokens:
            error_msg = tokens.get('error_description', tokens.get('error', 'Unknown error'))
            print(f"[OAuth] Google Token Exchange Error: {tokens}")
            print(f"[OAuth] Status Code: {res.status_code}")
            print(f"[OAuth] Full Response: {res.text}")
            return HTMLResponse(f"<h1>Google Error: {error_msg}</h1><p>Error: {tokens.get('error')}</p><p>Make sure the redirect URI is registered in Google Cloud Console.</p>")
            
        refresh_token = tokens.get("refresh_token")
        access_token = tokens.get("access_token")
        
        print(f"[OAuth] Token Exchange Success. Refresh Token Present: {bool(refresh_token)}")
        
        if not refresh_token:
             # This happens if user re-approves without 'prompt=consent' or if we already have it.
             # Since we force prompt=consent, this is weird.
             print(f"[OAuth] WARNING: No Refresh Token received! Response: {tokens}")
             return HTMLResponse(f"<h1>Error: No Refresh Token.</h1><p>Google Response: {tokens}</p><p>Please Revoke Access in your Google Account Settings and try again.</p>")

        # Check if this is login flow (UUID state) or authorization flow (user_id state)
        import uuid
        try:
            # Try to parse state as UUID - if successful, it's login flow
            uuid.UUID(state)
            is_login_flow = True
        except:
            is_login_flow = False

        from backend.supabase_client import supabase_adapter
        
        if is_login_flow:
            # LOGIN FLOW: Get user info from Google and create Supabase user
            userinfo_url = "https://www.googleapis.com/oauth2/v2/userinfo"
            headers = {"Authorization": f"Bearer {access_token}"}
            userinfo_res = requests.get(userinfo_url, headers=headers)
            user_info = userinfo_res.json()
            
            email = user_info.get("email")
            name = user_info.get("name")
            
            if not email:
                return HTMLResponse("<h1>Error: Could not get email from Google</h1>")
            
            # Create or get Supabase user
            user_id = None
            
            # First, try to lookup existing user
            user_id = supabase_adapter.get_user_id_by_email(email)
            
            if not user_id:
                print(f"[OAuth Login] User not found, creating new user for email: {email}")
                # Create user via admin API
                try:
                    from supabase import create_client
                    admin_client = create_client(
                        os.environ.get("SUPABASE_URL"),
                        os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
                    )
                    
                    # Create user via admin API
                    create_response = admin_client.auth.admin.create_user({
                        "email": email,
                        "email_confirm": True,  # Auto-confirm email for OAuth users
                        "user_metadata": {
                            "full_name": name,
                            "provider": "google",
                            "oauth_login": True
                        }
                    })
                    
                    if create_response and hasattr(create_response, 'user'):
                        user_id = create_response.user.id
                        print(f"[OAuth Login] Created new user via admin API: {user_id}")
                        
                        # Create Twilio subaccount for new user
                        try:
                            from backend.twilio_subaccount import create_twilio_subaccount
                            success, error = create_twilio_subaccount(user_id, supabase_adapter)
                            if success:
                                print(f"[OAuth Login] Twilio subaccount created for user {user_id}")
                            else:
                                print(f"[OAuth Login] WARNING: Failed to create Twilio subaccount: {error}")
                                # Don't fail user creation, but log the error
                        except Exception as twilio_error:
                            print(f"[OAuth Login] ERROR creating Twilio subaccount: {twilio_error}")
                            import traceback
                            traceback.print_exc()
                            # Don't fail user creation, but log the error
                    else:
                        print(f"[OAuth Login] Admin create returned unexpected response: {create_response}")
                except Exception as create_error:
                    print(f"[OAuth Login] Admin create failed: {create_error}")
                    import traceback
                    traceback.print_exc()
                    
                    # Fallback: try sign_up (might work if user doesn't exist)
                    try:
                        sign_up_response = supabase.auth.sign_up({
                            "email": email,
                            "password": "oauth_user_" + state + "_" + str(int(time.time())),  # Unique dummy password
                            "options": {
                                "data": {
                                    "full_name": name,
                                    "provider": "google",
                                    "oauth_login": True
                                }
                            }
                        })
                        if sign_up_response and hasattr(sign_up_response, 'user'):
                            user_id = sign_up_response.user.id
                            print(f"[OAuth Login] Created user via sign_up: {user_id}")
                            
                            # Create Twilio subaccount for new user
                            try:
                                from backend.twilio_subaccount import create_twilio_subaccount
                                success, error = create_twilio_subaccount(user_id, supabase_adapter)
                                if success:
                                    print(f"[OAuth Login] Twilio subaccount created for user {user_id}")
                                else:
                                    print(f"[OAuth Login] WARNING: Failed to create Twilio subaccount: {error}")
                            except Exception as twilio_error:
                                print(f"[OAuth Login] ERROR creating Twilio subaccount: {twilio_error}")
                                import traceback
                                traceback.print_exc()
                    except Exception as sign_up_error:
                        print(f"[OAuth Login] Sign up also failed: {sign_up_error}")
            
            # Final lookup attempt if still no user_id
            if not user_id:
                user_id = supabase_adapter.get_user_id_by_email(email)
            
            if not user_id:
                import traceback
                print(f"[OAuth Login] CRITICAL: Could not find or create user for {email}")
                traceback.print_exc()
                return HTMLResponse(f"<h1>Error: Could not find or create user in Supabase</h1><p>Email: {email}</p><p>Check server logs for details.</p>")
            
            # Ensure Twilio subaccount exists (if user was found, not created)
            # This handles cases where user exists but subaccount wasn't created
            try:
                from backend.twilio_subaccount import create_twilio_subaccount
                twilio_success, twilio_error = create_twilio_subaccount(user_id, supabase_adapter)
                if twilio_success:
                    print(f"[OAuth Login] Twilio subaccount verified/created for user {user_id}")
                elif twilio_error and "already exists" not in twilio_error.lower():
                    print(f"[OAuth Login] WARNING: Twilio subaccount issue: {twilio_error}")
            except Exception as twilio_error:
                print(f"[OAuth Login] ERROR checking Twilio subaccount: {twilio_error}")
                # Don't fail the login, but log the error
            
            print(f"[OAuth Login] Using user_id: {user_id} (type: {type(user_id)}) for email: {email}")
            print(f"[OAuth Login] Refresh token length: {len(refresh_token) if refresh_token else 0}")
            
            # Store Google refresh token with proper user_id
            # Ensure user_id is a string
            if not isinstance(user_id, str):
                user_id = str(user_id)
            
            # Get id_token from Google for Supabase session creation
            id_token = tokens.get("id_token")
            
            success = supabase_adapter.store_google_refresh_token(user_id, refresh_token)
            if success:
                from dependencies import create_session_token
                session_token = create_session_token(str(user_id), str(email), str(name or ""))
                print(f"[OAuth Login] Created 6-Month Token for user {user_id} ({email})")
                return HTMLResponse(f"""<!DOCTYPE html><html><head><title>Connecting...</title></head><body>
                    <script>
                        if (window.opener) {{
                            window.opener.postMessage({{
                                'type': 'google-connected',
                                'user_id': '{user_id}',
                                'email': '{email}',
                                'token': '{session_token}',
                                'id_token': '{id_token}'
                            }}, window.location.origin);
                            window.close();
                        }} else {{
                            window.location.href = '/login';
                        }}
                    </script>
                    <p style="font-family:sans-serif;color:#666;text-align:center;margin-top:40px">Redirecting...</p>
                </body></html>""")
            else:
                print(f"[OAuth Login] Failed to save token. Check server logs above for Supabase error details.")
                return HTMLResponse("<h1>Error: Could not save token. Check server logs.</h1>")
        
        elif state and "agent:" in state:
            # AGENT CALENDAR FLOW: verify signed state
            verified_state = _verify_oauth_state(state)
            if not verified_state:
                return HTMLResponse("<h1>Error: Invalid state parameter (possible tampering)</h1>")
            parts = verified_state.split(":")
            agent_id = parts[1] if len(parts) > 1 else ""
            user_id = parts[2] if len(parts) > 2 else ""
            if agent_id:
                supabase_adapter.update_agent(agent_id, user_id, {
                    "google_refresh_token": refresh_token,
                    "enable_calendar": True
                })
                print(f"[OAuth Agent] Calendar connected for agent {agent_id}")
                return HTMLResponse(f"""<h1>Calendar Connected!</h1>
                    <script>
                        window.opener.postMessage({{'type': 'agent-calendar-connected', 'agent_id': '{agent_id}'}}, '*');
                        setTimeout(() => window.close(), 1500);
                    </script>""")
            return HTMLResponse("<h1>Error: Invalid agent state</h1>")

        else:
            # AUTHORIZATION FLOW: state is user_id
            user_id = state

            success = supabase_adapter.store_google_refresh_token(user_id, refresh_token)
            if success:
                from dependencies import create_session_token
                session_token = create_session_token(str(user_id))
                print(f"[OAuth Auth] Token Saved to DB for user {user_id}")
                return HTMLResponse(f"<h1>Success! Google Connected. you may close this window.</h1><script>window.opener.postMessage({{'type': 'google-connected', 'user_id': '{user_id}', 'token': '{session_token}'}}, '*'); setTimeout(() => window.close(), 2000);</script>")
            else:
                print(f"[OAuth Auth] Failed to save token to DB.")
                return HTMLResponse("<h1>Database Error: Could not save token. Check server logs.</h1>")

    except Exception as e:
        print(f"[OAuth Callback] Exception: {e}")
        import traceback
        traceback.print_exc()
        return HTMLResponse(f"<h1>System Error: {e}</h1>")


@app.get("/api/auth/session")
@app.post("/api/auth/session")
async def get_or_upgrade_session(user: dict = Depends(get_current_user)):
    """Returns a fresh 6-month session token for the current authenticated user."""
    from dependencies import create_session_token, SIX_MONTHS_SECONDS
    user_id = getattr(user, "id", None) or (user.get("id") if isinstance(user, dict) else str(user))
    email = getattr(user, "email", None) or (user.get("email", "") if isinstance(user, dict) else "")
    metadata = getattr(user, "user_metadata", {}) or (user.get("user_metadata", {}) if isinstance(user, dict) else {}) or {}
    name = metadata.get("full_name", "") if isinstance(metadata, dict) else ""
    token = create_session_token(str(user_id), str(email), str(name))
    return {
        "token": token,
        "expires_in": SIX_MONTHS_SECONDS,
        "user_id": str(user_id),
        "email": str(email)
    }


# --- TWILIO SUBACCOUNT MANAGEMENT ---

@app.post("/api/admin/ensure-twilio-subaccount")
async def ensure_twilio_subaccount(user: dict = Depends(get_current_user)):
    """
    Admin endpoint to ensure Twilio subaccount exists for current user.
    Useful for recovery if subaccount creation was missed during signup.
    """
    try:
        from backend.twilio_subaccount import create_twilio_subaccount
        from backend.supabase_client import supabase_adapter
        
        user_id = user.id
        success, error = create_twilio_subaccount(user_id, supabase_adapter)
        
        if success:
            return {"status": "success", "message": "Twilio subaccount verified/created"}
        else:
            return JSONResponse(
                status_code=500,
                content={"status": "error", "message": error or "Failed to create Twilio subaccount"}
            )
    except Exception as e:
        import traceback
        traceback.print_exc()
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": str(e)}
        )



# --- WORKFLOW API ---

class WorkflowStep(BaseModel):
    type: str 
    operation_category: str | None = None
    update_mode: str | None = None
    mapping_mode: str | None = None
    sheet_id: str | None = None
    tab_name: str | None = None 
    range_a1: str | None = None
    lookup_config: dict | None = None
    column_mapping: dict | None = None
    read_config: dict | None = None
    routing_rules: list | None = None
    summary: str | None = None
    smart_instruction: str | None = None # NEW

class WorkflowPayload(BaseModel):
    id: str | None = None
    name: str
    description: str | None = None
    trigger_type: str
    trigger_config: dict | None = None
    steps: list[WorkflowStep]
    is_active: bool = True

@app.get("/api/workflows")
async def list_workflows(user: dict = Depends(get_current_user)):
    from backend.supabase_client import supabase_adapter
    workflows = supabase_adapter.get_workflows(user.id)
    return {"status": "success", "workflows": workflows}

@app.get("/api/workflows/{workflow_id}")
async def get_workflow(workflow_id: str, user: dict = Depends(get_current_user)):
    from backend.supabase_client import supabase_adapter
    wf = supabase_adapter.get_workflow_by_id(workflow_id)
    if not wf:
        return JSONResponse(status_code=404, content={"status": "error", "message": "Not found"})
    return {"status": "success", "workflow": wf}

@app.post("/api/workflows/save")
async def save_workflow(payload: WorkflowPayload, user: dict = Depends(get_current_user)):
    from backend.supabase_client import supabase_adapter
    
    # Convert Pydantic to dict
    wf_data = payload.dict()
    
    saved_wf = supabase_adapter.save_workflow(user.id, wf_data)
    
    if saved_wf:
        return {"status": "success", "workflow": saved_wf}
    else:
        return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to save"})

@app.delete("/api/workflows/{workflow_id}")
async def delete_workflow(workflow_id: str, user: dict = Depends(get_current_user)):
    from backend.supabase_client import supabase_adapter
    success = supabase_adapter.delete_workflow(user.id, workflow_id)
    if success:
        return {"status": "success"}
    return JSONResponse(status_code=500, content={"status": "error"})

# ==============================================================================
# VOBIZ NUMBER PROVISIONING (WHITE-LABEL STORE)
# Real Vobiz API integration - fetches from master account
# ==============================================================================

VOBIZ_AUTH_ID = os.environ.get("VOBIZ_AUTH_ID", "REDACTED_VOBIZ_AUTH_ID")
VOBIZ_AUTH_TOKEN = os.environ.get("VOBIZ_AUTH_TOKEN", "REDACTED_VOBIZ_AUTH_TOKEN")
VOBIZ_API_BASE = "https://api.vobiz.ai/api/v1"

def _vobiz_headers():
    """Returns auth headers for Vobiz REST API — X-Auth-ID / X-Auth-Token as documented."""
    return {
        "X-Auth-ID": VOBIZ_AUTH_ID,
        "X-Auth-Token": VOBIZ_AUTH_TOKEN,
        "Content-Type": "application/json",
        "Accept": "application/json"
    }

def _get_vobiz_account_numbers():
    """
    Fetches ALL phone numbers purchased on the master Vobiz account.
    Endpoint: GET /api/v1/account/{auth_id}/numbers
    Response: {"items": [{"e164": "+9180...", "monthly_fee": 500, ...}]}
    """
    try:
        url = f"{VOBIZ_API_BASE}/account/{VOBIZ_AUTH_ID}/numbers"
        resp = requests.get(url, headers=_vobiz_headers(), timeout=10)
        print(f"[VOBIZ API] GET {url} -> {resp.status_code}")
        if resp.status_code == 200:
            data = resp.json()
            # Per docs: response is {"items": [...], "page": ..., "total": ...}
            items = data.get("items", data.get("objects", data.get("numbers", [])))
            result = []
            for n in items:
                # Docs show field "e164": "+918071387149"
                num = n.get("e164") or n.get("number") or n.get("phone_number") or ""
                if not num:
                    continue
                clean = num.replace("+", "").replace(" ", "").replace("-", "")
                series = "Standard"
                if clean.startswith("911400") or clean.startswith("1400"):
                    series = "1400"
                elif clean.startswith("911600") or clean.startswith("1600"):
                    series = "1600"
                elif len(clean) >= 4 and clean.startswith("91") and clean[2:4] == "92":
                    series = "92"
                result.append({
                    "phone_number": num,
                    "series_type": series,
                    "price": int(n.get("monthly_fee", 1000)),
                    "description": {
                        "1400": "Promotional Calling (DLT Compliant)",
                        "1600": "Transactional / BFSI Compliant",
                        "92": "High Pickup Rate Mobile",
                    }.get(series, f"Vobiz Number · {n.get('region', 'IN')}"),
                    "status": n.get("status", "active"),
                    "region": n.get("region", ""),
                })
            print(f"[VOBIZ API] Found {len(result)} numbers on master account")
            return result
        else:
            print(f"[VOBIZ API] Error {resp.status_code}: {resp.text[:300]}")
            return []
    except Exception as e:
        print(f"[VOBIZ API] Exception fetching numbers: {e}")
        return []

def _get_vobiz_inventory_numbers():
    """
    Fetches numbers available for purchase natively from Vobiz.
    Endpoint: GET /api/v1/account/{auth_id}/inventory/numbers
    """
    try:
        url = f"{VOBIZ_API_BASE}/account/{VOBIZ_AUTH_ID}/inventory/numbers?country=IN"
        resp = requests.get(url, headers=_vobiz_headers(), timeout=10)
        print(f"[VOBIZ API] GET INVENTORY -> {resp.status_code}")
        if resp.status_code == 200:
            data = resp.json()
            items = data.get("items", data.get("objects", data.get("numbers", [])))
            result = []
            for n in items:
                num = n.get("e164") or n.get("number") or n.get("phone_number") or ""
                if not num: continue
                clean = num.replace("+", "").replace(" ", "").replace("-", "")
                series = "Standard"
                if clean.startswith("911400") or clean.startswith("1400"): series = "1400"
                elif clean.startswith("911600") or clean.startswith("1600"): series = "1600"
                elif len(clean) >= 4 and clean.startswith("91") and clean[2:4] == "92": series = "92"
                
                result.append({
                    "phone_number": num,
                    "series_type": series,
                    "price": int(n.get("monthly_fee", 600)),
                    "description": {
                        "1400": "Promotional Calling (DLT Compliant)",
                        "1600": "Transactional / BFSI Compliant",
                        "92": "High Pickup Rate Mobile",
                    }.get(series, f"Vobiz Number · {n.get('region', 'IN')}"),
                    "status": "available",
                    "region": n.get("region", "")
                })
            print(f"[VOBIZ API] Found {len(result)} inventory numbers available to buy.")
            return result
        return []
    except Exception as e:
        print(f"[VOBIZ API] Exception fetching inventory: {e}")
        return []



@app.get("/api/vobiz/numbers/available")
async def get_available_numbers(authorization: str = Header(None)):
    """
    Fetches numbers from the master Vobiz account that can be ASSIGNED to tenants.
    Already-assigned numbers are excluded so each number belongs to one tenant.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
        user_id = user_res.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

    # 1. Fetch available already-purchased pool from Vobiz master account
    all_numbers = _get_vobiz_account_numbers()

    # 2. Get already-assigned numbers from agent_phone_mappings
    try:
        assigned_res = supabase.table("agent_phone_mappings").select("phone_number").execute()
        assigned_set = {r["phone_number"] for r in (assigned_res.data or [])}
    except Exception:
        assigned_set = set()

    # 3. Return only unassigned numbers (available to assign)
    available = [n for n in all_numbers if n["phone_number"] not in assigned_set]

    if not all_numbers:
        return {"status": "success", "numbers": [], "notice": "Could not reach Vobiz API. Check credentials or network."}

    return {"status": "success", "numbers": available}

@app.get("/api/vobiz/numbers/inventory")
async def get_inventory_numbers(authorization: str = Header(None)):
    """
    Fetches numbers from the Vobiz Global Inventory that can be PURCHASED dynamically.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

    all_numbers = _get_vobiz_inventory_numbers()
    if not all_numbers:
        return {"status": "success", "numbers": [], "notice": "Could not reach Vobiz API."}

    return {"status": "success", "numbers": all_numbers}

class PurchaseRequest(BaseModel):
    phone_number: str
    series_type: str
    price: int = None

@app.post("/api/vobiz/numbers/assign")
async def assign_master_number(req: PurchaseRequest, authorization: str = Header(None)):
    """
    Assigns a number ALREADY owned by the master account to the tenant.
    No upstream POST triggered.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
        user_id = user_res.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

    master_numbers = _get_vobiz_account_numbers()
    valid_nums = {n["phone_number"]: n["price"] for n in master_numbers}
    if master_numbers and req.phone_number not in valid_nums:
        return JSONResponse(status_code=400, content={"status": "error", "message": "Number not found in Master Account."})

    actual_price = 0 # Master accounts claim numbers for free!

    try:
        existing = supabase.table("tenant_numbers").select("user_id").eq("phone_number", req.phone_number).execute()
        if existing.data:
            if existing.data[0]["user_id"] == user_id:
                return {"status": "success", "message": "You already own this number!"}
            return JSONResponse(status_code=409, content={"status": "error", "message": "Number already assigned to another tenant."})
    except Exception as e:
        pass
    try:
        supabase.table("tenant_numbers").insert({
            "user_id": user_id, "phone_number": req.phone_number,
            "series_type": req.series_type, "status": "active"
        }).execute()
        return {"status": "success", "message": f"Number assigned!"}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": "DB error: " + str(e)})


@app.get("/api/vobiz/numbers/master-all")
async def get_master_account_numbers(authorization: str = Header(None)):
    """Returns ALL numbers on the master account (assigned + unassigned), for admin view."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")
    numbers = _get_vobiz_account_numbers()
    return {"status": "success", "numbers": numbers, "total": len(numbers)}

@app.post("/api/vobiz/numbers/purchase")
async def purchase_number(req: PurchaseRequest, authorization: str = Header(None)):
    """
    Assigns a Vobiz master-account number to the authenticated tenant.
    Saves the mapping to tenant_numbers table and links it to LiveKit dispatch.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
        user_id = user_res.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

    # Verify number actually exists in INVENTORY and find exactly what it costs
    master_numbers = _get_vobiz_inventory_numbers()
    valid_nums = {n["phone_number"]: n["price"] for n in master_numbers}
    if master_numbers and req.phone_number not in valid_nums:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "message": "Number not found in Vobiz available inventory."}
        )

    actual_price = valid_nums.get(req.phone_number, req.price or 1000)

    # Enforce Wallet Balance Deduction
    balance = supabase_adapter.get_wallet_balance(user_id)
    if balance < actual_price:
        return JSONResponse(
            status_code=402,
            content={"status": "error", "message": f"Insufficient wallet balance. You need at least ₹{actual_price} to purchase this number."}
        )

    # Check if already taken by another tenant
    try:
        existing = supabase.table("tenant_numbers") \
            .select("user_id") \
            .eq("phone_number", req.phone_number) \
            .execute()
        if existing.data:
            if existing.data[0]["user_id"] == user_id:
                return {"status": "success", "message": "You already own this number!"}
            return JSONResponse(
                status_code=409,
                content={"status": "error", "message": "This number is already assigned to another account."}
            )
    except Exception as e:
        print(f"[VOBIZ PURCHASE] Conflict check error: {e}")

    # Deduct Wallet Balance EARLY (reserves the funds)
    if not supabase_adapter.deduct_wallet_balance(user_id, actual_price, metadata={"number": req.phone_number, "action": "purchase"}):
         return JSONResponse(status_code=500, content={"status": "error", "message": "Failed to deduct wallet balance."})

    # Execute purchase natively on Vobiz API to pull it into the master account!
    try:
        purchase_url = f"{VOBIZ_API_BASE}/account/{VOBIZ_AUTH_ID}/numbers/purchase"
        p_resp = requests.post(purchase_url, headers=_vobiz_headers(), json={"country": "IN", "numbers": [req.phone_number]}, timeout=30)
        if p_resp.status_code not in (200, 201):
            print(f"[VOBIZ FATAL] API Purchase Failed: {p_resp.status_code} - {p_resp.text}")
            # Refund wallet
            supabase_adapter.top_up_wallet(user_id, actual_price, f"Refund_{req.phone_number}", "vobiz_api_fail")
            return JSONResponse(status_code=500, content={"status": "error", "message": "Vobiz Server Error. Wallet Refunded."})
    except Exception as e:
        supabase_adapter.top_up_wallet(user_id, actual_price, f"Refund_{req.phone_number}", "vobiz_net_fail")
        return JSONResponse(status_code=500, content={"status": "error", "message": "Network exception processing Vobiz order. Wallet Refunded."})

    # Save assignment to DB
    try:
        supabase.table("tenant_numbers").insert({
            "user_id": user_id,
            "phone_number": req.phone_number,
            "series_type": req.series_type,
            "status": "active"
        }).execute()
        print(f"[VOBIZ PURCHASE] Assigned {req.phone_number} → user {user_id} (Cost: ₹{actual_price})")
        return {"status": "success", "message": f"Number {req.phone_number} assigned to your account and linked to your LiveKit SIP trunk."}
    except Exception as e:
        return JSONResponse(
            status_code=500,
            content={"status": "error", "message": "DB error: " + str(e)}
        )


@app.get("/api/vobiz/numbers/mine")
async def get_my_numbers(authorization: str = Header(None)):
    """Returns the numbers currently assigned to this tenant."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
        user_id = user_res.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

    try:
        res = supabase.table("tenant_numbers").select("*").eq("user_id", user_id).execute()
        return {"status": "success", "numbers": res.data or []}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})


@app.delete("/api/vobiz/numbers/{phone_number}")
async def release_number(phone_number: str, authorization: str = Header(None)):
    """Releases a number back to the pool (removes tenant assignment)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Unauthorized")
    token = authorization.split(" ")[1]
    try:
        user_res = supabase.auth.get_user(token)
        user_id = user_res.user.id
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")
    try:
        supabase.table("tenant_numbers") \
            .delete() \
            .eq("user_id", user_id) \
            .eq("phone_number", phone_number) \
            .execute()
        return {"status": "success", "message": "Number released."}
    except Exception as e:
        return JSONResponse(status_code=500, content={"status": "error", "message": str(e)})
# ==============================================================================
# BILLING & WALLET ENDPOINTS (NEW V11 - RAZORPAY)
# ==============================================================================

class TopUpRequest(BaseModel):
    amount: float

def _ensure_wallet(user_id: str):
    """Auto-create wallet row if it doesn't exist yet (graceful bootstrap)."""
    try:
        res = supabase_adapter.client.table("user_wallets").select("id").eq("user_id", user_id).execute()
        if not res.data:
            supabase_adapter.client.table("user_wallets").insert({
                "user_id": user_id, "balance": 10.0, "currency": "INR"
            }).execute()
            supabase_adapter.client.table("wallet_transactions").insert({
                "user_id": user_id, "amount": 10.0,
                "transaction_type": "recharge",
                "description": "Welcome trial credit"
            }).execute()
            print(f"[BILLING] Auto-created wallet for {user_id}")
    except Exception as e:
        print(f"[BILLING] _ensure_wallet error: {e}")

@app.get("/api/billing/balance")
async def get_balance(user: dict = Depends(get_current_user)):
    try:
        user_id = user.id
        _ensure_wallet(user_id)
        balance = supabase_adapter.get_wallet_balance(user_id)
        return {"balance": balance, "currency": "INR"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"[BILLING] get_balance error: {e}")
        return JSONResponse(status_code=500, content={"detail": str(e)})

@app.post("/api/billing/create-order")
async def create_topup_order(req: TopUpRequest, user: dict = Depends(get_current_user)):
    try:
        user_id = user.id
        if not razor_client:
            return JSONResponse(status_code=503, content={"detail": "Razorpay not configured. Contact support."})
        if req.amount < 50:
            return JSONResponse(status_code=400, content={"detail": "Minimum top-up amount is ₹50."})

        _ensure_wallet(user_id)

        amount_paise = int(req.amount * 100)
        order_data = {
            "amount": amount_paise,
            "currency": "INR",
            "receipt": f"ccall_{int(time.time())}_{user_id[:8]}",
            "payment_capture": 1
        }
        order = razor_client.order.create(data=order_data)

        # Log pending transaction (best-effort — don't fail order if DB write fails)
        try:
            supabase_adapter.create_wallet_transaction(
                user_id=user_id,
                amount=req.amount,
                transaction_type="recharge",
                status="pending",
                razorpay_order_id=order['id']
            )
        except Exception as db_err:
            print(f"[BILLING] Could not log pending txn: {db_err}")

        return {
            "order_id": order['id'],
            "amount": amount_paise,
            "key": RAZORPAY_KEY_ID
        }
    except HTTPException:
        raise
    except Exception as e:
        print(f"[RAZORPAY] create-order error: {e}")
        return JSONResponse(status_code=500, content={"detail": f"Order creation failed: {str(e)}"})

@app.post("/api/billing/verify-payment")
async def verify_payment(req: Request, user: dict = Depends(get_current_user)):
    try:
        user_id = user.id
        if not razor_client:
            return JSONResponse(status_code=503, content={"detail": "Razorpay not configured."})

        body = await req.json()
        payment_id = body.get("razorpay_payment_id")
        order_id   = body.get("razorpay_order_id")
        signature  = body.get("razorpay_signature")

        if not all([payment_id, order_id, signature]):
            return JSONResponse(status_code=400, content={"detail": "Missing payment fields."})

        # Verify signature
        razor_client.utility.verify_payment_signature({
            'razorpay_order_id': order_id,
            'razorpay_payment_id': payment_id,
            'razorpay_signature': signature
        })

        # Fetch actual amount from Razorpay (never trust client)
        payment_info = razor_client.payment.fetch(payment_id)
        amount = float(payment_info["amount"]) / 100.0  # paise → rupees

        # Update DB balance
        _ensure_wallet(user_id)
        if success:
            new_balance = supabase_adapter.get_wallet_balance(user_id)
            user_phone = payment_info.get("contact") or getattr(user, "phone", "") or ""
            if user_phone:
                try:
                    from backend.whatsapp_client import send_payment_confirmation
                    asyncio.create_task(send_payment_confirmation(
                        patient_phone=user_phone,
                        patient_name=payment_info.get("email") or "Customer",
                        amount=amount,
                        payment_id=payment_id,
                        service_name="Account Wallet Topup",
                        clinic_name="Zyphra Voice AI Platform"
                    ))
                except Exception as _wa_pay_err:
                    print(f"[WA] Payment receipt error: {_wa_pay_err}")
            return {"status": "success", "message": "Balance updated.", "new_balance": new_balance}
        else:
            return JSONResponse(status_code=500, content={"status": "error", "message": "Payment verified but balance update failed. Contact support."})

    except HTTPException:
        raise
    except Exception as e:
        print(f"[RAZORPAY] verify-payment error: {e}")
        return JSONResponse(status_code=400, content={"status": "error", "message": f"Signature verification failed: {str(e)}"})

@app.get("/api/billing/transactions")
async def get_transactions(user: dict = Depends(get_current_user)):
    try:
        user_id = user.id
        res = supabase_adapter.client.table("wallet_transactions")\
            .select("*").eq("user_id", user_id)\
            .order("created_at", desc=True).limit(50).execute()
        return res.data or []
    except HTTPException:
        raise
    except Exception as e:
        print(f"[BILLING] transactions error: {e}")
        return []

def _check_balance(user_id: str, min_balance: float = 0.0):
    """Helper to enforce balance checks in route handlers."""
    balance = supabase_adapter.get_wallet_balance(user_id)
    if balance <= min_balance:
        raise HTTPException(status_code=402, detail=f"Insufficient balance (₹{round(balance, 2)}). Please top up to continue.")
    return balance


# ─── LIVEKIT POST-CALL WEBHOOK ───────────────────────────────────────────────────────
@app.post("/api/livekit/post-call")
async def livekit_post_call(request: Request):
    """
    Webhook endpoint for LiveKit post-call automation.
    Protected by shared secret header.
    """
    # Auth: require internal secret or valid Supabase service role
    auth_header = request.headers.get("x-internal-secret", "")
    expected_secret = os.environ.get("LIVEKIT_API_SECRET", "")
    if not expected_secret or auth_header != expected_secret:
        # Fallback: check for bearer token
        bearer = request.headers.get("authorization", "")
        if not bearer.startswith("Bearer ") or bearer.split(" ")[1] != os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""):
            return JSONResponse(status_code=403, content={"error": "Forbidden"})

    try:
        data = await request.json()
        print(f"[LIVEKIT WEBHOOK] Received post-call data: {data}")

        room_name = data.get("room_name")
        user_id = data.get("user_id")
        phone_number = data.get("phone_number", "")
        system_prompt = data.get("system_prompt", "")
        call_duration = data.get("call_duration", 0)
        transcript = data.get("transcript", "")
        
        # Extract phone from room name if not provided or 'unknown'
        if (not phone_number or phone_number == "unknown") and room_name:
            try:
                if room_name.startswith("inbound-"):
                    tail = room_name[len("inbound-"):].lstrip("_")
                    phone_part = tail.split("_")[0] if "_" in tail else tail
                    digits = "".join(ch for ch in phone_part if ch.isdigit())
                    if len(digits) >= 10:
                        phone_number = f"+{digits}"
                        print(f"[LIVEKIT WEBHOOK] Extracted phone from room name: {phone_number}")
                elif room_name.startswith("outbound-"):
                    tail = room_name[len("outbound-"):]
                    core = tail.rsplit("-", 1)[0] if "-" in tail else tail
                    digits = "".join(ch for ch in core if ch.isdigit())
                    if digits:
                        phone_number = f"+{digits}"
                        print(f"[LIVEKIT WEBHOOK] Extracted phone from room name: {phone_number}")
            except Exception:
                pass
        
        if not room_name:
            print(f"[LIVEKIT WEBHOOK] Missing room_name")
            return {"status": "error", "message": "Missing room_name"}
        
        # 1. Determine call type and target table
        call_type = data.get("call_type", "outbound")
        if "inbound-" in room_name:
            call_type = "inbound"
        
        target_table = "calls"
        call_sid = data.get("call_sid") or f"livekit-{room_name}"
        
        print(f"[LIVEKIT WEBHOOK] Call type: {call_type}, Target table: {target_table}")
        
        # 2. Find existing record
        from backend.supabase_client import supabase_adapter
        call_id = None
        existing_record = None
        
        if call_type == "inbound":
            existing_record = supabase_adapter.get_call_by_sid(room_name)
            if not existing_record:
                existing_record = supabase_adapter.get_call_by_sid(call_sid)
        else:
            if not data.get("call_sid") and "outbound-" in room_name:
                call_sid = room_name.replace("outbound-", "")
            existing_record = supabase_adapter.get_outbound_call_by_sid(call_sid)

        # 3. Update or Insert
        if existing_record:
            call_id = existing_record["id"]
            print(f"[LIVEKIT WEBHOOK] Found existing record: {call_id} in {target_table}. Updating...")
            if target_table == "calls":
                supabase_adapter.update_call_transcript(call_id, transcript)
            else:
                supabase_adapter.update_outbound_call_transcript(call_id, transcript)
        else:
            print(f"[LIVEKIT WEBHOOK] No existing record. Creating new entry in {target_table}...")
            if target_table == "calls":
                meta = {
                    "call_type": call_type,
                    "call_sid": call_sid,
                    "phone_number": phone_number,
                    "duration": call_duration,
                    "room_name": room_name
                }
                call_id = supabase_adapter.log_call(
                    user_id=user_id, 
                    transcript=transcript, 
                    system_prompt=system_prompt, 
                    metadata=meta
                )
            else:
                # Outbound fallback — set 'processing' so auto-dial loop waits
                res = supabase.table("calls").insert({
                    "user_id": user_id,
                    "call_sid": call_sid,
                    "to_number": phone_number,
                    "from_number": data.get("from_number", VOBIZ_VIRTUAL_NUMBER),
                    "transcript": transcript,
                    "status": "processing"
                }).execute()
                if res.data:
                    call_id = res.data[0]["id"]

        # 4. Trigger Automation Engine
        if call_id and user_id:
            from automation_engine import process_call_background
            print(f"[LIVEKIT WEBHOOK] Triggering background automation for {call_id} in {target_table}")
            asyncio.create_task(process_call_background(call_id, user_id, target_table))
        
        return {"status": "success", "call_id": str(call_id)}

    except Exception as e:
        print(f"[LIVEKIT WEBHOOK ERROR] {e}")
        import traceback
        traceback.print_exc()
        return {"status": "error", "message": str(e)}


if __name__ == "__main__":
    import logging
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("groq").setLevel(logging.WARNING)
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8028, log_level="warning", access_log=False)
