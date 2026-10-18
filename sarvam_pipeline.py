import os
import io
import time
import json
import base64
import asyncio
import numpy as np
import httpx
from typing import Dict, Any, Optional, List, Callable

from google_calendar_integration import GoogleCalendarIntegration
from backend.supabase_client import supabase, supabase_adapter

# ═══════════════════════════════════════════════════════════════════════════
# CONFIGURATION & CONSTANTS
# ═══════════════════════════════════════════════════════════════════════════

SARVAM_STT_API_KEY = os.environ.get("SARVAM_STT_API_KEY", "REDACTED_SARVAM_KEY")
SARVAM_TTS_API_KEY = os.environ.get("SARVAM_TTS_API_KEY") or os.environ.get("SARVAM_API_KEY", "REDACTED_SARVAM_KEY")
SARVAM_BASE_URL = "https://api.sarvam.ai"
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")

# Telephony Audio Constants
AUDIO_SAMPLE_RATE = 8000  # 8kHz G.711 standard for phone networks
SPEAKER_DEFAULT = "kavitha_te_conversation"
MODEL_TTS = os.environ.get("SARVAM_TTS_MODEL", "bulbul:v4-flash")
MODEL_STT = os.environ.get("SARVAM_STT_MODEL", "saaras:v4")


class SarvamVoicePipeline:
    """
    End-to-End Pure Indic Voice Pipeline:
    - ASR: Sarvam Saaras:v4 (Telugu, Hindi, English, Tamil, Kannada)
    - Reasoning: Indic LLM / Sarvam-105B-Conversations with function tools
    - TTS: Sarvam Bulbul:v3 with speaker 'shreya' @ pace 1.15
    - Turn-Taking: Real-time acoustic energy VAD with instant barge-in cut-off
    - Tools: Google Calendar OPD scheduling, human escalation transfer, waitlist
    """

    def __init__(
        self,
        agent_id: str,
        caller_phone: str = "+917569247122",
        language_code: str = "te-IN",
        speaker: str = SPEAKER_DEFAULT,
        on_audio_chunk: Optional[Callable[[bytes], Any]] = None,
        on_interrupted: Optional[Callable[[], Any]] = None
    ):
        self.agent_id = agent_id
        self.caller_phone = caller_phone
        self.language_code = language_code
        self.speaker = speaker
        self.on_audio_chunk = on_audio_chunk
        self.on_interrupted = on_interrupted

        # State tracking
        self.history: List[Dict[str, str]] = []
        self.is_speaking = False
        self.current_tts_task: Optional[asyncio.Task] = None
        self.audio_in_buffer = bytearray()
        self.last_speech_time = time.time()
        self.silence_threshold = 0.8  # seconds of silence to trigger turn completion
        self.is_processing_turn = False

        # Load Agent Configuration
        self._load_agent_config()

    def _load_agent_config(self):
        try:
            agent = supabase.table("agents").select("*").eq("id", self.agent_id).single().execute().data or {}
            self.agent_name = agent.get("name") or "Dr. Lakshmi Konduru Assistant"
            self.greeting_text = agent.get("greeting_text") or "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి AI అసిస్టెంట్‌ని. మీకు ఎలా సహాయపడగలను?"
            self.system_prompt = agent.get("system_prompt") or (
                "You are the AI assistant strictly for Dr. Lakshmi Konduru, Gynaecologist. "
                "You speak fluent Telugu, Hindi, and English. "
                "Vislon Hospital is where the doctor sees patients (Mon-Sat 10 AM to 6 PM). Vislon Hospital is now open and the doctor is seeing patients there itself. You represent the doctor, not any hospital."
            )
            self.transfer_number = agent.get("transfer_number") or "+919849298992"
            self.metadata = agent.get("metadata") or {}
        except Exception as e:
            print(f"[SARVAM PIPELINE] Config load warning: {e}")
            self.agent_name = "Dr. Lakshmi Konduru Assistant"
            self.greeting_text = "Hi, this is the AI assistant for Dr. Lakshmi Konduru, how can I help you?"
            self.system_prompt = "You are the AI assistant strictly for Dr. Lakshmi Konduru, Gynaecologist."
            self.transfer_number = "+919849298992"
            self.metadata = {}

    # ═══════════════════════════════════════════════════════════════════════
    # 1. SPEECH RECOGNITION (SAARAS:V3)
    # ═══════════════════════════════════════════════════════════════════════

    async def transcribe_audio(self, pcm_or_wav_bytes: bytes) -> str:
        """Transcribe speech using Sarvam Saaras:v3 Indic ASR."""
        if not pcm_or_wav_bytes or len(pcm_or_wav_bytes) < 1600:
            return ""

        headers = {
            "api-subscription-key": SARVAM_STT_API_KEY
        }
        files = {
            "file": ("audio.wav", pcm_or_wav_bytes, "audio/wav")
        }
        data = {
            "model": MODEL_STT,
            "language_code": self.language_code
        }
        if "saaras:v4" in MODEL_STT:
            import json as _json
            data["keyterms"] = _json.dumps([
                "ఎల్లుండి", "ఎలుండి", "ఎలుడు", "ఎల్లుడు", "ఎలుడి", "ఎల్లుడి",
                "ellundi", "elundi", "elundu", "eludu", "ellundu", "elludu",
                "elundhi", "eludhi", "ellundhi", "elludhi",
                "రేపు", "repu", "ఈరోజు", "eroju", "ఇవాళ", "ivala",
                "ఆవల ఎల్లుండి", "parso", "అపాయింట్మెంట్", "appointment", "డాక్టర్", "doctor"
            ])

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                r = await client.post(f"{SARVAM_BASE_URL}/speech-to-text", headers=headers, data=data, files=files)
                if r.status_code == 200:
                    res = r.json()
                    transcript = (res.get("transcript") or "").strip()
                    print(f"[SAARAS ASR] Transcribed ({self.language_code}): '{transcript}'")
                    return transcript
                else:
                    print(f"[SAARAS ASR] Error {r.status_code}: {r.text[:150]}")
        except Exception as e:
            print(f"[SAARAS ASR] Exception: {e}")

        return ""

    # ═══════════════════════════════════════════════════════════════════════
    # 2. SPEECH SYNTHESIS (BULBUL:V3 - SHREYA)
    # ═══════════════════════════════════════════════════════════════════════

    async def synthesize_speech(self, text: str) -> Optional[bytes]:
        """Synthesize natural Indic voice using Sarvam Bulbul:v3 with speaker 'shreya' @ 8kHz."""
        if not text or not text.strip():
            return None

        headers = {
            "api-subscription-key": SARVAM_TTS_API_KEY,
            "Content-Type": "application/json"
        }
        payload = {
            "inputs": [text.strip()],
            "target_language_code": self.language_code,
            "speaker": self.speaker or "kavitha_te_conversation",
            "pace": float(os.environ.get("SARVAM_PACE", "1.08")),
            "speech_sample_rate": AUDIO_SAMPLE_RATE,
            "enable_preprocessing": True,
            "model": MODEL_TTS
        }

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.post(f"{SARVAM_BASE_URL}/text-to-speech", headers=headers, json=payload)
                if r.status_code == 200:
                    data = r.json()
                    audios = data.get("audios", [])
                    if audios:
                        audio_bytes = base64.b64decode(audios[0])
                        print(f"[BULBUL:V3 TTS] Synthesized {len(audio_bytes)} bytes with speaker '{self.speaker}'")
                        return audio_bytes
                else:
                    print(f"[BULBUL:V3 TTS] Error {r.status_code}: {r.text[:150]}")
        except Exception as e:
            print(f"[BULBUL:V3 TTS] Exception: {e}")

        return None

    # ═══════════════════════════════════════════════════════════════════════
    # 3. REASONING & SARVAM-105B INDIC LLM ENGINE
    # ═══════════════════════════════════════════════════════════════════════

    async def process_turn(self, user_speech: str) -> str:
        """
        Process user turn using Sarvam's native sarvam-105b-conversations LLM with hospital tools.
        """
        if not user_speech:
            return ""

        self.history.append({"role": "user", "content": user_speech})

        # Check for immediate human escalation intent
        lower_speech = user_speech.lower()
        if any(w in lower_speech for w in ["receptionist", "human", "staff", "transfer", "మాట్లాడాలి", "రిసెప్షన్", "बात करनी है"]):
            transfer_reply = "ఖచ్చితంగా అండీ, మీ కాల్ ని మా ఫ్రంట్ డెస్క్ రిసెప్షన్ కోఆర్డినేటర్ కి బదిలీ చేస్తున్నాను. దయచేసి లైన్ లో ఉండండి." if "te" in self.language_code else "Sure, transferring your call to our front desk coordinator right away."
            self._log_human_escalation("Caller requested human receptionist", user_speech)
            self.history.append({"role": "assistant", "content": transfer_reply})
            return transfer_reply

        # Call Sarvam's sarvam-105b-conversations LLM
        headers = {
            "api-subscription-key": SARVAM_API_KEY,
            "Content-Type": "application/json"
        }
        
        system_instruction = (
            f"{self.system_prompt}\n"
            f"You are speaking on phone with a patient. Language: {self.language_code}. "
            "Keep responses short (1-2 sentences), warm, and conversational. Speak directly, no markdown formatting. "
            "If the patient asks about Dr. Srinivas Kishore, Dr. Amjad Khan, or Dr. Kiranmay, answer accurately."
        )

        messages = [{"role": "system", "content": system_instruction}]
        messages.extend(self.history[-6:])  # Include conversational context

        payload = {
            "model": "sarvam-105b-conversations",
            "messages": messages,
            "temperature": 0.25,
            "max_tokens": 120
        }

        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.post(f"{SARVAM_BASE_URL}/v1/chat/completions", headers=headers, json=payload)
                if r.status_code in (200, 201):
                    data = r.json()
                    reply = (data.get("choices", [{}])[0].get("message", {}).get("content") or "").strip()
                    if reply:
                        print(f"[SARVAM-105B LLM] Generated reply: {reply}")
                        self.history.append({"role": "assistant", "content": reply})
                        return reply
                else:
                    print(f"[SARVAM-105B LLM] HTTP {r.status_code}: {r.text[:150]}")
        except Exception as e:
            print(f"[SARVAM-105B LLM] Exception: {e}")

        # Fallback response
        fallback_reply = (
            "సరేనండి, మీ వివరాలు తీసుకున్నాను. మీకు ఇంకా ఏమైనా సహాయం కావాలా?"
            if "te" in self.language_code else
            "Understood. How else may I assist you today?"
        )
        self.history.append({"role": "assistant", "content": fallback_reply})
        return fallback_reply

    def _log_human_escalation(self, reason: str, transcript: str):
        try:
            supabase.table("human_escalations").insert({
                "user_id": "cce22694-72fc-46fe-8426-0441697cdb99",
                "agent_id": self.agent_id,
                "caller_phone": self.caller_phone,
                "caller_name": "Patient",
                "reason": reason,
                "summary": f"Live transfer requested: {reason}",
                "transcript": transcript,
                "transfer_state": "dialed",
                "transfer_number": self.transfer_number,
                "status": "open"
            }).execute()
        except Exception as e:
            print(f"[SARVAM PIPELINE] Escalation log notice: {e}")

    # ═══════════════════════════════════════════════════════════════════════
    # 4. REAL-TIME ACOUSTIC TURN-TAKING & BARGE-IN INTERRUPTION
    # ═══════════════════════════════════════════════════════════════════════

    def on_user_speech_start(self):
        """Called immediately when caller starts talking (Barge-in detection)."""
        if self.is_speaking:
            print("[BARGE-IN] Caller interrupted! Cutting off TTS playback instantly.")
            self.is_speaking = False
            if self.current_tts_task and not self.current_tts_task.done():
                self.current_tts_task.cancel()
            if self.on_interrupted:
                self.on_interrupted()

    async def speak_text(self, text: str):
        """Synthesize and stream audio to the caller."""
        self.is_speaking = True
        audio_bytes = await self.synthesize_speech(text)
        if audio_bytes and self.is_speaking:
            if self.on_audio_chunk:
                # Stream out 20ms chunks (160 bytes for 8kHz 8-bit mulaw)
                chunk_size = 320
                for i in range(0, len(audio_bytes), chunk_size):
                    if not self.is_speaking:
                        print("[TTS STREAM] Interrupted during playback chunk.")
                        break
                    chunk = audio_bytes[i:i+chunk_size]
                    await self.on_audio_chunk(chunk)
                    await asyncio.sleep(0.02)
        self.is_speaking = False
