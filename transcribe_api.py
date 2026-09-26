"""
Real-time Voice Transcription API
==================================
WhisperFlow-style live transcription: mic → Sarvam STT → Groq cleanup → polished text.

Endpoint:
  WSS /v1/transcribe/ws
  GET /transcribe  (frontend page)

Protocol (client → server):
  {"event": "audio", "payload": "<base64 PCM 16kHz 16-bit mono>"}
  {"event": "end_turn"}  — flush current buffer and get cleaned text
  {"event": "stop"}  — end session

Protocol (server → client):
  {"event": "partial", "text": "..."}  — raw STT partial (live as-you-speak)
  {"event": "final", "raw": "...", "clean": "..."}  — cleaned sentence
  {"event": "ready"}
  {"event": "error", "message": "..."}
"""

import os
import json
import base64
import asyncio
import time
import queue
import re

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from groq import AsyncGroq
from sarvamai import SarvamAI

transcribe_router = APIRouter()

GROQ_KEY = os.environ.get("GROQ_API_KEY", "")
SARVAM_KEY = os.environ.get("SARVAM_API_KEY", "")


async def _clean_text(client: AsyncGroq, raw_text: str) -> str:
    """Use Groq LLM to add punctuation, fix grammar, and clean up raw STT output."""
    if not raw_text or len(raw_text.strip()) < 3:
        return raw_text.strip()
    try:
        resp = await client.chat.completions.create(extra_body={"reasoning_format": "hidden", "reasoning_effort": "low"}, 
            model="llama-3.3-70b-versatile",
            messages=[{
                "role": "user",
                "content": (
                    "Clean up this speech-to-text transcript. Add proper punctuation, "
                    "capitalization, and fix obvious speech-to-text errors. Keep the exact "
                    "meaning and words — only fix formatting. If it's in a non-English language, "
                    "keep it in that language. Return ONLY the cleaned text, nothing else.\n\n"
                    f"Raw transcript: {raw_text}"
                ),
            }],
            temperature=0,
            max_tokens=500,
        )
        cleaned = resp.choices[0].message.content.strip()
        if cleaned.startswith('"') and cleaned.endswith('"'):
            cleaned = cleaned[1:-1]
        return cleaned
    except Exception as e:
        print(f"[TRANSCRIBE] Clean error: {e}")
        return raw_text.strip()


@transcribe_router.websocket("/v1/transcribe/ws")
async def transcribe_ws(websocket: WebSocket):
    """Real-time transcription WebSocket. No auth required (public tool)."""
    await websocket.accept()

    groq_client = AsyncGroq(api_key=GROQ_KEY)
    sarvam_ws = None
    sarvam_ctx = None
    sarvam_connected = False
    transcript_queue = queue.Queue()
    receiver_task = None
    accumulator = ""

    def _recv_one():
        if sarvam_ws:
            try:
                return sarvam_ws.recv()
            except Exception as e:
                raise e
        return None

    async def _receive_loop():
        nonlocal sarvam_connected
        while sarvam_connected and sarvam_ws:
            try:
                response = await asyncio.to_thread(_recv_one)
                if response and hasattr(response, "data") and response.data:
                    transcript = response.data.transcript
                    if transcript and transcript.strip():
                        transcript_queue.put(transcript.strip())
            except Exception as e:
                if sarvam_connected:
                    err_str = str(e).lower()
                    if "no close frame" not in err_str and "connection closed" not in err_str:
                        print(f"[TRANSCRIBE] Sarvam receive error: {e}")
                break

    try:
        # Connect Sarvam STT
        client = SarvamAI(api_subscription_key=SARVAM_KEY)
        sarvam_ctx = client.speech_to_text_streaming.connect(
            language_code="unknown",
            model=os.environ.get("SARVAM_STT_MODEL", "saaras:v4"),
            mode="transcribe",
            sample_rate="16000",
            input_audio_codec="pcm_s16le",
        )
        sarvam_ws = sarvam_ctx.__enter__()
        sarvam_connected = True
        receiver_task = asyncio.create_task(_receive_loop())

        await websocket.send_text(json.dumps({"event": "ready"}))
        print("[TRANSCRIBE] Session started")

        partial_buffer = ""
        last_partial_time = time.time()

        while True:
            try:
                raw = await asyncio.wait_for(websocket.receive_text(), timeout=0.1)
            except asyncio.TimeoutError:
                # Check for new transcripts from Sarvam
                new_text = []
                while not transcript_queue.empty():
                    try:
                        t = transcript_queue.get_nowait()
                        new_text.append(t)
                    except queue.Empty:
                        break
                if new_text:
                    partial = " ".join(new_text)
                    partial_buffer += (" " + partial if partial_buffer else partial)
                    await websocket.send_text(json.dumps({
                        "event": "partial",
                        "text": partial_buffer,
                    }))
                    last_partial_time = time.time()

                # Auto-flush after 2s of silence with content
                if partial_buffer and (time.time() - last_partial_time) > 2.0:
                    raw_text = partial_buffer.strip()
                    partial_buffer = ""
                    if raw_text and len(raw_text) >= 3:
                        cleaned = await _clean_text(groq_client, raw_text)
                        accumulator += (" " + cleaned if accumulator else cleaned)
                        await websocket.send_text(json.dumps({
                            "event": "final",
                            "raw": raw_text,
                            "clean": cleaned,
                            "full_text": accumulator,
                        }))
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
                # Stream to Sarvam
                if sarvam_connected and sarvam_ws:
                    try:
                        audio_b64 = base64.b64encode(pcm_16k).decode("utf-8")
                        await asyncio.to_thread(
                            sarvam_ws.transcribe,
                            audio=audio_b64,
                            encoding="audio/wav",
                            sample_rate=16000,
                        )
                    except Exception as e:
                        print(f"[TRANSCRIBE] Stream error: {e}")
                        sarvam_connected = False

            elif event == "end_turn":
                # Flush whatever is in the buffer
                # Drain remaining from queue
                await asyncio.sleep(0.5)
                while not transcript_queue.empty():
                    try:
                        t = transcript_queue.get_nowait()
                        partial_buffer += (" " + t if partial_buffer else t)
                    except queue.Empty:
                        break

                raw_text = partial_buffer.strip()
                partial_buffer = ""
                if raw_text and len(raw_text) >= 3:
                    cleaned = await _clean_text(groq_client, raw_text)
                    accumulator += (" " + cleaned if accumulator else cleaned)
                    await websocket.send_text(json.dumps({
                        "event": "final",
                        "raw": raw_text,
                        "clean": cleaned,
                        "full_text": accumulator,
                    }))
                else:
                    await websocket.send_text(json.dumps({
                        "event": "final",
                        "raw": "",
                        "clean": "",
                        "full_text": accumulator,
                    }))

            elif event == "clear":
                accumulator = ""
                partial_buffer = ""
                await websocket.send_text(json.dumps({"event": "cleared"}))

            elif event == "stop":
                break

            elif event == "ping":
                await websocket.send_text(json.dumps({"event": "pong"}))

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[TRANSCRIBE] Fatal: {e}")
        import traceback
        traceback.print_exc()
    finally:
        sarvam_connected = False
        if receiver_task:
            receiver_task.cancel()
            try:
                await receiver_task
            except (asyncio.CancelledError, Exception):
                pass
        if sarvam_ctx:
            try:
                sarvam_ctx.__exit__(None, None, None)
            except Exception:
                pass
        print("[TRANSCRIBE] Session ended")
