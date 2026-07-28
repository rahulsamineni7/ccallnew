#!/usr/bin/env python3
"""Cartesia TTS latency benchmark — compare max_buffer_delay_ms values.

Measures time-to-first-audio over the persistent WebSocket for our actual
production agent replies (Telugu+English). Runs each config N times and
reports median/p25/p75/min/max so we can see the real impact.
"""
import os, sys, time, asyncio, statistics, json
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

from cartesia import AsyncCartesia

API_KEY = os.environ.get("CARTESIA_API_KEY", "")
VOICE_ID = "bec003e2-3cb3-429c-8468-206a393c67ad"
MODEL = "sonic-3.5"

# Production agent reply shapes
SAMPLES = [
    ("te", "ఆ సమయం అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
    ("te", "డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ తీసుకోవాలనుకుంటున్నారా?"),
    ("te", "ఎప్పుడు కావాలి?"),
    ("te", "ఒక్క నిమిషం, చెక్ చేస్తాను."),
    ("te", "మీ పేరు ఏమిటి?"),
    ("en", "Yes, the appointment is available. Should I book it?"),
    ("en", "What date would you prefer?"),
]

# Buffer values to test
BUFFER_VALUES = [None, 0, 50, 100, 200, 500, 3000]  # None = don't send the param (current behavior)

RUNS_PER_CONFIG = 3   # take median of N runs


async def measure_one(ws, text, lang, buffer_ms):
    """Send one TTS request, measure ms until first audio chunk arrives."""
    kwargs = {
        "model_id": MODEL,
        "transcript": text,
        "voice": {"mode": "id", "id": VOICE_ID},
        "output_format": {"container": "raw", "encoding": "pcm_mulaw", "sample_rate": 8000},
        "language": lang,
        "stream": True,
    }
    if buffer_ms is not None:
        kwargs["max_buffer_delay_ms"] = buffer_ms

    t0 = time.time()
    output = await ws.send(**kwargs)
    first_at = None
    total_bytes = 0
    async for chunk in output:
        if hasattr(chunk, "audio") and chunk.audio:
            if first_at is None:
                first_at = time.time()
            total_bytes += len(chunk.audio)
    if first_at is None:
        return None, None, 0
    ttfb_ms = int((first_at - t0) * 1000)
    total_ms = int((time.time() - t0) * 1000)
    return ttfb_ms, total_ms, total_bytes


async def main():
    if not API_KEY:
        print("CARTESIA_API_KEY missing"); return
    client = AsyncCartesia(api_key=API_KEY)

    print(f"\n{'═'*100}")
    print(f"  CARTESIA TTS BUFFER BENCHMARK — sonic-3.5, mulaw@8kHz")
    print(f"  {len(SAMPLES)} samples × {RUNS_PER_CONFIG} runs × {len(BUFFER_VALUES)} configs")
    print(f"{'═'*100}\n")

    results = {}  # buffer_ms → list of ttfb_ms across all (sample, run)

    for buffer_ms in BUFFER_VALUES:
        label = "DEFAULT (unset)" if buffer_ms is None else f"{buffer_ms}ms"
        print(f"── Config: max_buffer_delay_ms = {label}")
        # Fresh WS per config to make timings comparable (no warm-state bias)
        ws = await client.tts.websocket()
        all_ttfbs = []
        for sample_idx, (lang, text) in enumerate(SAMPLES):
            sample_ttfbs = []
            for run in range(RUNS_PER_CONFIG):
                ttfb, total, nbytes = await measure_one(ws, text, lang, buffer_ms)
                if ttfb is None:
                    print(f"   [{lang}] sample{sample_idx+1} run{run+1}: NO AUDIO")
                    continue
                sample_ttfbs.append(ttfb)
                await asyncio.sleep(0.1)  # brief gap between runs
            if sample_ttfbs:
                med = int(statistics.median(sample_ttfbs))
                preview = text[:40].replace('\n', ' ')
                print(f"   [{lang}] sample{sample_idx+1} median TTFB={med:>4}ms  ({sample_ttfbs})  '{preview}...'")
                all_ttfbs.extend(sample_ttfbs)
        await ws.close()
        results[label] = all_ttfbs
        if all_ttfbs:
            print(f"   ► Overall median: {int(statistics.median(all_ttfbs))}ms  p25={int(statistics.quantiles(all_ttfbs, n=4)[0])}ms  p75={int(statistics.quantiles(all_ttfbs, n=4)[2])}ms  min={min(all_ttfbs)}  max={max(all_ttfbs)}  n={len(all_ttfbs)}")
        print()

    # Comparison table
    print(f"\n{'═'*100}\n  COMPARISON\n{'═'*100}\n")
    print(f"  {'config':<20}  {'median':>8}  {'p25':>8}  {'p75':>8}  {'min':>6}  {'max':>6}  {'n':>4}")
    print(f"  {'-'*20}  {'-'*8}  {'-'*8}  {'-'*8}  {'-'*6}  {'-'*6}  {'-'*4}")
    baseline_med = None
    for label, ttfbs in results.items():
        if not ttfbs:
            print(f"  {label:<20}   no data")
            continue
        med = int(statistics.median(ttfbs))
        p25 = int(statistics.quantiles(ttfbs, n=4)[0])
        p75 = int(statistics.quantiles(ttfbs, n=4)[2])
        diff = ""
        if "DEFAULT" in label:
            baseline_med = med
        elif baseline_med:
            d = med - baseline_med
            diff = f"  ({'+' if d>=0 else ''}{d}ms vs default)"
        print(f"  {label:<20}  {med:>6}ms  {p25:>6}ms  {p75:>6}ms  {min(ttfbs):>4}ms  {max(ttfbs):>4}ms  {len(ttfbs):>4}{diff}")

    print()
    with open("/tmp/cartesia_buffer_results.json", "w") as f:
        json.dump({k: v for k, v in results.items()}, f, indent=2)
    print(f"  Raw: /tmp/cartesia_buffer_results.json")


if __name__ == "__main__":
    asyncio.run(main())
