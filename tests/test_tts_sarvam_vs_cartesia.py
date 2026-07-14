#!/usr/bin/env python3
"""TTS latency benchmark — Sarvam Bulbul vs Cartesia sonic-3.5.

Measures TTFB (time-to-first-audio-chunk) over the streaming endpoints,
on the exact production text shapes we send today.

Production output format: μ-law 8kHz (telephony).
"""
import os, sys, asyncio, time, statistics, json, base64, struct
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

from cartesia import AsyncCartesia

CARTESIA_KEY = os.environ.get("CARTESIA_API_KEY", "")
SARVAM_KEY = os.environ.get("SARVAM_API_KEY", "")
CARTESIA_VOICE = "bec003e2-3cb3-429c-8468-206a393c67ad"
print(f"[KEYS] cartesia={bool(CARTESIA_KEY)} sarvam={bool(SARVAM_KEY)}")

# Real production reply shapes from your logs
SAMPLES = [
    ("te", "ఆ సమయం అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
    ("te", "డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ తీసుకోవాలనుకుంటున్నారా?"),
    ("te", "ఎప్పుడు కావాలి?"),
    ("te", "ఒక్క నిమిషం, చెక్ చేస్తాను."),
    ("te", "మీ పేరు ఏమిటి?"),
    ("te", "మీ పది అంకెల ఫోన్ నంబర్ చెప్పండి"),
    ("te", "బుకింగ్ పూర్తయింది, ఇంకేమైనా సహాయం కావాలా?"),
]

RUNS_PER_SAMPLE = 3
TIMEOUT = 15


# ──────────────────────────────────────────────────────────────────
# Cartesia streaming TTS — same path used in production
# ──────────────────────────────────────────────────────────────────
async def cartesia_one(ws, text, lang):
    t0 = time.time()
    output = await ws.send(
        model_id="sonic-3.5", transcript=text,
        voice={"mode":"id", "id":CARTESIA_VOICE},
        output_format={"container":"raw", "encoding":"pcm_mulaw", "sample_rate":8000},
        language=lang, stream=True,
    )
    first_at = None
    total_bytes = 0
    async for chunk in output:
        if hasattr(chunk, "audio") and chunk.audio:
            if first_at is None:
                first_at = time.time()
            total_bytes += len(chunk.audio)
    if first_at is None:
        return None, None, 0
    ttfb = int((first_at - t0) * 1000)
    total = int((time.time() - t0) * 1000)
    return ttfb, total, total_bytes


# ──────────────────────────────────────────────────────────────────
# Sarvam TTS streaming — over httpx (Sarvam exposes /text-to-speech-streaming)
# ──────────────────────────────────────────────────────────────────
def sarvam_one(text, lang):
    """Sarvam TTS via REST streaming. Returns (ttfb_ms, total_ms, bytes)."""
    import httpx
    lang_map = {"te":"te-IN", "hi":"hi-IN", "en":"en-IN"}
    sarvam_lang = lang_map.get(lang, "te-IN")
    t0 = time.time()
    first_at = None
    nbytes = 0
    try:
        # Sarvam's bulbul-v2 streaming endpoint
        with httpx.stream(
            "POST",
            "https://api.sarvam.ai/text-to-speech",
            headers={"api-subscription-key": SARVAM_KEY, "Content-Type": "application/json"},
            json={
                "inputs": [text],
                "target_language_code": sarvam_lang,
                "speaker": "anushka",     # Female voice
                "model": "bulbul:v2",
                "speech_sample_rate": 8000,
                "enable_preprocessing": False,
            },
            timeout=TIMEOUT,
        ) as r:
            if r.status_code != 200:
                err = r.read().decode()[:200]
                return None, None, 0, f"HTTP {r.status_code}: {err}"
            for chunk in r.iter_bytes(chunk_size=4096):
                if chunk:
                    if first_at is None:
                        first_at = time.time()
                    nbytes += len(chunk)
        if first_at is None:
            return None, None, 0, "no audio"
        ttfb = int((first_at - t0) * 1000)
        total = int((time.time() - t0) * 1000)
        return ttfb, total, nbytes, None
    except Exception as e:
        return None, None, 0, f"{type(e).__name__}: {e}"


# ──────────────────────────────────────────────────────────────────
# Main
# ──────────────────────────────────────────────────────────────────
async def main():
    print(f"\n{'═'*100}")
    print(f"  TTS LATENCY — Cartesia sonic-3.5 vs Sarvam bulbul:v2")
    print(f"  {len(SAMPLES)} samples × {RUNS_PER_SAMPLE} runs each, μ-law 8kHz output")
    print(f"{'═'*100}\n")

    cart = AsyncCartesia(api_key=CARTESIA_KEY)
    cart_ws = await cart.tts.websocket()
    print("Cartesia WS opened (warm).\n")

    cart_ttfbs, cart_totals = [], []
    sarv_ttfbs, sarv_totals = [], []

    for idx, (lang, text) in enumerate(SAMPLES, 1):
        print(f"── {idx}/{len(SAMPLES)}  [{lang}]  '{text[:50]}'")
        for run in range(RUNS_PER_SAMPLE):
            # Cartesia
            c_ttfb, c_total, c_bytes = await cartesia_one(cart_ws, text, lang)
            if c_ttfb is not None:
                cart_ttfbs.append(c_ttfb); cart_totals.append(c_total)
                print(f"   Cartesia run{run+1}: ttfb={c_ttfb:>4}ms total={c_total:>5}ms bytes={c_bytes:>6}")
            else:
                print(f"   Cartesia run{run+1}: FAILED")

            # Sarvam (sync — run in thread)
            s_ttfb, s_total, s_bytes, s_err = await asyncio.to_thread(sarvam_one, text, lang)
            if s_ttfb is not None:
                sarv_ttfbs.append(s_ttfb); sarv_totals.append(s_total)
                print(f"   Sarvam   run{run+1}: ttfb={s_ttfb:>4}ms total={s_total:>5}ms bytes={s_bytes:>6}")
            else:
                print(f"   Sarvam   run{run+1}: FAILED — {s_err}")
            await asyncio.sleep(0.2)
        print()

    await cart_ws.close()

    # Summary
    print(f"\n{'═'*100}\n  SUMMARY\n{'═'*100}\n")
    print(f"  {'metric':<14}  {'CARTESIA':>20}  {'SARVAM':>20}  {'WINNER':>16}")
    print(f"  {'-'*14}  {'-'*20}  {'-'*20}  {'-'*16}")
    if cart_ttfbs and sarv_ttfbs:
        cm = int(statistics.median(cart_ttfbs))
        sm = int(statistics.median(sarv_ttfbs))
        winner = "CARTESIA" if cm < sm else "SARVAM"
        print(f"  {'TTFB median':<14}  {cm:>18}ms  {sm:>18}ms  {winner+f' (-{abs(sm-cm)}ms)':>16}")
        ct = int(statistics.median(cart_totals))
        st = int(statistics.median(sarv_totals))
        winner = "CARTESIA" if ct < st else "SARVAM"
        print(f"  {'Total median':<14}  {ct:>18}ms  {st:>18}ms  {winner+f' (-{abs(st-ct)}ms)':>16}")
        print()
        for label, c_list, s_list in [("TTFB p25", cart_ttfbs, sarv_ttfbs), ("TTFB p75", cart_ttfbs, sarv_ttfbs), ("TTFB min", cart_ttfbs, sarv_ttfbs), ("TTFB max", cart_ttfbs, sarv_ttfbs)]:
            if "p25" in label:
                c = int(statistics.quantiles(c_list, n=4)[0]); s = int(statistics.quantiles(s_list, n=4)[0])
            elif "p75" in label:
                c = int(statistics.quantiles(c_list, n=4)[2]); s = int(statistics.quantiles(s_list, n=4)[2])
            elif "min" in label:
                c = min(c_list); s = min(s_list)
            else:
                c = max(c_list); s = max(s_list)
            print(f"  {label:<14}  {c:>18}ms  {s:>18}ms")
        print(f"\n  Success: Cartesia {len(cart_ttfbs)}/{len(SAMPLES)*RUNS_PER_SAMPLE}   Sarvam {len(sarv_ttfbs)}/{len(SAMPLES)*RUNS_PER_SAMPLE}")
    else:
        print(f"  Cartesia runs: {len(cart_ttfbs)}/{len(SAMPLES)*RUNS_PER_SAMPLE}")
        print(f"  Sarvam runs: {len(sarv_ttfbs)}/{len(SAMPLES)*RUNS_PER_SAMPLE}")

    with open("/tmp/tts_compare.json", "w") as f:
        json.dump({"cartesia":{"ttfb":cart_ttfbs,"total":cart_totals},
                   "sarvam":{"ttfb":sarv_ttfbs,"total":sarv_totals}}, f, indent=2)
    print(f"\n  Raw: /tmp/tts_compare.json")


if __name__ == "__main__":
    asyncio.run(main())
