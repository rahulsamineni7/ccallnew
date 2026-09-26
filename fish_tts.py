"""Fish Audio TTS integration for low-latency telephony.
Streams raw PCM16 @ 8kHz and converts to mu-law 8kHz via audioop.lin2ulaw.
Uses the free developer model s2.1-pro-free over WebSocket.
"""
import os
import time
import asyncio
import requests
import audioop

FISH_WS_URL = "wss://api.fish.audio/v1/tts/live"
FISH_HTTP_URL = "https://api.fish.audio/v1/tts"
DEFAULT_VOICE_ID = "88cac40533e34672ae5d66e73759c487"

_FISH_HTTP_SESSION = requests.Session()
_fish_adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=32)
_FISH_HTTP_SESSION.mount("https://", _fish_adapter)


def fish_tts_enabled() -> bool:
    """Disabled by default unless FISH_TTS=1."""
    if os.environ.get("FISH_TTS", "0").strip().lower() not in ("1", "true", "yes", "on"):
        return False
    return bool(fish_key())


def fish_key() -> str:
    return (os.environ.get("FISH_API_KEY") or os.environ.get("FISH_AUDIO_API_KEY") or "REDACTED_FISH_KEY").strip()


def fish_model() -> str:
    return (os.environ.get("FISH_MODEL") or "s2.1-pro-free").strip()


def fish_voice_id() -> str:
    return (os.environ.get("FISH_VOICE_ID") or DEFAULT_VOICE_ID).strip()


def _request_config(text: str = "", voice_id: str = None) -> dict:
    vid = voice_id or fish_voice_id()
    cfg = {
        "text": text,
        "format": "pcm",
        "sample_rate": 8000,
        "latency": "low",
        "normalize": True,
    }
    if vid:
        cfg["reference_id"] = vid
    return cfg


def fish_tts_sync(text: str, voice_id: str = None, *, timeout: float = 6.0) -> bytes:
    """Synthesize text via Fish Audio REST/WS API and return raw mu-law 8kHz bytes."""
    key = fish_key()
    if not key or not text or not text.strip():
        return b""
    vid = voice_id or fish_voice_id()
    
    # Try WebSocket one-shot if available
    try:
        import msgpack, websockets
        async def _run_ws():
            ws_headers = {
                "Authorization": f"Bearer {key}",
                "model": fish_model()
            }
            async with websockets.connect(FISH_WS_URL, additional_headers=ws_headers, max_size=None, open_timeout=timeout) as ws:
                cfg = _request_config("", vid)
                await ws.send(msgpack.packb({"event": "start", "request": cfg}))
                await ws.send(msgpack.packb({"event": "text", "text": text.strip()}))
                await ws.send(msgpack.packb({"event": "flush"}))
                await ws.send(msgpack.packb({"event": "stop"}))
                
                total_pcm = b""
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                    if isinstance(raw, str): raw = raw.encode()
                    msg = msgpack.unpackb(raw, raw=False)
                    evt = msg.get("event")
                    if evt == "audio":
                        total_pcm += (msg.get("audio") or b"")
                    elif evt == "finish":
                        break
                if total_pcm:
                    if len(total_pcm) % 2 != 0:
                        total_pcm = total_pcm[:-1]
                    return audioop.lin2ulaw(total_pcm, 2)
                return b""

        # Run event loop or thread
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            # If in running loop, run in thread with new loop
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(lambda: asyncio.run(_run_ws())).result()
        else:
            return asyncio.run(_run_ws())
    except Exception as _e:
        print(f"[FISH-TTS] WS synthesis failed: {_e}")

    # Fallback to HTTP REST endpoint
    payload = _request_config(text.strip(), vid)
    payload["model"] = fish_model()
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json"
    }
    try:
        resp = _FISH_HTTP_SESSION.post(
            FISH_HTTP_URL,
            json=payload,
            headers=headers,
            timeout=timeout
        )
        if resp.status_code != 200:
            return b""
        pcm_data = resp.content
        if not pcm_data:
            return b""
        if len(pcm_data) % 2 != 0:
            pcm_data = pcm_data[:-1]
        return audioop.lin2ulaw(pcm_data, 2)
    except Exception as e:
        print(f"[FISH-TTS] REST synthesis error: {e}")
        return b""


class FishTTS:
    """Per-call Fish TTS client with WebSocket streaming."""

    def __init__(self, voice_id: str = None):
        self.voice_id = voice_id or fish_voice_id()
        self._spare = None
        self._lock = asyncio.Lock()
        self._prewarm_task = None
        self.last_error = None

    async def _open(self):
        try:
            import msgpack
            import websockets
        except Exception as e:
            self.last_error = f"missing dependency: {e}"
            return None

        key = fish_key()
        if not key:
            self.last_error = "FISH_API_KEY not set"
            return None
        try:
            ws = await asyncio.wait_for(
                websockets.connect(
                    FISH_WS_URL,
                    additional_headers={
                        "Authorization": f"Bearer {key}",
                        "model": fish_model()
                    },
                    max_size=None,
                    open_timeout=8,
                ),
                timeout=10,
            )
            cfg = _request_config("", self.voice_id)
            await ws.send(msgpack.packb({"event": "start", "request": cfg}))
            return ws
        except Exception as e:
            self.last_error = str(e)[:200]
            print(f"[FISH-TTS] WS connect failed: {self.last_error}")
            return None

    async def prewarm(self):
        if not fish_tts_enabled():
            return
        async with self._lock:
            if self._spare is not None:
                return
            if self._prewarm_task is not None and not self._prewarm_task.done():
                return

            async def _run():
                ws = await self._open()
                if ws is None:
                    return
                async with self._lock:
                    if self._spare is None:
                        self._spare = (ws, time.time())
                        return
                try:
                    await ws.close()
                except Exception:
                    pass

            self._prewarm_task = asyncio.create_task(_run())

    async def _take(self):
        async with self._lock:
            spare = self._spare
            self._spare = None
        if spare is not None:
            ws, opened = spare
            if time.time() - opened < 60 and getattr(ws, "state", None) is not None:
                try:
                    if ws.state.name == "OPEN":
                        return ws
                except Exception:
                    pass
            try:
                await ws.close()
            except Exception:
                pass
        return await self._open()

    async def aclose(self):
        task = self._prewarm_task
        self._prewarm_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except Exception:
                pass
        async with self._lock:
            spare = self._spare
            self._spare = None
        if spare is not None:
            try:
                await spare[0].close()
            except Exception:
                pass

    async def stream_mulaw(self, text: str):
        """Yield mu-law @8kHz chunks for text."""
        if not text or not text.strip():
            return
        try:
            import msgpack
        except Exception:
            return

        ws = await self._take()
        if ws is None:
            # Fallback to sync call if WS failed
            rest_mulaw = await asyncio.to_thread(fish_tts_sync, text, self.voice_id)
            if rest_mulaw:
                yield rest_mulaw
            return

        odd = b""
        try:
            await ws.send(msgpack.packb({"event": "text", "text": text}))
            await ws.send(msgpack.packb({"event": "flush"}))
            await ws.send(msgpack.packb({"event": "stop"}))

            first_chunk = True
            while True:
                timeout = 10 if first_chunk else 5
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                if isinstance(raw, str):
                    raw = raw.encode()
                msg = msgpack.unpackb(raw, raw=False)
                event = msg.get("event")

                if event == "audio":
                    pcm = odd + (msg.get("audio") or b"")
                    if len(pcm) % 2:
                        pcm, odd = pcm[:-1], pcm[-1:]
                    else:
                        odd = b""
                    if not pcm:
                        continue
                    first_chunk = False
                    yield audioop.lin2ulaw(pcm, 2)
                elif event == "finish":
                    break
        except Exception as e:
            print(f"[FISH-TTS] stream error: {e}")
        finally:
            try:
                await ws.close()
            except Exception:
                pass
            asyncio.create_task(self.prewarm())
