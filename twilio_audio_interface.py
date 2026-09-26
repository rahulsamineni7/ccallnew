import asyncio
import json
import base64
import numpy as np
from typing import Callable, Awaitable, Optional
from fastapi import WebSocket
from sarvam_conv_ai_sdk import AsyncAudioInterface

def _ulaw2lin(data: bytes) -> bytes:
    BIAS = 0x84
    s = np.frombuffer(data, dtype=np.uint8).astype(np.int32)
    s = (~s) & 0xFF
    sign  = (s >> 7) & 1
    exp   = (s >> 4) & 0x07
    mant  = s & 0x0F
    t = ((mant << 3) + BIAS) << exp
    linear = np.where(sign == 1, BIAS - t, t - BIAS)
    linear = np.clip(linear, -32768, 32767).astype(np.int16)
    return linear.tobytes()

def _lin2ulaw(data: bytes) -> bytes:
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

def _ratecv(data: bytes, in_rate: int, out_rate: int) -> bytes:
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32)
    in_len = len(samples)
    out_len = int(in_len * out_rate / in_rate)
    x_old = np.linspace(0, in_len - 1, in_len)
    x_new = np.linspace(0, in_len - 1, out_len)
    resampled = np.interp(x_new, x_old, samples).astype(np.int16)
    return resampled.tobytes()

class TwilioAudioInterface(AsyncAudioInterface):
    def __init__(self, websocket: WebSocket, stream_sid: str):
        self.websocket = websocket
        self.stream_sid = stream_sid
        self.input_callback = None
        self._running = False
        self._outbound_queue = asyncio.Queue()
        self._send_task = None

    async def start(self, input_callback: Callable[[bytes, int], Awaitable[None]]):
        self.input_callback = input_callback
        self._running = True
        self._send_task = asyncio.create_task(self._process_outbound())
        print("[TwilioAudioInterface] Started")

    async def stop(self):
        self._running = False
        if self._send_task:
            self._send_task.cancel()
        print("[TwilioAudioInterface] Stopped")

    async def output(self, audio: bytes, sample_rate: Optional[int] = None):
        if not self._running:
            return
        if sample_rate != 8000:
            # Resample Sarvam's 16kHz to Twilio's 8kHz
            audio = _ratecv(audio, in_rate=sample_rate or 16000, out_rate=8000)
        
        # Encode PCM 16-bit to u-law
        ulaw_audio = _lin2ulaw(audio)
        
        # We don't want to block the caller, so we queue it
        await self._outbound_queue.put(ulaw_audio)

    def interrupt(self):
        print("[TwilioAudioInterface] Interrupted - clearing queue")
        # Clear the outbound queue on barge-in
        while not self._outbound_queue.empty():
            try:
                self._outbound_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        
        # Send Twilio clear message to stop current playback on their end
        asyncio.create_task(self._send_clear())

    async def _send_clear(self):
        try:
            msg = {
                "event": "clear",
                "streamSid": self.stream_sid
            }
            await self.websocket.send_text(json.dumps(msg))
        except Exception as e:
            print(f"Error sending clear to Twilio: {e}")

    async def _process_outbound(self):
        while self._running:
            try:
                ulaw_chunk = await self._outbound_queue.get()
                payload = base64.b64encode(ulaw_chunk).decode('utf-8')
                msg = {
                    "event": "media",
                    "streamSid": self.stream_sid,
                    "media": {
                        "payload": payload
                    }
                }
                await self.websocket.send_text(json.dumps(msg))
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(f"[TwilioAudioInterface] Error sending media: {e}")

    async def receive_twilio_audio(self, ulaw_payload: str):
        """Called by the websocket handler when media is received from Twilio"""
        if not self.input_callback or not self._running:
            return
        
        ulaw_bytes = base64.b64decode(ulaw_payload)
        pcm_bytes = _ulaw2lin(ulaw_bytes)
        # Twilio sends 8kHz, Sarvam needs 16kHz
        pcm_16k = _ratecv(pcm_bytes, in_rate=8000, out_rate=16000)
        frame_count = len(pcm_16k) // 2 # 16-bit mono
        
        await self.input_callback(pcm_16k, frame_count)
