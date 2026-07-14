#!/usr/bin/env python3
"""STT benchmark — production-API-aligned.

Matches the EXACT API surface used by agent_groq.py:
- Sarvam: connect → transcribe (push) → recv (pull until end-of-utterance)
- ElevenLabs: client.speech_to_text.realtime.connect(opts) → COMMITTED_TRANSCRIPT event

Hard timeouts on every step so no hangs.
"""
import asyncio, os, sys, time, statistics, json, base64, re, queue, threading
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

from cartesia import AsyncCartesia

CARTESIA_KEY = os.environ.get("CARTESIA_API_KEY", "")
SARVAM_KEY   = os.environ.get("SARVAM_API_KEY", "")
EL_KEY       = os.environ.get("ELEVENLABS_API_KEY", "")
CARTESIA_VOICE = "bec003e2-3cb3-429c-8468-206a393c67ad"
print(f"[KEYS] cartesia={bool(CARTESIA_KEY)} sarvam={bool(SARVAM_KEY)} elevenlabs={bool(EL_KEY)}")

SAMPLES = [
    ("te", "నాకు డాక్టర్ శ్రీనివాస్ గారితో అపాయింట్‌మెంట్ కావాలి"),
    ("te", "రేపు మూడు గంటలకి"),
    ("te", "నా పేరు రాహుల్ కుమార్"),
    ("te", "ఏడు రెండు సున్నా ఏడు ఎనిమిది ఏడు ఒకటి రెండు సున్నా ఐదు"),
    ("en", "I need an appointment tomorrow at 3 PM"),
    ("en", "My phone number is seven two zero seven eight seven one two zero five"),
    ("hi", "मुझे कल अपॉइंटमेंट चाहिए"),
    ("te", "ట్రిపుల్ ఆరు ఏడు ఎనిమిది తొమ్మిది"),
]
TIMEOUT = 20


# ──── TTS ─────────────────────────────────────────────────────────
async def synth(client, text, lang):
    ws = await client.tts.websocket()
    out = await ws.send(
        model_id="sonic-3.5", transcript=text,
        voice={"mode":"id","id":CARTESIA_VOICE},
        output_format={"container":"raw","encoding":"pcm_s16le","sample_rate":16000},
        language=lang, stream=True,
    )
    audio = bytearray()
    async for c in out:
        if hasattr(c,"audio") and c.audio: audio.extend(c.audio)
    await ws.close()
    return bytes(audio)


# ──── WER ─────────────────────────────────────────────────────────
def _norm(s):
    s = (s or "").lower().strip()
    s = re.sub(r'[^\w\sऀ-෿]', '', s)
    return re.sub(r'\s+',' ', s).strip()

def wer(ref, hyp):
    r = _norm(ref).split(); h = _norm(hyp).split()
    if not r: return 100.0 if h else 0.0
    d = [[0]*(len(h)+1) for _ in range(len(r)+1)]
    for i in range(len(r)+1): d[i][0]=i
    for j in range(len(h)+1): d[0][j]=j
    for i in range(1,len(r)+1):
        for j in range(1,len(h)+1):
            d[i][j] = d[i-1][j-1] if r[i-1]==h[j-1] else 1+min(d[i-1][j],d[i][j-1],d[i-1][j-1])
    return round(100.0*d[len(r)][len(h)]/len(r),1)


# ──── Sarvam (sync, threaded) ─────────────────────────────────────
def _sarvam_run(pcm_bytes, lang, result_q):
    """Mirrors agent_groq.py:1754-1795 exactly."""
    try:
        from sarvamai import SarvamAI
    except ImportError:
        result_q.put(("(sarvam SDK missing)", None, None)); return
    if not SARVAM_KEY:
        result_q.put(("(SARVAM_API_KEY missing)", None, None)); return

    lang_map = {"te":"te-IN","hi":"hi-IN","en":"en-IN"}
    sarvam_lang = lang_map.get(lang, "unknown")

    transcripts = []
    first_at = None
    t0 = time.time()

    try:
        sm = SarvamAI(api_subscription_key=SARVAM_KEY)
        ctx = sm.speech_to_text_streaming.connect(
            language_code=sarvam_lang, model="saaras:v3",
            mode="transcribe", sample_rate="16000",
            input_audio_codec="pcm_s16le", high_vad_sensitivity="true",
        )
        ws = ctx.__enter__()
        try:
            # Send the whole sample (b64 encoded as agent does)
            audio_b64 = base64.b64encode(pcm_bytes).decode("utf-8")
            ws.transcribe(audio=audio_b64, encoding="audio/wav", sample_rate=16000)

            # Now receive — Sarvam pushes interim then a final. Bail when we see substantive text.
            done_deadline = time.time() + TIMEOUT
            while time.time() < done_deadline:
                try:
                    resp = ws.recv()
                except Exception:
                    break
                if not resp: break
                if first_at is None: first_at = time.time()
                # Extract transcript
                txt = ""
                if hasattr(resp, "data") and resp.data:
                    txt = (getattr(resp.data, "transcript", "") or "").strip()
                elif isinstance(resp, dict):
                    txt = (resp.get("transcript") or (resp.get("data") or {}).get("transcript") or "").strip()
                if txt:
                    transcripts.append(txt)
                    # End-of-utterance signal
                    is_final = False
                    if hasattr(resp, "data") and resp.data:
                        is_final = bool(getattr(resp.data, "is_final", False))
                    elif isinstance(resp, dict):
                        is_final = bool(resp.get("is_final") or (resp.get("data") or {}).get("is_final"))
                    if is_final:
                        break
        finally:
            try: ctx.__exit__(None, None, None)
            except Exception: pass

        total = int((time.time() - t0) * 1000)
        ttfb = int((first_at - t0) * 1000) if first_at else None
        result_q.put((" ".join(transcripts).strip(), ttfb, total))
    except Exception as e:
        result_q.put((f"(error: {type(e).__name__}: {str(e)[:100]})", None, None))


async def sarvam_test(pcm_bytes, lang):
    rq = queue.Queue()
    th = threading.Thread(target=_sarvam_run, args=(pcm_bytes, lang, rq), daemon=True)
    th.start()
    try:
        return await asyncio.wait_for(asyncio.to_thread(rq.get, True, TIMEOUT+2), timeout=TIMEOUT+5)
    except (asyncio.TimeoutError, queue.Empty):
        return (f"(timeout after {TIMEOUT}s)", None, None)


# ──── ElevenLabs (production API path) ────────────────────────────
async def elevenlabs_test(pcm_bytes, lang):
    """Mirrors agent_groq.py:1880-1906 — speech_to_text.realtime.connect."""
    try:
        from elevenlabs.client import ElevenLabs
        from elevenlabs.realtime.scribe import AudioFormat, CommitStrategy
        from elevenlabs.realtime.connection import RealtimeEvents
    except ImportError:
        return ("(elevenlabs SDK missing)", None, None)
    if not EL_KEY:
        return ("(ELEVENLABS_API_KEY missing)", None, None)

    lang_iso = {"te":"tel","hi":"hin","en":"eng"}.get(lang)
    transcripts = []
    first_at = None; final_at = None

    def on_committed(data):
        nonlocal first_at, final_at
        txt = ""
        try:
            txt = (data.get("text") or "").strip() if hasattr(data, "get") else ""
        except Exception: pass
        if not txt and hasattr(data, "text"):
            txt = (data.text or "").strip()
        if txt:
            if first_at is None: first_at = time.time()
            final_at = time.time()
            transcripts.append(txt)

    t0 = time.time()
    try:
        client = ElevenLabs(api_key=EL_KEY)
        opts = {
            "model_id": "scribe_v2_realtime",
            "audio_format": AudioFormat.PCM_16000,
            "sample_rate": 16000,
            "commit_strategy": CommitStrategy.MANUAL,
        }
        if lang_iso:
            opts["language_code"] = lang_iso

        # Use the exact production entrypoint
        ws = await asyncio.wait_for(client.speech_to_text.realtime.connect(opts), timeout=10)
        ws.on(RealtimeEvents.COMMITTED_TRANSCRIPT, on_committed)
        # Background message handler — the agent's code does this too
        handler_task = asyncio.create_task(ws._start_message_handler())

        try:
            # Push in 100ms slices
            chunk_size = 16000 * 2 // 10
            for i in range(0, len(pcm_bytes), chunk_size):
                slice_b64 = base64.b64encode(pcm_bytes[i:i+chunk_size]).decode()
                await ws.send({"audio_base_64": slice_b64})
                await asyncio.sleep(0.005)
            # Manual commit
            try:
                await ws.send({"action": "commit"})
            except Exception:
                pass

            # Wait up to TIMEOUT for transcript to settle
            wait_start = time.time()
            while time.time() - wait_start < TIMEOUT:
                if final_at and (time.time() - final_at) > 0.5:
                    break
                await asyncio.sleep(0.05)
        finally:
            try: await ws.close()
            except Exception: pass
            handler_task.cancel()
            try: await handler_task
            except Exception: pass

        total = int((time.time() - t0) * 1000)
        ttfb = int((first_at - t0) * 1000) if first_at else None
        return (" ".join(transcripts).strip(), ttfb, total)
    except asyncio.TimeoutError:
        return (f"(timeout after {TIMEOUT}s)", None, None)
    except Exception as e:
        return (f"(error: {type(e).__name__}: {str(e)[:100]})", None, None)


# ──── Main ────────────────────────────────────────────────────────
async def main():
    print(f"\n{'═'*100}\n  STT BENCHMARK · {len(SAMPLES)} samples\n{'═'*100}\n")

    print("Synthesizing audio via Cartesia...")
    client = AsyncCartesia(api_key=CARTESIA_KEY)
    audio_cache = []
    for lang, text in SAMPLES:
        try:
            pcm = await asyncio.wait_for(synth(client, text, lang), timeout=15)
            audio_cache.append((lang, text, pcm))
            print(f"  [{lang}] {len(pcm):>7}B  '{text[:60]}'")
        except Exception as e:
            print(f"  [{lang}] synth FAIL: {e}")
    print()

    results = []
    for idx, (lang, ref, pcm) in enumerate(audio_cache, 1):
        print(f"── {idx}/{len(audio_cache)}  [{lang}]  '{ref[:60]}'")
        s_txt, s_ttfb, s_total = await sarvam_test(pcm, lang)
        print(f"   Sarvam     : ttfb={s_ttfb}ms total={s_total}ms  → {s_txt!r}")
        e_txt, e_ttfb, e_total = await elevenlabs_test(pcm, lang)
        print(f"   ElevenLabs : ttfb={e_ttfb}ms total={e_total}ms  → {e_txt!r}")
        s_wer = wer(ref, s_txt) if not s_txt.startswith("(") else None
        e_wer = wer(ref, e_txt) if not e_txt.startswith("(") else None
        print(f"   WER        : Sarvam={s_wer}%  ElevenLabs={e_wer}%\n")
        results.append({"lang":lang,"ref":ref,
                        "sarvam":{"text":s_txt,"ttfb":s_ttfb,"total":s_total,"wer":s_wer},
                        "el":    {"text":e_txt,"ttfb":e_ttfb,"total":e_total,"wer":e_wer}})

    # Aggregate
    print(f"\n{'═'*100}\n  SUMMARY\n{'═'*100}\n")
    for engine, name in [("sarvam","Sarvam saaras:v3"),("el","ElevenLabs scribe_v2_realtime")]:
        ttfbs = [r[engine]["ttfb"] for r in results if r[engine]["ttfb"]]
        totals = [r[engine]["total"] for r in results if r[engine]["total"]]
        wers = [r[engine]["wer"] for r in results if isinstance(r[engine]["wer"],(int,float))]
        if not ttfbs:
            print(f"  {name}: no successful runs"); continue
        print(f"  {name}")
        print(f"     TTFB   median {int(statistics.median(ttfbs))}ms  min {min(ttfbs)}ms  max {max(ttfbs)}ms")
        print(f"     Total  median {int(statistics.median(totals))}ms")
        print(f"     WER    mean {round(statistics.mean(wers),1) if wers else '—'}%  median {round(statistics.median(wers),1) if wers else '—'}%")
        print(f"     Success {len(ttfbs)}/{len(results)}\n")

    print(f"  Per-language WER:")
    for lang in ("te","en","hi"):
        lr = [r for r in results if r["lang"]==lang]
        if not lr: continue
        sw = [r["sarvam"]["wer"] for r in lr if isinstance(r["sarvam"]["wer"],(int,float))]
        ew = [r["el"]["wer"] for r in lr if isinstance(r["el"]["wer"],(int,float))]
        sm = round(statistics.median(sw),1) if sw else "—"
        em = round(statistics.median(ew),1) if ew else "—"
        print(f"     {lang}: Sarvam {sm}%   ElevenLabs {em}%   (n={len(lr)})")

    with open("/tmp/stt_benchmark_results.json","w") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n  Raw: /tmp/stt_benchmark_results.json")


if __name__ == "__main__":
    asyncio.run(main())
