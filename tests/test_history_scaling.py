#!/usr/bin/env python3
"""Scale-test conversation history.

Runs N-turn simulated conversations, measures Groq TTFT per turn,
and finds where latency starts increasing with history size.

Output: median TTFT per (call-length, turn-index) so we can see the bend.
"""
import sys, os, asyncio, time, statistics, json
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

# Disable real Cal.com / Sarvam / Cartesia paths — we want ONLY LLM latency
os.environ["USE_GROQ_LLM"] = "1"
os.environ["USE_BEDROCK"] = "0"   # pure Groq, no fallback noise

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb

USER_ID  = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

# Realistic turns to cycle through. We repeat to reach any target length.
TURN_TEMPLATES = [
    "నాకు ఒక అపాయింట్‌మెంట్ కావాలి",
    "డాక్టర్ శ్రీనివాస్",
    "కొత్త పేషెంట్",
    "రేపు",
    "మూడు గంటలకి",
    "నా పేరు రాహుల్",
    "7569247122",
    "yes ok",
    "ఆగండి, time మార్చండి, నాలుగు గంటలకి",
    "yes that works",
    "నా mobile number చెప్పాలా?",
    "Just confirm",
    "ok thanks",
    "do you have parking?",
    "okay",
    "what time does the clinic open?",
    "thanks for the info",
    "I want to book another one as well",
    "next Wednesday same time",
    "yes book it",
    "actually cancel that",
    "just the first booking",
    "ok done",
    "thanks bye",
]


async def fetch_agent_config():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    return r.data


async def run_call(turns_target):
    """Run a simulated call with `turns_target` user turns. Return per-turn TTFT list."""
    agent_data = await fetch_agent_config()
    settings = {
        "system_instruction": agent_data.get("system_prompt", ""),
        "voice_id": agent_data.get("voice_id"),
        "enable_calendar": True,
        "supported_languages": agent_data.get("supported_languages") or ["te"],
    }
    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings=settings,
        automation_rules=[],
        user_token=None,
        output_sample_rate=24000,
    )
    ag._detected_lang = "te"
    ag._lang_locked = True

    # Pre-warm
    import datetime as dt
    ist = dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)
    upcoming = [f"{('Today' if i==0 else 'Tomorrow' if i==1 else (ist+dt.timedelta(days=i)).strftime('%A'))}={(ist+dt.timedelta(days=i)).strftime('%A %B %d')}" for i in range(7)]
    static_sys = ag.OUTPUT_CONTRACT + ag.system_instruction
    dyn = f"[TODAY]: {ist.strftime('%A %Y-%m-%d')} IST.\n[UPCOMING DAYS]: {', '.join(upcoming)}"
    try:
        await ag._llm_warm([
            {"role":"system","content":static_sys},
            {"role":"system","content":dyn},
            {"role":"user","content":"నమస్తే"},
        ], max_tokens=4, temperature=0.0)
    except Exception:
        pass

    ttfts = []
    history_sizes = []
    for t in range(turns_target):
        user_text = TURN_TEMPLATES[t % len(TURN_TEMPLATES)]
        # Manually emulate one LLM streaming turn (skip TTS/STT for pure LLM measurement)
        ag.history.append({"role": "user", "content": user_text})
        # Build the same messages the real call would build
        ag._update_collected_state()
        msgs = [
            {"role": "system", "content": static_sys},
            {"role": "system", "content": dyn + ag._collected_state_line()},
        ] + ag._clean_history(ag.history)

        t0 = time.time()
        first_tok_at = None
        reply_chars = 0
        try:
            async for ev in ag._llm_call_stream(msgs, tools=ag._get_active_tools(), max_tokens=120, temperature=0.3):
                if ev.get("type") == "text_delta":
                    if first_tok_at is None:
                        first_tok_at = time.time()
                    reply_chars += len(ev.get("text",""))
                if ev.get("type") == "done":
                    break
        except Exception as e:
            print(f"  turn {t+1}: LLM err {e}")
            continue
        ttft = int((first_tok_at - t0) * 1000) if first_tok_at else None
        ttfts.append(ttft)
        history_sizes.append(len(ag.history))
        # Pretend the model replied — append a dummy assistant turn so history grows naturally
        ag.history.append({"role": "assistant", "content": f"[reply {t+1}]"})

    return ttfts, history_sizes


async def main():
    print(f"\n{'═'*100}")
    print(f"  HISTORY SCALING TEST — Groq Llama 3.3 70B")
    print(f"  Measures LLM TTFT vs growing history. No TTS/STT/tool execution.")
    print(f"{'═'*100}\n")

    targets = [8, 12, 16, 20, 24, 30, 40]
    all_results = {}
    for n in targets:
        print(f"── Running {n}-turn call ...")
        ttfts, sizes = await run_call(n)
        if not ttfts:
            print(f"   FAILED — no TTFT data")
            continue
        # Strip None
        clean = [(s, t) for s, t in zip(sizes, ttfts) if t is not None]
        if not clean:
            continue
        med = int(statistics.median([t for _, t in clean]))
        last3 = [t for _, t in clean[-3:]]
        print(f"   per-turn TTFT (history→TTFT): " + ", ".join([f"{s}→{t}ms" for s,t in clean]))
        print(f"   median={med}ms   last-3 mean={int(statistics.mean(last3))}ms\n")
        all_results[n] = clean

    # Aggregate per history-size bucket
    print(f"\n{'═'*100}\n  BEND-POINT ANALYSIS\n{'═'*100}\n")
    by_bucket = {}
    for n, pairs in all_results.items():
        for s, t in pairs:
            bucket = (s // 4) * 4   # 4-turn buckets
            by_bucket.setdefault(bucket, []).append(t)

    print(f"  {'history range':<14} {'median TTFT':>14} {'p75 TTFT':>14} {'samples':>10}")
    print(f"  {'-'*14} {'-'*14} {'-'*14} {'-'*10}")
    for b in sorted(by_bucket):
        tt = by_bucket[b]
        if not tt: continue
        med = int(statistics.median(tt))
        p75 = int(statistics.quantiles(tt, n=4)[2]) if len(tt) >= 4 else med
        print(f"  {b}-{b+3:<11} {med:>12}ms {p75:>12}ms {len(tt):>10}")

    # Recommend threshold: where median jumps >40% above baseline
    sorted_buckets = sorted(by_bucket.items())
    if sorted_buckets:
        baseline = statistics.median(sorted_buckets[0][1])
        print(f"\n  Baseline (smallest bucket): {int(baseline)}ms")
        for b, tt in sorted_buckets:
            med = statistics.median(tt)
            pct = int((med / baseline - 1) * 100)
            marker = "  ← BEND" if med > baseline * 1.4 else ""
            print(f"  bucket {b:>3}-{b+3}: {int(med):>4}ms  ({'+' if pct>=0 else ''}{pct}% vs baseline){marker}")

    with open("/tmp/history_scaling.json","w") as f:
        json.dump({n: pairs for n, pairs in all_results.items()}, f, indent=2)
    print(f"\n  Raw: /tmp/history_scaling.json")


if __name__ == "__main__":
    asyncio.run(main())
