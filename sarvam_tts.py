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
    from tts_normalizer import normalize_for_tts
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
SARVAM_WS_BASE = "wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v4-flash"
SARVAM_REST_URL = "https://api.sarvam.ai/text-to-speech"
DEFAULT_MODEL = "bulbul:v4-flash"
DEFAULT_SPEAKER = "kavitha_te_conversation"
DEFAULT_PACE = 1.08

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

# Supported speakers for bulbul:v4-flash
VALID_V4_SPEAKERS = {
    "aayan_hi_conversational", "amit_hi_conversational", "ashutosh_hi_conversational",
    "kabir_hi_conversational", "kavya_hi_conversational", "manan_hi_conversational",
    "rahul_hi_conversational", "sumit_hi_conversational", "kangkana_as_conversational",
    "mouchumi_as_conversational", "arnab_bn_conversation", "roopa_bn_conversational",
    "aditi_en_stories", "aparna_en_companion", "aparna_en_edtech", "ashwin_en_sports",
    "ashwin_en_sports_energetic", "chandrika_en_stories", "dev_en_recovery",
    "dev_en_conversational", "deven_en_conversation", "ishita_en_customer",
    "ishita_en_medical", "ishita_en_numbers", "ishita_en_social", "ishita_en_stories",
    "kalpit_en_edtech", "nachiket_en_ads", "neha_en_customer", "neha_en_latenight",
    "nupur_en_kids", "ojas_en_social", "ritu_en_edtech", "ritu_en_latenight",
    "ritu_en_medical", "ritu_en_reels", "rohan_en_recovery", "roopa_en_conversational",
    "rustom_en_suspense", "sanchita_en_companion", "sanchita_en_insurance",
    "sanchita_en_recovery", "sanchita_en_market", "sanchita_en_social",
    "shabana_en_edtech", "shalini_en_companion", "shalini_en_customer",
    "shubh_en_narration", "shubh_en_numbers", "shubh_en_ads", "shubh_en_recovery",
    "shubh_en_audiobook", "shubh_en_narration_gentle", "shubh_en_sports",
    "simran_en_narration", "simran_en_automobile", "simran_en_conversation",
    "simran_en_customer", "simran_en_edtech", "simran_en_edtech_bot",
    "simran_en_sales", "simran_en_recovery", "simran_en_ads", "simran_en_therapist",
    "sunny_en_social", "varun_en_ads", "varun_en_suspense", "zarina_en_conversation",
    "ishita_enhi_companion", "ishita_enhi_customer", "ishita_enhi_customer_expressive",
    "sanchita_enhi_companion", "shalini_enhi_companion", "shalini_enhi_customer",
    "shubh_enhi_companion", "shubh_enhi_ads", "shubh_enhi_banking",
    "simran_enhi_companion", "simran_enhi_customer", "simran_enhi_banking_expressive",
    "sunny_enhi_customer", "bhavik_gu_conversation", "pooja_gu_conversational",
    "pooja_gu_customer", "aditya_hi_conversational", "aditya_hi_sales",
    "anand_hi_documentary", "anand_hi_news", "aparna_hi_customer", "aparna_hi_kyc",
    "ashok_hi_character", "ashok_hi_news", "chhavi_hi_kids", "ishita_hi_ads",
    "ishita_hi_edtech", "ishita_hi_banking", "ishita_hi_ads_informal",
    "ishita_hi_devotional", "ishita_hi_numbers", "ishita_hi_social", "kunal_hi_kids",
    "mahesh_hi_documentary", "mani_hi_devotional", "mani_hi_conversational",
    "mohit_hi_conversational", "nachiket_hi_devotional", "priya_hi_recovery",
    "ratan_hi_latenight", "ratan_hi_customer_expressive", "ratan_hi_documentary",
    "ratan_hi_devotional", "ratan_hi_recovery", "ratan_hi_social", "ratan_hi_sports",
    "ratan_hi_latenight_warm", "rehan_hi_social", "ritu_hi_customer_utility",
    "ritu_hi_kids", "ritu_hi_conversation", "ritu_hi_customer", "ritu_hi_edtech",
    "ritu_hi_ads_formal", "ritu_hi_banking", "ritu_hi_ads_informal",
    "ritu_hi_insurance", "ritu_hi_edtech_bot", "ritu_hi_medical", "ritu_hi_sales",
    "ritu_hi_reels", "ritu_hi_social", "ritu_hi_customer_warm",
    "ritu_hi_social_lively", "roopa_hi_companion", "roopa_hi_narration",
    "roopa_hi_recovery", "roopa_hi_market", "roopa_hi_conversational",
    "sanchita_hi_assistant", "sanchita_hi_edtech", "sanchita_hi_banking",
    "sanchita_hi_feedback", "sanchita_hi_ads_formal", "sanchita_hi_ads_informal",
    "sanchita_hi_interview", "sanchita_hi_romantic", "sanchita_hi_market",
    "sanchita_hi_social", "sanchita_hi_kyc", "sarika_hi_conversation",
    "shalini_hi_companion", "shalini_hi_social", "shreya_hi_conversational",
    "shreya_hi_news", "shruti_hi_edtech", "shubh_hi_customer", "shubh_hi_ecomm",
    "shubh_hi_stories_mixed", "shubh_hi_devotional", "shubh_hi_ads",
    "shubh_hi_recovery", "shubh_hi_stories_dramatic", "simran_hi_assistant",
    "simran_hi_narration", "simran_hi_automobile", "simran_hi_conversation",
    "simran_hi_news_breaking", "simran_hi_social_energetic",
    "simran_hi_social_excited", "simran_hi_latenight", "simran_hi_news",
    "simran_hi_recovery", "simran_hi_sales", "suchitra_hi_ecomm", "suhani_hi_social",
    "sunny_hi_ads", "sunny_hi_reels", "tarun_hi_conversational", "tarun_hi_sales",
    "chaitra_hi_customer", "shilpa_hi_narration", "tanya_hi_narration",
    "chaitra_kn_conversation", "chaitra_kn_narration", "chetan_kn_conversation",
    "suchitra_kn_narration", "ishita_mr_conversational", "mrunal_mr_narration",
    "neha_mr_narration", "nilesh_mr_conversation", "ritu_mr_insurance",
    "ritu_mr_narration", "rupali_mr_stories", "soham_mr_narration",
    "anand_pa_conversation", "anand_pa_customer", "harpreet_pa_narration",
    "jaspal_pa_banking", "gokul_ta_narration", "aravind_ta_ads",
    "aravind_ta_suspense", "vijay_ta_narration", "kavitha_te_conversation",
    "kavitha_te_narration", "pooja_te_conversation", "tarun_te_narration",
    "amelia_en_conversational", "sophia_en_conversational", "bimal_bn_suspense",
    "girish_en_documentary", "girish_en_devotional", "payal_en_edtech",
    "sarang_en_narration", "aarti_hi_customer", "advait_hi_character",
    "aryaman_hi_ads", "chirag_hi_social", "girish_hi_devotional", "mukul_hi_ads",
    "mukul_hi_suspense", "suman_hi_companion", "vaibhav_hi_social",
    "vandana_hi_ecomm", "vipul_hi_social", "mukul_mr_stories"
}

# Short aliases to v4-flash full speaker IDs
V4_SPEAKER_MAP = {
    "kavitha": "kavitha_te_conversation",
    "pooja": "pooja_te_conversation",
    "tarun": "tarun_te_narration",
    "shreya": "shreya_hi_conversational",
    "aarti": "aarti_hi_customer",
    "priya": "priya_hi_recovery",
    "ritu": "ritu_hi_medical",
    "ishita": "ishita_en_medical",
    "roopa": "roopa_en_conversational",
    "simran": "simran_hi_conversation",
    "sanchita": "sanchita_hi_assistant",
    "aditya": "aditya_hi_conversational",
    "rahul": "rahul_hi_conversational",
    "dev": "dev_en_conversational",
    "anushka": "shreya_hi_conversational",
    "vidya": "kavitha_te_conversation",
    "arya": "kavya_hi_conversational"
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
    """Return the SOTA Sarvam TTS model name (strictly Bulbul:v4-flash)."""
    m = (os.environ.get("SARVAM_TTS_MODEL") or DEFAULT_MODEL).strip()
    if not m or "v3" in m.lower():
        return "bulbul:v4-flash"
    return m

def sarvam_speaker(voice_id: str = None, lang_code: str = None, model: str = None) -> str:
    """Resolve and sanitize speaker name strictly for Bulbul:v4-flash (v3 discarded)."""
    raw = (voice_id or os.environ.get("SARVAM_VOICE_ID") or os.environ.get("SARVAM_SPEAKER") or "").strip().lower()

    if raw in VALID_V4_SPEAKERS:
        return raw
    if raw in V4_SPEAKER_MAP:
        return V4_SPEAKER_MAP[raw]

    # Map any legacy v3 names directly to high quality v4-flash conversational speakers
    v3_to_v4 = {
        "priya": "kavitha_te_conversation",
        "shreya": "shreya_hi_conversational",
        "aditya": "aditya_hi_conversational",
        "kavya": "kavya_hi_conversational",
        "ritu": "ritu_hi_medical",
        "ishita": "ishita_en_medical",
        "roopa": "roopa_en_conversational",
        "simran": "simran_en_conversation",
        "sanchita": "sanchita_hi_assistant",
        "neha": "neha_en_customer",
        "rahul": "rahul_hi_conversational",
        "pooja": "pooja_te_conversation",
        "rohan": "rohan_en_recovery",
        "amit": "amit_hi_conversational",
        "dev": "dev_en_conversational",
        "ratan": "ratan_hi_customer_expressive",
        "varun": "varun_en_ads",
        "manan": "manan_hi_conversational",
        "sumit": "sumit_hi_conversational",
        "kabir": "kabir_hi_conversational",
        "aayan": "aayan_hi_conversational",
        "shubh": "shubh_en_narration",
        "anand": "anand_hi_documentary",
        "tarun": "tarun_te_narration",
    }
    lc = (lang_code or "").lower()
    if raw in v3_to_v4:
        if "te" in lc:
            return "kavitha_te_conversation"
        return v3_to_v4[raw]

    if "te" in lc:
        return "kavitha_te_conversation"
    elif "hi" in lc:
        return "shreya_hi_conversational"
    elif "en" in lc:
        return "roopa_en_conversational"
    elif "kn" in lc:
        return "chaitra_kn_conversation"
    elif "ta" in lc:
        return "gokul_ta_narration"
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
    model = sarvam_model()
    spk = sarvam_speaker(speaker, lang_code=lang, model=model)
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
    - Model: bulbul:v4-flash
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

        model = sarvam_model()
        url = f"wss://api.sarvam.ai/text-to-speech/ws?model={model}"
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
            print(f"[SARVAM-TTS] Persistent WS connected in {conn_ms:.1f}ms (model={model}, speaker={self.speaker})")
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
        model = sarvam_model()
        target_spk = sarvam_speaker(speaker or self.speaker, lang_code=target_lang, model=model)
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
                                            try:
                                                safe_txt = text[:50].encode("ascii", "replace").decode("ascii")
                                                print(f"[SARVAM-TTS] TTFT: {ttft:.1f}ms for: {safe_txt!r} (spk={target_spk}, lang={target_lang})")
                                            except Exception:
                                                pass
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
