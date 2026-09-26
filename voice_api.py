"""
Voice Agent API
===============
Exposes agents as WebSocket endpoints for external applications.
Same STT→LLM→TTS pipeline as phone calls, minus telephony.

Endpoint:
  WSS /v1/voice/{agent_id}/ws
  Headers: X-API-Key: vk_live_...

Protocol (client → server):
  {"event": "audio", "payload": "<base64 PCM 16kHz 16-bit mono>"}
  {"event": "end"}  — signal end of user turn (optional, silence detection handles it)

Protocol (server → client):
  {"event": "audio", "payload": "<base64 PCM 24kHz 16-bit mono>"}
  {"event": "transcript", "role": "user", "text": "..."}
  {"event": "transcript", "role": "assistant", "text": "..."}
  {"event": "ready"}  — agent is connected and ready
  {"event": "error", "message": "..."}
"""

import os
import time
import json
import base64
import asyncio
import secrets
import traceback
from typing import Optional

import numpy as np
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, HTTPException, Depends, Request
from fastapi.responses import JSONResponse

from agent_groq import GroqAgent
from backend.supabase_client import supabase, supabase_adapter
from dependencies import get_current_user

voice_api_router = APIRouter()

GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
VOBIZ_INBOUND_RATE = float(os.environ.get("VOICE_API_RATE", os.environ.get("VOBIZ_INBOUND_RATE", "1.0")))


def _rms(pcm_bytes: bytes) -> float:
    if not pcm_bytes:
        return 0.0
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(samples ** 2)))


# ══════════════════════════════════════════════════════════════════════════════
# 1. API KEY MANAGEMENT
# ══════════════════════════════════════════════════════════════════════════════

def _generate_api_key() -> str:
    return "vk_live_" + secrets.token_urlsafe(32)


@voice_api_router.post("/api/agents/{agent_id}/voice-api/enable")
async def enable_voice_api(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    if agent.get("voice_api_key"):
        return {"api_key": agent["voice_api_key"], "endpoint": _get_endpoint(agent_id)}

    api_key = _generate_api_key()
    supabase_adapter.update_agent(agent_id, user.id, {"voice_api_key": api_key, "voice_api_enabled": True})
    return {"api_key": api_key, "endpoint": _get_endpoint(agent_id)}


@voice_api_router.post("/api/agents/{agent_id}/voice-api/disable")
async def disable_voice_api(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    supabase_adapter.update_agent(agent_id, user.id, {"voice_api_key": None, "voice_api_enabled": False})
    return {"status": "disabled"}


@voice_api_router.post("/api/agents/{agent_id}/voice-api/regenerate")
async def regenerate_voice_api_key(agent_id: str, user: dict = Depends(get_current_user)):
    agent = supabase_adapter.get_agent_by_id(agent_id, user.id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    api_key = _generate_api_key()
    supabase_adapter.update_agent(agent_id, user.id, {"voice_api_key": api_key})
    return {"api_key": api_key, "endpoint": _get_endpoint(agent_id)}


def _get_endpoint(agent_id: str) -> str:
    base = os.environ.get("BASE_URL", "https://zyphralabs.in")
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    return f"{ws_base}/v1/voice/{agent_id}/ws"


# ══════════════════════════════════════════════════════════════════════════════
# 2. VOICE AGENT WEBSOCKET
# ══════════════════════════════════════════════════════════════════════════════

@voice_api_router.websocket("/v1/voice/{agent_id}/ws")
async def voice_agent_ws(websocket: WebSocket, agent_id: str):
    """
    External voice agent WebSocket.
    Auth: pass API key as query param ?key=vk_live_... or header X-API-Key.
    Audio format: base64-encoded PCM 16kHz 16-bit mono.
    """
    # ── Auth ──────────────────────────────────────────────────────────────
    qp = websocket.query_params
    api_key = qp.get("key", "") or (websocket.headers.get("x-api-key", ""))

    if not api_key:
        await websocket.close(4001, "Missing API key")
        return

    # Look up agent by voice_api_key
    try:
        res = supabase.table("agents").select("*").eq("voice_api_key", api_key).eq("voice_api_enabled", True).execute()
        if not res.data:
            await websocket.close(4003, "Invalid API key")
            return
        agent_data = res.data[0]
        if agent_data["id"] != agent_id:
            await websocket.close(4003, "API key does not match agent")
            return
    except Exception as e:
        print(f"[VOICE API] Auth error: {e}")
        await websocket.close(4003, "Auth failed")
        return

    user_id = agent_data["user_id"]

    # ── Wallet check ─────────────────────────────────────────────────────
    try:
        balance = supabase_adapter.get_wallet_balance(user_id)
        if balance <= 0:
            await websocket.close(4002, "Insufficient balance")
            return
    except Exception:
        pass

    await websocket.accept()
    print(f"[VOICE API] Connected | agent={agent_data.get('name')} ({agent_id}) user={user_id}")

    # ── Build agent ──────────────────────────────────────────────────────
    agent: Optional[GroqAgent] = None
    start_time = time.time()
    inbound_buffer = bytearray()
    silence_frames = 0
    current_task = None

    SILENCE_THRESHOLD = 1000
    SILENCE_LIMIT_FRAMES = int(os.environ.get("SILENCE_LIMIT_FRAMES", "14"))
    MIN_AUDIO_BYTES = int(16000 * 2 * 0.3)

    try:
        # Load settings
        settings = supabase_adapter.get_app_options(user_id) or {}
        user_token = None
        try:
            user_token = supabase_adapter.get_google_tokens(user_id)
        except Exception:
            pass

        # Build prompt from agent config
        system_prompt = agent_data.get("system_prompt") or settings.get("system_instruction") or "You are a helpful AI voice assistant. Be concise."
        cal_enabled = agent_data.get("enable_calendar", False)
        if not cal_enabled and user_token:
            cal_enabled = True

        agent = GroqAgent(
            api_key=GROQ_KEY,
            phone=None,
            enable_calendar=cal_enabled,
            user_settings=settings,
            automation_rules=[],
            user_token=user_token,
            output_sample_rate=8000,
        )
        agent.update_system_prompt(system_prompt)

        if agent_data.get("voice_id"):
            settings["voice_id"] = agent_data["voice_id"]
            agent.user_settings = settings

        await agent.connect_stt()

        # Send ready signal
        await websocket.send_text(json.dumps({"event": "ready", "agent_name": agent_data.get("name", "")}))

        # ── Generate greeting ────────────────────────────────────────────
        greeting = await agent.generate_greeting()
        if greeting:
            await websocket.send_text(json.dumps({"event": "transcript", "role": "assistant", "text": greeting}))
            async for _, audio in agent.say(greeting):
                if audio:
                    payload = base64.b64encode(audio).decode()
                    await websocket.send_text(json.dumps({"event": "audio", "payload": payload}))
            await websocket.send_text(json.dumps({"event": "turn_end", "role": "assistant"}))

        # ── Main loop ────────────────────────────────────────────────────
        async def play_response(pcm_16k_bytes: bytes):
            nonlocal current_task
            user_text = ""
            agent_text = ""
            try:
                gen = agent.process_audio_stream(pcm_16k_bytes, pcm_16k_bytes=pcm_16k_bytes)
                async for chunk, audio in gen:
                    if isinstance(chunk, dict):
                        if chunk.get("control") == "end_call":
                            await websocket.send_text(json.dumps({"event": "end_call"}))
                            return
                    elif isinstance(chunk, str):
                        pass
                    if chunk and isinstance(chunk, dict) and chunk.get("user"):
                        user_text = chunk["user"]
                        await websocket.send_text(json.dumps({"event": "transcript", "role": "user", "text": user_text}))
                    if chunk and isinstance(chunk, dict) and chunk.get("agent"):
                        agent_text = chunk["agent"]
                        await websocket.send_text(json.dumps({"event": "transcript", "role": "assistant", "text": agent_text}))
                    if audio:
                        payload = base64.b64encode(audio).decode()
                        await websocket.send_text(json.dumps({"event": "audio", "payload": payload}))
            except asyncio.CancelledError:
                pass
            except Exception as e:
                if "close" not in str(e).lower():
                    print(f"[VOICE API] play_response error: {e}")
            finally:
                try:
                    await websocket.send_text(json.dumps({"event": "turn_end", "role": "assistant"}))
                except Exception:
                    pass

        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=0.05)
            except asyncio.TimeoutError:
                await asyncio.sleep(0.01)
                continue
            except WebSocketDisconnect:
                break
            except Exception:
                break

            try:
                msg = json.loads(raw)
            except Exception:
                continue

            event = msg.get("event", "")

            if event == "audio":
                payload_b64 = msg.get("payload", "")
                if not payload_b64:
                    continue

                pcm_16k = base64.b64decode(payload_b64)
                await agent.stream_audio(pcm_16k)
                rms = _rms(pcm_16k)

                if rms > SILENCE_THRESHOLD:
                    # Barge-in
                    if current_task and not current_task.done():
                        current_task.cancel()
                        try:
                            await websocket.send_text(json.dumps({"event": "interrupt"}))
                        except Exception:
                            pass

                if rms > 150:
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

                    avg_rms = _rms(pcm_chunk)
                    if avg_rms < 250:
                        continue

                    if current_task and not current_task.done():
                        continue
                    current_task = asyncio.create_task(play_response(pcm_chunk))
                elif silence_frames > SILENCE_LIMIT_FRAMES and len(inbound_buffer) > 0:
                    inbound_buffer = bytearray()
                    silence_frames = 0

            elif event == "end":
                # Client explicitly signals end of turn
                if len(inbound_buffer) > MIN_AUDIO_BYTES:
                    pcm_chunk = bytes(inbound_buffer)
                    inbound_buffer = bytearray()
                    silence_frames = 0
                    if current_task and not current_task.done():
                        current_task.cancel()
                    current_task = asyncio.create_task(play_response(pcm_chunk))

            elif event == "ping":
                await websocket.send_text(json.dumps({"event": "pong"}))

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[VOICE API] Fatal: {e}")
        traceback.print_exc()
    finally:
        if agent:
            await agent.disconnect_stt()

        duration_secs = max(1, int(time.time() - start_time))
        print(f"[VOICE API] Ended | agent={agent_id} duration={duration_secs}s")

        # ── Billing ──────────────────────────────────────────────────────
        if user_id:
            try:
                rate_per_sec = VOBIZ_INBOUND_RATE / 60.0
                cost = round(duration_secs * rate_per_sec, 3)
                if cost > 0:
                    supabase_adapter.deduct_wallet_balance(
                        user_id=user_id,
                        amount=cost,
                        metadata={
                            "action": "voice_api_usage",
                            "agent_id": agent_id,
                            "duration_secs": duration_secs,
                        },
                    )
            except Exception as e:
                print(f"[VOICE API] Billing error: {e}")

        # ── Log call ─────────────────────────────────────────────────────
        try:
            transcript_lines = []
            if agent:
                for x in agent.history:
                    if isinstance(x, dict) and x.get("content") and x.get("role") in ("user", "assistant"):
                        transcript_lines.append(f"{x['role']}: {x['content']}")
            full_transcript = "\n".join(transcript_lines) or "No conversation"

            supabase_adapter.log_call(
                user_id=user_id,
                direction="voice_api",
                call_sid=f"voice-{agent_id}-{int(start_time)}",
                from_number="voice_api",
                to_number=None,
                transcript=full_transcript,
                status="completed",
                system_prompt=agent_data.get("system_prompt", ""),
                metadata=json.dumps({"agent_id": agent_id, "source": "voice_api", "duration_secs": duration_secs}),
                agent_id=agent_id,
            )
        except Exception as e:
            print(f"[VOICE API] Log error: {e}")

        # ── Webhook ──────────────────────────────────────────────────────
        _webhook_url = agent_data.get("webhook_url", "") or ""
        if _webhook_url and agent:
            try:
                import httpx
                transcript_arr = []
                for x in agent.history:
                    if isinstance(x, dict) and x.get("content") and x.get("role") in ("user", "assistant"):
                        transcript_arr.append({"role": x["role"], "text": x["content"]})
                payload = {
                    "event": "call.completed",
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "call_id": f"voice-{agent_id}-{int(start_time)}",
                    "agent_id": agent_id,
                    "agent_name": agent_data.get("name", ""),
                    "direction": "voice_api",
                    "from": "voice_api_client",
                    "to": "agent",
                    "duration_secs": duration_secs,
                    "status": "completed",
                    "transcript": transcript_arr,
                    "raw_transcript": full_transcript,
                    "metadata": {"source": "voice_api", "language_detected": getattr(agent, "_detected_lang", "unknown")},
                }
                async with httpx.AsyncClient() as hc:
                    resp = await hc.post(_webhook_url, json=payload, timeout=10)
                    print(f"[VOICE API WEBHOOK] → {resp.status_code}")
            except Exception as e:
                print(f"[VOICE API WEBHOOK] Error: {e}")
