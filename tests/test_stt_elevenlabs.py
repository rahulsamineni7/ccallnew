#!/usr/bin/env python3
"""ElevenLabs scribe_v1 batch STT benchmark — same samples as Sarvam test."""
import os, sys, time, statistics, json, re
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

import asyncio
from cartesia import AsyncCartesia

EL_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
CARTESIA_KEY = os.environ.get("CARTESIA_API_KEY", "")
CARTESIA_VOICE = "bec003e2-3cb3-429c-8468-206a393c67ad"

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


def pcm_to_wav(pcm: bytes, sr=16000) -> bytes:
    import struct
    n = len(pcm)
    hdr = (b'RIFF' + struct.pack('<I', 36+n) + b'WAVE'
           + b'fmt ' + struct.pack('<IHHIIHH', 16,1,1,sr,sr*2,2,16)
           + b'data' + struct.pack('<I', n))
    return hdr + pcm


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


def elevenlabs_batch(wav_bytes, lang):
    """ElevenLabs scribe_v1 REST API."""
    import httpx
    lang_iso = {"te":"tel","hi":"hin","en":"eng"}.get(lang)
    t0 = time.time()
    try:
        data = {"model_id": "scribe_v1"}
        if lang_iso:
            data["language_code"] = lang_iso
        with httpx.Client(timeout=30) as cli:
            r = cli.post(
                "https://api.elevenlabs.io/v1/speech-to-text",
                headers={"xi-api-key": EL_KEY},
                files={"file": ("sample.wav", wav_bytes, "audio/wav")},
                data=data,
            )
        elapsed = int((time.time() - t0) * 1000)
        if r.status_code != 200:
            return (f"(HTTP {r.status_code}: {r.text[:120]})", None, elapsed)
        j = r.json()
        text = j.get("text") or j.get("transcript") or ""
        return (text.strip(), elapsed, elapsed)
    except Exception as e:
        return (f"(error: {type(e).__name__}: {str(e)[:80]})", None, None)


async def main():
    print(f"\n{'═'*100}\n  ELEVENLABS STT BENCHMARK · {len(SAMPLES)} samples\n{'═'*100}\n")

    print("Synthesizing audio...")
    client = AsyncCartesia(api_key=CARTESIA_KEY)
    audio = []
    for lang, text in SAMPLES:
        try:
            pcm = await asyncio.wait_for(synth(client, text, lang), timeout=15)
            audio.append((lang, text, pcm_to_wav(pcm)))
            print(f"  [{lang}] {len(pcm):>7}B  '{text[:60]}'")
        except Exception as e:
            print(f"  [{lang}] synth fail: {e}")
    print()

    results = []
    for i, (lang, ref, wav) in enumerate(audio, 1):
        print(f"── {i}/{len(audio)}  [{lang}]  '{ref[:60]}'")
        txt, ttfb, total = await asyncio.to_thread(elevenlabs_batch, wav, lang)
        w = wer(ref, txt) if not txt.startswith("(") else None
        print(f"   total={total}ms  WER={w}%  → {txt!r}\n")
        results.append({"lang":lang,"ref":ref,"text":txt,"latency_ms":total,"wer":w})

    print(f"\n{'═'*100}\n  SUMMARY — ElevenLabs scribe_v1\n{'═'*100}\n")
    lats = [r["latency_ms"] for r in results if r["latency_ms"]]
    wers = [r["wer"] for r in results if isinstance(r["wer"],(int,float))]
    if lats:
        print(f"  Latency median: {int(statistics.median(lats))}ms  min/max: {min(lats)}/{max(lats)}ms")
        print(f"  WER mean: {round(statistics.mean(wers),1)}%   median: {round(statistics.median(wers),1)}%")
        print(f"  Success: {len(lats)}/{len(results)}")
    else:
        print("  No successful runs")

    print(f"\n  Per-language WER:")
    for lang in ("te","en","hi"):
        lr = [r for r in results if r["lang"]==lang]
        if not lr: continue
        lw = [r["wer"] for r in lr if isinstance(r["wer"],(int,float))]
        med = round(statistics.median(lw),1) if lw else "—"
        print(f"     {lang}: {med}%   (n={len(lr)})")

    with open("/tmp/elevenlabs_results.json","w") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n  Raw: /tmp/elevenlabs_results.json")


if __name__ == "__main__":
    asyncio.run(main())
