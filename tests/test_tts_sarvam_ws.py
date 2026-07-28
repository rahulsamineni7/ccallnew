#!/usr/bin/env python3
"""TTS latency — Sarvam WebSocket (bulbul:v2) vs Cartesia sonic-3.5.

Per Sarvam docs: wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v2
  - Header: Api-Subscription-Key
  - Send {"type":"config",...} once
  - Send {"type":"text","data":{"text":"..."}}
  - Receive {"type":"audio","data":{"audio": base64, "content_type": "audio/mp3"}}
  - {"type":"event","data":{"event_type":"final"}} when done

This is REAL streaming over WS — apples-to-apples vs Cartesia.
"""
import os, sys, asyncio, time, statistics, json, base64
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

import websockets
from cartesia import AsyncCartesia

CARTESIA_KEY = os.environ.get("CARTESIA_API_KEY", "")
SARVAM_KEY = os.environ.get("SARVAM_API_KEY", "")
CARTESIA_VOICE = "bec003e2-3cb3-429c-8468-206a393c67ad"

SAMPLES = [
    ("te", "ఆ సమయం అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
    ("te", "డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ తీసుకోవాలనుకుంటున్నారా?"),
    ("te", "ఎప్పుడు కావాలి?"),
    ("te", "ఒక్క నిమిషం, చెక్ చేస్తాను."),
    ("te", "మీ పేరు ఏమిటి?"),
    ("te", "మీ పది అంకెల ఫోన్ నంబర్ చెప్పండి"),
    ("te", "బుకింగ్ పూర్తయింది, ఇంకేమైనా సహాయం కావాలా?"),
]
RUNS = 3


# ── Cartesia (warm WS, μ-law 8kHz)
async def cartesia_one(ws, text, lang):
    t0 = time.time()
    output = await ws.send(
        model_id="sonic-3.5", transcript=text,
        voice={"mode":"id","id":CARTESIA_VOICE},
        output_format={"container":"raw","encoding":"pcm_mulaw","sample_rate":8000},
        language=lang, stream=True,
    )
    first_at = None
    async for chunk in output:
        if hasattr(chunk, "audio") and chunk.audio:
            if first_at is None: first_at = time.time()
    if first_at is None: return None, None
    return int((first_at-t0)*1000), int((time.time()-t0)*1000)


# ── Sarvam WebSocket (bulbul:v2, MP3 @ 8kHz)
async def sarvam_ws_one(ws, text, lang):
    lang_map = {"te":"te-IN", "hi":"hi-IN", "en":"en-IN"}
    sarvam_lang = lang_map.get(lang, "te-IN")
    t0 = time.time()
    # Send text
    await ws.send(json.dumps({"type":"text","data":{"text": text}}))
    # Force immediate processing (don't wait for min_buffer_size)
    await ws.send(json.dumps({"type":"flush"}))
    first_at = None
    done = False
    while not done:
        try:
            msg = await asyncio.wait_for(ws.recv(), timeout=10)
        except asyncio.TimeoutError:
            return None, None
        try:
            data = json.loads(msg)
        except Exception:
            continue
        msg_type = data.get("type")
        if msg_type == "audio":
            if first_at is None: first_at = time.time()
        elif msg_type == "event" and data.get("data",{}).get("event_type") == "final":
            done = True
        elif msg_type == "error":
            print(f"   sarvam error: {data}")
            return None, None
    if first_at is None: return None, None
    return int((first_at-t0)*1000), int((time.time()-t0)*1000)


async def sarvam_open(lang):
    """Open a Sarvam WS with config. Reuse across all samples for fair comparison
    (matches our production persistent-WS pattern)."""
    lang_map = {"te":"te-IN","hi":"hi-IN","en":"en-IN"}
    url = "wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v2"
    ws = await websockets.connect(url, additional_headers={"Api-Subscription-Key": SARVAM_KEY})
    cfg = {
        "type": "config",
        "data": {
            "model": "bulbul:v2",
            "target_language_code": lang_map.get(lang, "te-IN"),
            "speaker": "anushka",
            "speech_sample_rate": "8000",   # telephony-match
            "output_audio_codec": "mp3",    # only codec actually supported
            "enable_preprocessing": False,
            "min_buffer_size": 50,
        }
    }
    await ws.send(json.dumps(cfg))
    return ws


async def main():
    print(f"\n{'═'*100}\n  TTS — Cartesia (warm WS) vs Sarvam (WebSocket bulbul:v2)\n  {len(SAMPLES)} samples × {RUNS} runs\n{'═'*100}\n")

    cart = AsyncCartesia(api_key=CARTESIA_KEY)
    cart_ws = await cart.tts.websocket()
    print("Cartesia WS open\n")

    # Open Sarvam WS once with te-IN config
    try:
        sarv_ws = await sarvam_open("te")
        print("Sarvam WS open (config sent)\n")
    except Exception as e:
        print(f"Sarvam connect failed: {e}")
        sarv_ws = None

    cart_ttfbs, cart_tot = [], []
    sarv_ttfbs, sarv_tot = [], []

    for idx, (lang, text) in enumerate(SAMPLES, 1):
        print(f"── {idx}/{len(SAMPLES)}  {text[:50]}")
        for run in range(RUNS):
            # Cartesia
            ct, cT = await cartesia_one(cart_ws, text, lang)
            if ct is not None:
                cart_ttfbs.append(ct); cart_tot.append(cT)
                print(f"   Cartesia run{run+1}  ttfb={ct:>4}ms  total={cT:>4}ms")
            # Sarvam
            if sarv_ws:
                try:
                    st, sT = await sarvam_ws_one(sarv_ws, text, lang)
                    if st is not None:
                        sarv_ttfbs.append(st); sarv_tot.append(sT)
                        print(f"   Sarvam   run{run+1}  ttfb={st:>4}ms  total={sT:>4}ms")
                    else:
                        print(f"   Sarvam   run{run+1}  NO AUDIO")
                except Exception as e:
                    print(f"   Sarvam   run{run+1}  ERROR: {e}")
                    # Try to recover the WS
                    try:
                        await sarv_ws.close()
                    except Exception: pass
                    try:
                        sarv_ws = await sarvam_open("te")
                    except Exception:
                        sarv_ws = None
            await asyncio.sleep(0.2)
        print()

    try: await cart_ws.close()
    except Exception: pass
    if sarv_ws:
        try: await sarv_ws.close()
        except Exception: pass

    # Summary
    print(f"\n{'═'*100}\n  SUMMARY\n{'═'*100}\n")
    print(f"  {'metric':<14}  {'CARTESIA':>20}  {'SARVAM WS':>20}  {'WINNER':>22}")
    print(f"  {'-'*14}  {'-'*20}  {'-'*20}  {'-'*22}")
    if cart_ttfbs and sarv_ttfbs:
        for label, c, s in [
            ("TTFB median", statistics.median(cart_ttfbs), statistics.median(sarv_ttfbs)),
            ("TTFB p25",    statistics.quantiles(cart_ttfbs,n=4)[0], statistics.quantiles(sarv_ttfbs,n=4)[0]),
            ("TTFB p75",    statistics.quantiles(cart_ttfbs,n=4)[2], statistics.quantiles(sarv_ttfbs,n=4)[2]),
            ("TTFB min",    min(cart_ttfbs), min(sarv_ttfbs)),
            ("TTFB max",    max(cart_ttfbs), max(sarv_ttfbs)),
            ("Total median",statistics.median(cart_tot), statistics.median(sarv_tot)),
        ]:
            c = int(c); s = int(s)
            w = "CARTESIA" if c < s else "SARVAM"
            d = abs(s-c)
            print(f"  {label:<14}  {c:>18}ms  {s:>18}ms  {w+f' (-{d}ms)':>22}")
        print(f"\n  Success: Cartesia {len(cart_ttfbs)}/{len(SAMPLES)*RUNS}  Sarvam {len(sarv_ttfbs)}/{len(SAMPLES)*RUNS}")
    else:
        print(f"  Cartesia {len(cart_ttfbs)}/{len(SAMPLES)*RUNS}, Sarvam {len(sarv_ttfbs)}/{len(SAMPLES)*RUNS}")

    with open("/tmp/tts_ws_compare.json","w") as f:
        json.dump({"cartesia":{"ttfb":cart_ttfbs,"total":cart_tot},
                   "sarvam_ws":{"ttfb":sarv_ttfbs,"total":sarv_tot}}, f, indent=2)
    print(f"\n  Raw: /tmp/tts_ws_compare.json")


if __name__ == "__main__":
    asyncio.run(main())
