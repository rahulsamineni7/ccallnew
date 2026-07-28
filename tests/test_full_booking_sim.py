#!/usr/bin/env python3
"""End-to-end booking simulation — uses the LIVE GroqAgent in-process
to drive a realistic Telugu booking conversation. Measures per-turn:
  - LLM TTFT
  - Tool execution
  - Total turn time
  - Whether the booking completed

Bypasses Vobiz/Cartesia/Sarvam (we're not testing audio paths here —
we're testing the LLM+tool flow with the new Groq-primary stack and
the improved prompt).
"""
import sys, asyncio, time, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb

USER_ID  = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"  # AIG outbound

# Realistic Telugu booking conversation — what a real caller might say
TURNS = [
    "నాకు డాక్టర్ శ్రీనివాస్ గారితో అపాయింట్‌మెంట్ కావాలి",
    "కొత్త పేషెంట్",
    "Wednesday",                    # weekday test — should resolve to next Wed
    "yes correct",                  # confirm weekday→date resolution
    "మూడు గంటలకి",                  # 3 PM
    "నా పేరు రాహుల్ కుమార్",
    "7569247122",
    "అవును సరే",                    # YES to readback
    "లేదు ధన్యవాదాలు",              # "no, thanks" — should NOT trigger immediate end_call
    "నాలుగు",                       # rating: 4
]


async def fetch_agent_config():
    """Load the production agent config + Google tokens."""
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent = r.data
    return agent


async def main():
    print("\n" + "═"*100)
    print("  END-TO-END BOOKING SIM — LIVE PROMPT + GROQ STACK")
    print("═"*100 + "\n")

    agent_data = await fetch_agent_config()
    print(f"Agent: {agent_data['name']}  voice_id={agent_data.get('voice_id','default')[:10]}..")
    print(f"Prompt length: {len(agent_data.get('system_prompt') or '')} chars\n")

    # Build the agent — mirrors how production builds it
    user_settings = {
        "system_instruction": agent_data.get("system_prompt", ""),
        "voice_id": agent_data.get("voice_id"),
        "enable_calendar": True,
        "supported_languages": agent_data.get("supported_languages") or ["te"],
    }
    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings=user_settings,
        automation_rules=[],
        user_token=None,
        output_sample_rate=24000,
    )
    print(f"Provider stack: groq_primary={ag._use_groq_primary} bedrock_fallback={ag._use_bedrock}")
    print(f"STT: {'ElevenLabs' if ag._use_elevenlabs_stt else 'Sarvam'}  (not exercised in this sim)\n")

    # Pre-warm
    import datetime as dt
    ist = dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)
    upcoming = [
        f"{('Today' if i==0 else 'Tomorrow' if i==1 else (ist+dt.timedelta(days=i)).strftime('%A'))}={(ist+dt.timedelta(days=i)).strftime('%A %B %d')}"
        for i in range(7)
    ]
    print(f"Today is {ist.strftime('%A %Y-%m-%d')}")
    print(f"Upcoming: {', '.join(upcoming)}\n")

    static_sys = ag.OUTPUT_CONTRACT + ag.system_instruction
    dyn_ctx = f"[TODAY]: {ist.strftime('%A %Y-%m-%d')} IST.\n[UPCOMING DAYS]: {', '.join(upcoming)}"

    warm_t0 = time.time()
    try:
        await ag._llm_warm([
            {"role":"system","content":static_sys},
            {"role":"system","content":dyn_ctx},
            {"role":"user","content":"నమస్తే"},
        ], max_tokens=4, temperature=0.0)
        print(f"[WARM] done in {int((time.time()-warm_t0)*1000)}ms\n")
    except Exception as e:
        print(f"[WARM] failed: {e}\n")

    # Lock language (matches what STT does after first turn)
    ag._detected_lang = "te"
    ag._lang_locked = True

    booking_happened = False
    end_called = False
    summary_rows = []

    for i, user_text in enumerate(TURNS, 1):
        print(f"── Turn {i}/{len(TURNS)} ─────────────────────────────────")
        print(f"  USER: {user_text}")
        t0 = time.time()
        agent_reply_parts = []
        first_audio_t = None
        try:
            async for data, audio in ag.process_text_stream(user_text):
                if isinstance(data, dict):
                    if data.get("agent"):
                        agent_reply_parts.append(data["agent"])
                    if data.get("action") == "hangup":
                        end_called = True
                if audio and first_audio_t is None:
                    first_audio_t = time.time()
        except Exception as e:
            print(f"  [ERROR] {type(e).__name__}: {e}")
            continue
        total_ms = int((time.time() - t0) * 1000)
        reply = " ".join(agent_reply_parts).strip() or "(no reply text)"
        first_audio_ms = int((first_audio_t - t0) * 1000) if first_audio_t else None
        # Detect booking
        for h in ag.history[-3:]:
            if isinstance(h, dict) and h.get("role") == "tool" and "Booking SUCCESSFUL" in str(h.get("content","")):
                booking_happened = True
        print(f"  AGENT ({total_ms}ms, first_audio={first_audio_ms}ms): {reply[:200]}")
        summary_rows.append({
            "turn": i, "user": user_text, "agent": reply, "total_ms": total_ms,
            "first_audio_ms": first_audio_ms, "end_called": end_called, "booking": booking_happened,
        })
        if end_called:
            print(f"  [END_CALL fired at turn {i}]")
            break
        print()

    # Summary
    print(f"\n{'═'*100}\n  SUMMARY\n{'═'*100}\n")
    print(f"  {'Turn':<5} {'User input':<35} {'Total ms':>10} {'First audio':>13}")
    print(f"  {'-'*5} {'-'*35} {'-'*10} {'-'*13}")
    for r in summary_rows:
        u = r['user'][:32] + ('..' if len(r['user'])>32 else '')
        print(f"  {r['turn']:<5} {u:<35} {r['total_ms']:>8}ms {str(r['first_audio_ms'] or '—'):>11}")

    total_times = [r['total_ms'] for r in summary_rows]
    if total_times:
        import statistics
        print(f"\n  Per-turn total latency: median={int(statistics.median(total_times))}ms  min={min(total_times)}ms  max={max(total_times)}ms")
    print(f"  Booking completed: {booking_happened}")
    print(f"  Premature end_call: {end_called and not booking_happened}")
    if booking_happened and not (end_called and not booking_happened):
        print(f"\n  ✅ FULL FLOW PASSED")
    else:
        print(f"\n  ⚠️  Issues — review the transcript above")


if __name__ == "__main__":
    asyncio.run(main())
