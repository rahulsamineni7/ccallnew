"""Sarvam AI Bulbul:v3 SOTA TTS integration for lowest-latency conversational telephony.
Streams native mu-law @ 8kHz over persistent WebSocket (bulbul:v3).
Zero audio transcoding overhead directly into Vobiz / telephony pipeline.
Supports English (en-IN), Telugu (te-IN), Hindi (hi-IN), and 11+ Indic languages.
"""
import os
import sys
import time
import json
import base64
import asyncio
import io
import wave
import httpx
import numpy as np

try:
    from smallest_tts import normalize_for_tts
except Exception:
    def normalize_for_tts(text: str) -> str:
        return text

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

DEFAULT_SARVAM_KEY = "REDACTED_SARVAM_KEY"
SARVAM_WS_BASE = "wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v3"
SARVAM_REST_URL = "https://api.sarvam.ai/text-to-speech"
DEFAULT_MODEL = "bulbul:v3"
DEFAULT_SPEAKER = "priya"
DEFAULT_PACE = 1.10

# Supported speakers for bulbul:v3
VALID_V3_SPEAKERS = {
    "aditya", "ritu", "ashutosh", "priya", "neha", "rahul", "pooja", "rohan",
    "simran", "kavya", "amit", "dev", "ishita", "shreya", "ratan", "varun",
    "manan", "sumit", "roopa", "kabir", "aayan", "shubh", "advait", "anand",
    "tanya", "tarun"
}

# Legacy speaker map (v2 -> v3)
SPEAKER_FALLBACKS = {
    "anushka": "shreya",
    "vidya": "priya",
    "arya": "kavya",
    "abhilash": "aditya",
    "manisha": "ritu"
}

LANG_CODE_MAP = {
    "te": "te-IN",
    "hi": "hi-IN",
    "en": "en-IN",
    "ta": "ta-IN",
    "kn": "kn-IN",
    "ml": "ml-IN",
    "mr": "mr-IN",
    "gu": "gu-IN",
    "pa": "pa-IN",
    "bn": "bn-IN",
    "or": "od-IN",
    "od": "od-IN",
    "ur": "hi-IN"
}

def sarvam_key() -> str:
    """Return the active Sarvam API key."""
    return (
        os.environ.get("SARVAM_TTS_API_KEY") or
        os.environ.get("SARVAM_API_KEY") or
        DEFAULT_SARVAM_KEY
    ).strip()

def sarvam_tts_enabled() -> bool:
    """Return True if Sarvam TTS is active. Enabled by default or via SARVAM_TTS=1."""
    flag = os.environ.get("SARVAM_TTS", "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    return bool(sarvam_key())

def sarvam_model() -> str:
    """Return the SOTA Sarvam TTS model name."""
    return (os.environ.get("SARVAM_TTS_MODEL") or DEFAULT_MODEL).strip()

def sarvam_speaker(voice_id: str = None) -> str:
    """Resolve and sanitize speaker name for Bulbul:v3."""
    v = (voice_id or os.environ.get("SARVAM_VOICE_ID") or os.environ.get("SARVAM_SPEAKER") or DEFAULT_SPEAKER).strip().lower()
    if v in VALID_V3_SPEAKERS:
        return v
    if v in SPEAKER_FALLBACKS:
        return SPEAKER_FALLBACKS[v]
    return DEFAULT_SPEAKER

def sarvam_pace() -> float:
    """Default speaking pace (1.0 to 1.15 is natural conversational pace)."""
    try:
        return float(os.environ.get("SARVAM_PACE", str(DEFAULT_PACE)))
    except Exception:
        return DEFAULT_PACE

VALID_SARVAM_LANGS = {
    "as-IN", "bn-IN", "brx-IN", "doi-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN",
    "kas-IN", "kok-IN", "mai-IN", "ml-IN", "mni-IN", "mr-IN", "ne-IN", "od-IN",
    "pa-IN", "sa-IN", "sat-IN", "sd-IN", "ta-IN", "te-IN", "ur-IN"
}

def normalize_lang_code(lang: str = None) -> str:
    """Map 2-letter, 5-letter, or arbitrary language code (e.g. en-US -> en-IN, te -> te-IN)."""
    if not lang:
        return "en-IN"
    clean_lang = str(lang).strip().replace("_", "-")
    for v in VALID_SARVAM_LANGS:
        if clean_lang.lower() == v.lower():
            return v
    prefix = clean_lang[:2].lower()
    return LANG_CODE_MAP.get(prefix, "en-IN")

def detect_script_lang(text: str, fallback_lang: str = "en-IN") -> str:
    """Auto-detect appropriate Sarvam language code from Unicode script in text."""
    if not text:
        return normalize_lang_code(fallback_lang)
    if any('\u0C00' <= c <= '\u0C7F' for c in text):
        return "te-IN"
    if any('\u0900' <= c <= '\u097F' for c in text):
        return "hi-IN"
    if any('\u0B80' <= c <= '\u0BFF' for c in text):
        return "ta-IN"
    if any('\u0C80' <= c <= '\u0CFF' for c in text):
        return "kn-IN"
    if any('\u0D00' <= c <= '\u0D7F' for c in text):
        return "ml-IN"
    # If no specific Indic script characters found, respect active conversation language
    return normalize_lang_code(fallback_lang)

def _is_ws_open(ws) -> bool:
    """Check if websockets connection is alive across all versions of websockets."""
    if ws is None:
        return False
    if hasattr(ws, "state"):
        try:
            return ws.state == 1 or getattr(ws.state, "name", "").upper() == "OPEN"
        except Exception:
            pass
    if hasattr(ws, "closed"):
        return not ws.closed
    return False

# Persistent HTTP client for REST pre-generation
_REST_CLIENT = httpx.Client(
    timeout=httpx.Timeout(8.0, connect=2.5),
    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20)
)

def sarvam_tts_sync(
    text: str,
    lang_code: str = "en-IN",
    speaker: str = None,
    pace: float = None,
    timeout: float = 6.0
) -> bytes:
    """
    Synchronous REST synthesis for Bulbul:v3 with native 8kHz PCM -> mu-law conversion.
    Ideal for greeting pre-generation or instant synchronous fallbacks.
    """
    if not text or not text.strip():
        return b""
    text = normalize_for_tts(text)
    if not text or not text.strip():
        return b""
    key = sarvam_key()
    if not key:
        return b""

    lang = detect_script_lang(text, lang_code)
    spk = sarvam_speaker(speaker)
    model = sarvam_model()
    eff_pace = pace if pace is not None else sarvam_pace()

    headers = {
        "api-subscription-key": key,
        "Content-Type": "application/json"
    }
    payload = {
        "inputs": [text.strip()],
        "target_language_code": lang,
        "speaker": spk,
        "pace": eff_pace,
        "speech_sample_rate": 8000,
        "enable_preprocessing": True,
        "model": model
    }

    try:
        t0 = time.perf_counter()
        resp = _REST_CLIENT.post(SARVAM_REST_URL, headers=headers, json=payload, timeout=timeout)
        if resp.status_code != 200:
            print(f"[SARVAM-REST] HTTP {resp.status_code}: {resp.text[:120]}")
            return b""
        data = resp.json()
        audios = data.get("audios", [])
        if not audios:
            return b""
        raw_audio = base64.b64decode(audios[0])
        # Decode WAV container to get raw 16-bit PCM @ 8kHz
        if raw_audio.startswith(b"RIFF"):
            with wave.open(io.BytesIO(raw_audio), "rb") as wf:
                pcm_bytes = wf.readframes(wf.getnframes())
                sampwidth = wf.getsampwidth()
                mulaw_bytes = _lin2ulaw(pcm_bytes) if sampwidth == 2 else raw_audio
        else:
            mulaw_bytes = _lin2ulaw(raw_audio)

        dt = (time.perf_counter() - t0) * 1000
        safe_text = text[:35].encode("ascii", "replace").decode("ascii")
        print(f"[SARVAM-REST] Generated {len(mulaw_bytes)}B mulaw in {dt:.1f}ms for: {safe_text!r}")
        return mulaw_bytes
    except Exception as e:
        print(f"[SARVAM-REST] Error: {e}")
        return b""


class SarvamTTS:
    """
    Per-call Sarvam AI SOTA TTS client with persistent, warm WebSocket streaming.
    - Model: bulbul:v3
    - Wire Format: audio/mulaw @ 8kHz (Zero transcoding directly to telephony)
    - Sub-250ms TTFT
    """

    def __init__(self, speaker: str = None):
        self.speaker = sarvam_speaker(speaker)
        self._ws = None
        self._current_lang = None
        self._current_speaker = None
        self._current_pace = None
        self._lock = asyncio.Lock()
        self.last_error = None
        self._last_used = time.time()

    async def _ensure_ws(self):
        """Ensure an active, authenticated, warm WebSocket connection to Sarvam."""
        if _is_ws_open(self._ws):
            return self._ws

        try:
            import websockets
        except ImportError as e:
            self.last_error = f"missing websockets: {e}"
            return None

        key = sarvam_key()
        if not key:
            self.last_error = "no sarvam api key"
            return None

        url = SARVAM_WS_BASE
        try:
            t0 = time.perf_counter()
            self._ws = await websockets.connect(
                url,
                additional_headers={"Api-Subscription-Key": key},
                open_timeout=3.5
            )
            self._current_lang = None
            self._current_speaker = None
            self._current_pace = None
            self._last_used = time.time()
            conn_ms = (time.perf_counter() - t0) * 1000
            print(f"[SARVAM-TTS] Persistent WS connected in {conn_ms:.1f}ms (model={sarvam_model()}, speaker={self.speaker})")
            return self._ws
        except Exception as e:
            self.last_error = str(e)
            print(f"[SARVAM-TTS] WS connect error: {e}")
            self._ws = None
            return None

    async def stream_mulaw(
        self,
        text: str,
        *,
        lang_code: str = None,
        speaker: str = None,
        pace: float = None
    ):
        """
        Yield raw native mu-law 8kHz audio chunks for `text` using persistent Sarvam WebSocket.
        Streams audio chunks as they arrive from Sarvam (TTFT < 250ms).
        """
        if not text or not text.strip():
            return
        text = normalize_for_tts(text)
        if not text or not text.strip():
            return

        key = sarvam_key()
        if not key:
            return

        target_lang = detect_script_lang(text, lang_code)
        target_spk = sarvam_speaker(speaker or self.speaker)
        eff_pace = pace if pace is not None else sarvam_pace()

        async with self._lock:
            ws = await self._ensure_ws()
            if not ws:
                # Fast REST fallback if WebSocket connection failed
                mulaw_aud = await asyncio.to_thread(
                    sarvam_tts_sync, text, target_lang, target_spk, eff_pace, 5.0
                )
                if mulaw_aud:
                    yield mulaw_aud
                return

            try:
                # Dynamically reconfigure if language, speaker, or pace changed
                if (
                    self._current_lang != target_lang or
                    self._current_speaker != target_spk or
                    self._current_pace != eff_pace
                ):
                    cfg = {
                        "type": "config",
                        "data": {
                            "model": sarvam_model(),
                            "target_language_code": target_lang,
                            "speaker": target_spk,
                            "speech_sample_rate": 8000,
                            "output_audio_codec": "mulaw",
                            "enable_preprocessing": True,
                            "pace": eff_pace
                        }
                    }
                    await ws.send(json.dumps(cfg))
                    self._current_lang = target_lang
                    self._current_speaker = target_spk
                    self._current_pace = eff_pace

                t_send = time.perf_counter()
                await ws.send(json.dumps({"type": "text", "data": {"text": text.strip()}}))
                await ws.send(json.dumps({"type": "flush"}))

                first_chunk = True
                chunks_received = 0

                while True:
                    try:
                        # 3.5s timeout for initial chunk, 0.35s after streaming has started
                        timeout = 3.5 if first_chunk else 0.35
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
                        if isinstance(raw_msg, str):
                            msg = json.loads(raw_msg)
                            mtype = msg.get("type")
                            if mtype == "audio":
                                b64 = msg.get("data", {}).get("audio", "")
                                if b64:
                                    raw_chunk = base64.b64decode(b64)
                                    if raw_chunk:
                                        if first_chunk:
                                            ttft = (time.perf_counter() - t_send) * 1000
                                            print(f"[SARVAM-TTS] TTFT: {ttft:.1f}ms for: {text[:50]!r} (spk={target_spk}, lang={target_lang})")
                                            first_chunk = False
                                        chunks_received += 1
                                        yield raw_chunk
                            elif mtype == "event":
                                if msg.get("data", {}).get("event_type") == "final":
                                    break
                            elif mtype == "error":
                                err_msg = msg.get("data", {}).get("message")
                                print(f"[SARVAM-TTS] WS stream error msg: {err_msg}")
                                break
                    except asyncio.TimeoutError:
                        # End of audio stream for this flush
                        break

                self._last_used = time.time()
                if chunks_received == 0:
                    # If WebSocket yielded zero chunks, trigger instant REST fallback
                    print(f"[SARVAM-TTS] Zero chunks received over WS — attempting REST fallback")
                    mulaw_aud = await asyncio.to_thread(
                        sarvam_tts_sync, text, target_lang, target_spk, eff_pace, 5.0
                    )
                    if mulaw_aud:
                        yield mulaw_aud

            except asyncio.CancelledError:
                print(f"[SARVAM-TTS] Stream cancelled mid-generation — closing WS to purge stale audio buffer")
                try:
                    if self._ws:
                        await self._ws.close()
                except Exception:
                    pass
                self._ws = None
                self._current_lang = None
                self._current_speaker = None
                self._current_pace = None
                raise
            except Exception as e:
                print(f"[SARVAM-TTS] WS stream error: {e} — resetting socket & attempting REST fallback")
                self.last_error = str(e)
                try:
                    if self._ws:
                        await self._ws.close()
                except Exception:
                    pass
                self._ws = None

                # Fallback to REST
                mulaw_aud = await asyncio.to_thread(
                    sarvam_tts_sync, text, target_lang, target_spk, eff_pace, 5.0
                )
                if mulaw_aud:
                    yield mulaw_aud

    async def reset(self):
        """Immediately close WebSocket and purge all in-flight audio buffers on interruption."""
        async with self._lock:
            if self._ws:
                try:
                    await self._ws.close()
                except Exception:
                    pass
                self._ws = None
            self._current_lang = None
            self._current_speaker = None
            self._current_pace = None

    async def aclose(self):
        """Cleanly close persistent WebSocket connection at call termination."""
        await self.reset()
