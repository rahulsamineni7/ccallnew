#!/usr/bin/env python3
"""End-to-end Telugu conversation TTS test.
Simulates 3 real booking conversations and synthesizes EVERY agent reply.
Saves each turn's audio as separate WAV files so you can listen.
"""
import asyncio, os, sys, time, struct, statistics
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
from cartesia import AsyncCartesia
import audioop

API_KEY = os.environ.get("CARTESIA_API_KEY", "")
print(f"Using key: {API_KEY[:18]}...")

VOICE_ID = "bec003e2-3cb3-429c-8468-206a393c67ad"
MODEL = "sonic-3.5"

# ──────────────────────────────────────────────────────────────────────
# Three full Telugu booking conversations — agent replies only
# ──────────────────────────────────────────────────────────────────────
CONVERSATIONS = {
    "conv1_simple_booking": [
        ("te", "నమస్తే, AIG హాస్పిటల్ ENT డిపార్ట్‌మెంట్. మీకు ఎలా సహాయం చేయగలను?"),
        ("te", "మీరు డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ తీసుకోవాలనుకుంటున్నారా?"),
        ("te", "ఇది కొత్త పేషెంట్ లేదా ఫాలో-అప్ విజిట్?"),
        ("te", "ఎప్పుడు కావాలి?"),
        ("te", "ఏ సమయానికి కావాలి?"),
        ("te", "ఒక్క నిమిషం, చెక్ చేస్తాను."),
        ("te", "ఆ సమయం అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
        ("te", "మీ పేరు ఏమిటి?"),
        ("te", "మీ పది అంకెల ఫోన్ నంబర్ చెప్పండి."),
        ("te", "రాహుల్ కుమార్, తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి, జూన్ ముప్పైవ తేదీ మూడు గంటలకి శ్రీనివాస్ గారితో. సరేనా?"),
        ("te", "బుకింగ్ చేస్తున్నాను."),
        ("te", "బుకింగ్ పూర్తయింది, ఇంకేమైనా సహాయం కావాలా?"),
        ("te", "ధన్యవాదాలు, జాగ్రత్త."),
    ],
    "conv2_mind_changes": [
        ("te", "ఎప్పుడు కావాలి?"),
        ("te", "మంగళవారం ఒంటి గంటకు అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
        ("te", "సరే, మంగళవారం రెండు గంటలకి అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
        ("te", "అలాగే, మంగళవారం మూడు గంటలకు అందుబాటులో ఉంది, బుక్ చేయమంటారా?"),
        ("te", "మంచిది, మంగళవారం నాలుగు గంటలకు అందుబాటులో ఉంది, ఇదే ఫైనల్ చేద్దామా?"),
        ("te", "మీ పేరు ఏమిటి?"),
    ],
    "conv3_walkin_redirect": [
        ("te", "డాక్టర్ అమ్జద్ గారు వాక్-ఇన్ మాత్రమే, బుకింగ్ అక్కర్లేదు. మీకు ఇంకేమైనా సహాయం కావాలా?"),
        ("te", "డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ తీసుకోవాలనుకుంటున్నారా?"),
        ("hi", "ठीक है, मैं डॉक्टर श्रीनिवास के साथ अपॉइंटमेंट बुक करता हूँ।"),
        ("en", "Sorry, I didn't catch that. Could you say that again?"),
        ("te", "క్షమించండి, మళ్ళీ చెప్పగలరా?"),
    ],
}


def write_wav_mulaw(path, audio_bytes):
    """Wrap raw 8kHz μ-law in a WAV header."""
    n_samples = len(audio_bytes)
    with open(path, "wb") as f:
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + n_samples))
        f.write(b"WAVE")
        f.write(b"fmt ")
        f.write(struct.pack("<I", 18))
        f.write(struct.pack("<H", 7))   # μ-law
        f.write(struct.pack("<H", 1))   # mono
        f.write(struct.pack("<I", 8000))
        f.write(struct.pack("<I", 8000))
        f.write(struct.pack("<H", 1))
        f.write(struct.pack("<H", 8))
        f.write(struct.pack("<H", 0))
        f.write(b"data")
        f.write(struct.pack("<I", n_samples))
        f.write(audio_bytes)


async def synthesize(ws, text, lang):
    """Send text and collect audio. Returns (ttfb_ms, total_ms, bytes)."""
    t0 = time.time()
    output = await ws.send(
        model_id=MODEL, transcript=text,
        voice={"mode": "id", "id": VOICE_ID},
        output_format={"container": "raw", "encoding": "pcm_mulaw", "sample_rate": 8000},
        language=lang, stream=True,
    )
    first_at = None
    audio = bytearray()
    async for chunk in output:
        if hasattr(chunk, "audio") and chunk.audio:
            if first_at is None: first_at = time.time()
            audio.extend(chunk.audio)
    t_end = time.time()
    return (int((first_at - t0)*1000) if first_at else None,
            int((t_end - t0)*1000),
            bytes(audio))


async def run_conversation(client, name, turns, save_dir):
    print(f"\n{'='*80}")
    print(f"  {name}  ({len(turns)} turns)")
    print(f"{'='*80}")
    os.makedirs(save_dir, exist_ok=True)

    ttfbs = []
    totals = []
    bytes_total = 0
    full_audio = bytearray()

    # Open ONE persistent WS for whole conversation (matches our production setup)
    ws = await client.tts.websocket()
    print(f"  [WS opened, persistent for whole conversation]")
    t_start = time.time()

    for i, (lang, text) in enumerate(turns, 1):
        ttfb, total, audio = await synthesize(ws, text, lang)
        # First few words preview
        preview = text[:50] + ("..." if len(text) > 50 else "")
        print(f"  T{i:>2} [{lang}] TTFB={ttfb:>4}ms total={total:>4}ms bytes={len(audio):>6}  {preview}")
        ttfbs.append(ttfb)
        totals.append(total)
        bytes_total += len(audio)
        full_audio.extend(audio)
        # Save each turn
        write_wav_mulaw(f"{save_dir}/turn_{i:02d}_{lang}.wav", audio)

    await ws.close()
    wall = int((time.time() - t_start) * 1000)

    # Save full conversation as one WAV
    write_wav_mulaw(f"{save_dir}/_full_conversation.wav", bytes(full_audio))

    print(f"\n  ── stats ──")
    valid_ttfbs = [t for t in ttfbs if t]
    valid_totals = [t for t in totals if t]
    if valid_ttfbs:
        print(f"  TTFB     median={int(statistics.median(valid_ttfbs))}ms  min={min(valid_ttfbs)}ms  max={max(valid_ttfbs)}ms  cold={valid_ttfbs[0]}ms warm-median={int(statistics.median(valid_ttfbs[1:])) if len(valid_ttfbs)>1 else valid_ttfbs[0]}ms")
    if valid_totals:
        print(f"  Total/turn median={int(statistics.median(valid_totals))}ms")
    print(f"  Bytes total={bytes_total} ({bytes_total/1024:.1f}KB)  ≈ {bytes_total/8000:.1f}s of audio")
    print(f"  Wall clock end-to-end: {wall}ms")
    print(f"  Saved {len(turns)} per-turn WAVs + 1 full conversation in {save_dir}/")


async def main():
    client = AsyncCartesia(api_key=API_KEY)

    # Sanity check: ping API
    print("\n=== Verifying API key works ===")
    try:
        ws = await client.tts.websocket()
        t0 = time.time()
        output = await ws.send(
            model_id=MODEL, transcript="హలో", voice={"mode": "id", "id": VOICE_ID},
            output_format={"container": "raw", "encoding": "pcm_mulaw", "sample_rate": 8000},
            language="te", stream=True,
        )
        first = None
        async for ch in output:
            if hasattr(ch, "audio") and ch.audio:
                if first is None: first = time.time(); break
        await ws.close()
        if first:
            print(f"  ✅ API key works, first audio in {int((first-t0)*1000)}ms")
        else:
            print("  ⚠️  Got no audio back")
            return
    except Exception as e:
        print(f"  ❌ API key test failed: {e}")
        return

    # Run all 3 conversations
    out_root = "/tmp/tts_conversations"
    os.makedirs(out_root, exist_ok=True)
    for name, turns in CONVERSATIONS.items():
        await run_conversation(client, name, turns, f"{out_root}/{name}")

    print(f"\n\n{'='*80}\n  ALL AUDIO SAVED TO: {out_root}/\n{'='*80}")
    print(f"  Use: scp -r ubuntu@3.89.97.245:{out_root}/ ./tts_output/  to download")


if __name__ == "__main__":
    asyncio.run(main())
