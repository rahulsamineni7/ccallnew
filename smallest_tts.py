"""Smallest.ai Lightning TTS integration for ultra-low latency conversational telephony.
Streams PCM @ 8kHz over WebSocket / REST and converts to mu-law 8kHz via lin2ulaw.
Supports English, Hindi, Telugu, and Indic code-mixed speech with persistent WebSocket streaming.
"""
import os
import time
import json
import base64
import asyncio
import requests
import numpy as np

try:
    import audioop
    def _lin2ulaw(pcm_bytes: bytes) -> bytes:
        if len(pcm_bytes) % 2 != 0:
            pcm_bytes = pcm_bytes[:-1]
        return audioop.lin2ulaw(pcm_bytes, 2)
except ImportError:
    def _lin2ulaw(data: bytes) -> bytes:
        if len(data) % 2 != 0:
            data = data[:-1]
        if not data:
            return b""
        BIAS = 0x84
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

SMALLEST_WS_URL = "wss://api.smallest.ai/waves/v1/tts/live"
SMALLEST_REST_URL = "https://api.smallest.ai/waves/v1/lightning-v3.1/get_speech"
DEFAULT_VOICE_ID = "manohar"

_SMALLEST_HTTP_SESSION = requests.Session()
_smallest_adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
_SMALLEST_HTTP_SESSION.mount("https://", _smallest_adapter)


def smallest_tts_enabled() -> bool:
    """True by default when SMALLEST_API_KEY is present or SMALLEST_TTS=1."""
    if os.environ.get("SMALLEST_TTS", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    return bool(smallest_key())


def smallest_key() -> str:
    return (os.environ.get("SMALLEST_API_KEY") or os.environ.get("SMALLESTAI_API_KEY") or "REDACTED_SARVAM_KEY").strip()


def smallest_model() -> str:
    return (os.environ.get("SMALLEST_MODEL") or "lightning_v3.1").strip()


def smallest_voice_id() -> str:
    return (os.environ.get("SMALLEST_VOICE_ID") or DEFAULT_VOICE_ID).strip()


def sanitize_smallest_voice_id(vid: str = None) -> str:
    if not vid:
        return smallest_voice_id()
    v = str(vid).strip().lower()
    if "-" in v or len(v) >= 30 or "88cac" in v:
        return smallest_voice_id()
    return v


def smallest_speed() -> float:
    """Default speaking speed for Smallest.ai TTS (0.85 for relaxed, natural, clear pace)."""
    try:
        return float(os.environ.get("SMALLEST_TTS_SPEED", "0.85").strip())
    except (ValueError, TypeError):
        return 0.85


import re

def normalize_for_tts(text: str) -> str:
    if not text:
        return ""
    # 1. Expand English Doctor abbreviation
    text = re.sub(r'\bDr\.(?=\s|[A-Z]|$)', 'Doctor ', text)
    text = re.sub(r'\bDr\b', 'Doctor', text)
    
    # 1b. Expand Hindi / Devanagari Doctor abbreviation
    text = re.sub(r'डॉ\.(?=\s|[\u0900-\u097F]|$)', 'डॉक्टर ', text)
    text = re.sub(r'डॉ(?=\s+[\u0900-\u097F])', 'डॉक्टर ', text)
    text = re.sub(r'डा\.(?=\s|[\u0900-\u097F]|$)', 'डॉक्टर ', text)
    text = re.sub(r'डा(?=\s+[\u0900-\u097F])', 'डॉक्टर ', text)

    # 1c. Expand Telugu Doctor abbreviation
    text = re.sub(r'డా\.(?=\s|[\u0C00-\u0C7F]|$)', 'డాక్టర్ ', text)
    text = re.sub(r'డా(?=\s+[\u0C00-\u0C7F])', 'డాక్టర్ ', text)

    # 1d. Other common titles
    text = re.sub(r'\bMr\.(?=\s|[A-Z]|$)', 'Mister ', text)
    text = re.sub(r'\bMrs\.(?=\s|[A-Z]|$)', 'Missus ', text)
    text = re.sub(r'\bMs\.(?=\s|[A-Z]|$)', 'Miss ', text)
    text = re.sub(r'\bProf\.(?=\s|[A-Z]|$)', 'Professor ', text)
    text = re.sub(r'प्रो\.(?=\s|[\u0900-\u097F]|$)', 'प्रोफेसर ', text)
    text = re.sub(r'ప్రొ\.(?=\s|[\u0C00-\u0C7F]|$)', 'ప్రొఫెసర్ ', text)
    text = re.sub(r'శ్రీ\.(?=\s|[\u0C00-\u0C7F]|$)', 'శ్రీ ', text)
    text = re.sub(r'श्री\.(?=\s|[\u0900-\u097F]|$)', 'श्री ', text)

    # 2. Expand initials with dots so TTS doesn't pause or spell them slowly:
    # "A.N." or "A. N." or "A.N" -> "A N"
    # "M." or "M. " -> "M "
    text = re.sub(r'\b([A-Za-z])\s*\.\s*([A-Za-z])\s*\.', r'\1 \2', text)
    text = re.sub(r'\b([A-Za-z])\s*\.\s*([A-Za-z])\b', r'\1 \2', text)
    text = re.sub(r'\b([A-Za-z])\.(?=\s|[A-Z]|\b)', r'\1', text)
    
    # 3. Clean up parentheticals (e.g. "(Gynecology)" -> "Gynecology")
    text = text.replace("(", "").replace(")", "")
    
    # 4. Phonetic pronunciations for proper nouns
    text = re.sub(r'\bKokapet\b', 'Koka-pet', text, flags=re.IGNORECASE)
    text = re.sub(r'\bTiffinette\b', 'Tiffin-ette', text, flags=re.IGNORECASE)
    
    # 4b. Deduplicate repeated AM/PM tokens (e.g. "4:00 PM PM" -> "4:00 PM", "PM PM" -> "PM")
    text = re.sub(r'\b(pm|am|పీఎం|ఏఎం|పిఎం|पीएम|एएम)\s+\1\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'(\b\d{1,2}(?::\d{2})?\s*(?:am|pm))\s+(?:am|pm)\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'(\b\d{1,2}(?::\d{2})?\s*(?:am|pm))\s*[,.-]?\s*(?:am|pm)\b', r'\1', text, flags=re.IGNORECASE)
    text = re.sub(r'\b(pm\s*pm|am\s*am)\b', lambda m: m.group(0)[:2], text, flags=re.IGNORECASE)

    # 5. Clean extra spaces
    return re.sub(r'\s+', ' ', text).strip()


def smallest_tts_sync(text: str, voice_id: str = None, *, timeout: float = 4.0) -> bytes:
    """Synthesize text via Smallest.ai REST API and return raw mu-law 8kHz bytes."""
    key = smallest_key()
    text = normalize_for_tts(text)
    if not key or not text or not text.strip():
        return b""
    vid = sanitize_smallest_voice_id(voice_id)

    payload = {
        "text": text.strip(),
        "voice_id": vid,
        "sample_rate": 8000,
        "speed": smallest_speed(),
        "add_wav_header": False
    }

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json"
    }

    try:
        resp = _SMALLEST_HTTP_SESSION.post(
            SMALLEST_REST_URL,
            json=payload,
            headers=headers,
            timeout=timeout
        )
        if resp.status_code != 200:
            print(f"[SMALLEST-TTS] REST synthesis HTTP {resp.status_code}: {resp.text[:120]}")
            return b""
        pcm_data = resp.content
        if not pcm_data:
            return b""
        return _lin2ulaw(pcm_data)
    except Exception as e:
        print(f"[SMALLEST-TTS] REST synthesis error: {e}")
        return b""


class SmallestTTS:
    """Per-call Smallest.ai TTS client with persistent, warm WebSocket streaming."""

    def __init__(self, voice_id: str = None):
        self.voice_id = sanitize_smallest_voice_id(voice_id)
        self._ws = None
        self._lock = asyncio.Lock()
        self.last_error = None
        self._last_used = time.time()

    def _is_connected(self) -> bool:
        if self._ws is None:
            return False
        try:
            # websockets >= 10.0
            if hasattr(self._ws, "closed") and self._ws.closed:
                return False
            if hasattr(self._ws, "state") and str(self._ws.state).lower() not in ("open", "state.open"):
                return False
            return True
        except Exception:
            return False

    async def _ensure_ws(self):
        if self._is_connected():
            return self._ws

        try:
            import websockets
        except Exception as e:
            self.last_error = f"missing websockets dependency: {e}"
            return None

        key = smallest_key()
        if not key:
            self.last_error = "no api key"
            return None

        model = smallest_model()
        uri = f"{SMALLEST_WS_URL}?model={model}&api_key={key}"
        try:
            t0 = time.perf_counter()
            try:
                ws = await websockets.connect(
                    uri,
                    additional_headers={"Authorization": f"Bearer {key}"},
                    max_size=None,
                    open_timeout=3.5
                )
            except TypeError:
                ws = await websockets.connect(
                    uri,
                    max_size=None,
                    open_timeout=3.5
                )
            self._ws = ws
            self._last_used = time.time()
            conn_ms = (time.perf_counter() - t0) * 1000
            print(f"[SMALLEST-TTS] Persistent WS connected in {conn_ms:.1f}ms (voice={self.voice_id})")
            return self._ws
        except Exception as e:
            self.last_error = f"ws connect failed: {e}"
            print(f"[SMALLEST-TTS] WS connect error: {e}")
            self._ws = None
            return None

    async def stream_mulaw(self, text: str, *, speed: float = None):
        """Yield raw mu-law 8kHz audio chunks for `text` using persistent Smallest.ai WebSocket."""
        text = normalize_for_tts(text)
        if not text or not text.strip():
            return

        key = smallest_key()
        if not key:
            return

        eff_speed = speed if speed is not None else smallest_speed()

        async with self._lock:
            ws = await self._ensure_ws()
            if not ws:
                # Fallback to fast keep-alive REST if WebSocket cannot connect
                pcm_or_mulaw = await asyncio.to_thread(smallest_tts_sync, text, self.voice_id)
                if pcm_or_mulaw:
                    yield pcm_or_mulaw
                return

            payload = {
                "text": text.strip(),
                "voice_id": self.voice_id,
                "sample_rate": 8000,
                "speed": eff_speed,
                "add_wav_header": False
            }

            try:
                t0 = time.perf_counter()
                await ws.send(json.dumps(payload))
                first_chunk = True

                while True:
                    try:
                        recv_timeout = 3.5 if first_chunk else 0.35
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=recv_timeout)
                        if isinstance(raw_msg, str):
                            msg = json.loads(raw_msg)
                            status = msg.get("status")
                            data = msg.get("data")

                            if isinstance(data, dict):
                                audio_b64 = data.get("audio")
                                if audio_b64:
                                    pcm_chunk = base64.b64decode(audio_b64)
                                    mulaw_chunk = _lin2ulaw(pcm_chunk)
                                    if mulaw_chunk:
                                        if first_chunk:
                                            ttft = (time.perf_counter() - t0) * 1000
                                            clean_preview = text[:35].encode('ascii', 'replace').decode('ascii')
                                            print(f"[SMALLEST-TTS] TTFT: {ttft:.1f}ms for: {clean_preview!r}")
                                            first_chunk = False
                                        yield mulaw_chunk

                            if status == "complete" or msg.get("is_final") or msg.get("type") == "done":
                                break
                    except asyncio.TimeoutError:
                        break
                self._last_used = time.time()
            except asyncio.CancelledError:
                print(f"[SMALLEST-TTS] Stream cancelled mid-generation — closing WS to purge stale audio buffer")
                try:
                    if self._ws:
                        await self._ws.close()
                except Exception:
                    pass
                self._ws = None
                raise
            except Exception as e:
                print(f"[SMALLEST-TTS] Persistent WS error during stream: {e} — resetting socket & falling back to REST")
                self.last_error = str(e)
                try:
                    if self._ws:
                        await self._ws.close()
                except Exception:
                    pass
                self._ws = None

                # Instant REST fallback for this chunk
                pcm_or_mulaw = await asyncio.to_thread(smallest_tts_sync, text, self.voice_id)
                if pcm_or_mulaw:
                    yield pcm_or_mulaw

    async def reset(self):
        """Immediately close WebSocket and purge all in-flight audio buffers on interruption."""
        async with self._lock:
            if self._ws:
                try:
                    await self._ws.close()
                except Exception:
                    pass
                self._ws = None

    async def aclose(self):
        """Cleanly close persistent WebSocket connection at call end."""
        await self.reset()
