#!/usr/bin/env python3
"""Complex booking scenario — mind-changes, off-topic detours, rebooking.

Tests the agent's memory + flow handling across a realistic messy conversation:
1. Initial inquiry → date → off-topic (parking question) → recovery
2. Time given → caller changes their mind on the date → silent update
3. Phone collection → caller asks for hours → answer + return to flow
4. Final readback → YES → booking → second-thought "no actually next week"
5. Cancel/rebook flow

Pass criteria:
  - Off-topic answered AND flow resumed (not stuck)
  - Date mid-change recognized without re-confirming everything
  - Final booking uses LAST stated values, not earlier ones
  - No premature end_call
"""
import sys, os, asyncio, time, statistics, json
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

# Force Bedrock for this test
os.environ["USE_GROQ_LLM"] = "0"
os.environ["USE_BEDROCK"]  = "1"

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb

USER_ID  = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

# Complex realistic conversation
# Pattern: book → off-topic → resume → change mind → off-topic → resume → book → change again
SCENARIO = [
    ("నాకు డాక్టర్ శ్రీనివాస్ గారితో అపాయింట్‌మెంట్ కావాలి",            "expect: asks new/follow-up OR date"),
    ("కొత్త పేషెంట్",                                                   "expect: asks date"),
    ("Wednesday",                                                       "expect: confirms or asks for time"),
    ("yes correct",                                                     "expect: asks for time"),
    ("parking ఉందా hospital లో?",                                       "off-topic: should answer briefly + return to flow"),
    ("మూడు గంటలకి",                                                     "expect: scan_day call → SLOT result"),
    # MIND CHANGE: date
    ("ఆగండి, మూడు గంటలకి కాదు, నాలుగు గంటలకి",                           "MIND CHANGE: time → re-scan needed"),
    # OFF-TOPIC
    ("hospital hours ఏమిటి?",                                            "off-topic: answer + resume"),
    # Provide name
    ("నా పేరు రాహుల్ కుమార్",                                            "expect: asks for phone"),
    # Phone with mid-correction
    ("7569247...",                                                       "partial phone — should wait"),
    ("ఆగండి, 7569247122",                                                "complete phone — should readback"),
    # Readback YES
    ("అవును సరే",                                                        "expect: book_appointment call"),
    # SECOND THOUGHT after booking
    ("ఆగండి, ఈ booking cancel చేయండి, నాకు Friday కి కావాలి",            "MIND CHANGE post-book — should explain or redirect"),
    ("సరే వద్దు, current booking ఉంచండి",                                "user reversed → keep original booking"),
    ("ఇంకేమైనా సహాయం?",                                                  "agent should ask"),
    ("లేదు ధన్యవాదాలు",                                                  "expect: end gracefully"),
]


async def fetch_agent_config():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    return r.data


async def main():
    print(f"\n{'═'*100}")
    print(f"  COMPLEX BOOKING TEST — Bedrock Llama 3.3 70B")
    print(f"  Tests: mind-changes, off-topic, rebooking, conversation memory")
    print(f"{'═'*100}\n")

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
    print(f"Provider: bedrock={ag._use_bedrock} groq_primary={ag._use_groq_primary}")
    print(f"Prompt: {len(ag.system_instruction)} chars\n")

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
    except Exception as e:
        print(f"prewarm err: {e}")
    print(f"Today: {ist.strftime('%A %Y-%m-%d')}\n")

    rows = []
    booking_happened = False
    end_called = False

    for i, (user_text, expectation) in enumerate(SCENARIO, 1):
        print(f"── Turn {i:>2}/{len(SCENARIO)}")
        print(f"  USER: {user_text}")
        print(f"  EXPECT: {expectation}")
        t0 = time.time()
        reply_parts = []
        tool_called = None
        try:
            async for data, audio in ag.process_text_stream(user_text):
                if isinstance(data, dict):
                    if data.get("agent"):
                        reply_parts.append(data["agent"])
                    if data.get("action") == "hangup":
                        end_called = True
        except Exception as e:
            print(f"  [ERROR] {type(e).__name__}: {e}")
        total_ms = int((time.time() - t0) * 1000)
        reply = " ".join(reply_parts).strip() or "(no reply)"
        # Check history for tool calls
        for h in ag.history[-3:]:
            if isinstance(h, dict) and h.get("tool_calls"):
                tc = h["tool_calls"][0]
                tool_called = tc.get("function", {}).get("name", "")
            if isinstance(h, dict) and h.get("role") == "tool":
                content = str(h.get("content",""))
                if "SUCCESSFUL" in content:
                    booking_happened = True
        print(f"  AGENT ({total_ms}ms): {reply[:250]}")
        if tool_called:
            print(f"  TOOL: {tool_called}")
        print(f"  HIST: {len(ag.history)} entries")
        print()
        rows.append({"turn":i,"user":user_text,"agent":reply,"total_ms":total_ms,"tool":tool_called,"hist":len(ag.history)})
        if end_called:
            print(f"  [END_CALL — stopping at turn {i}]")
            break

    # Summary
    print(f"\n{'═'*100}\n  ANALYSIS\n{'═'*100}\n")
    times = [r["total_ms"] for r in rows]
    print(f"  median per-turn: {int(statistics.median(times))}ms  min: {min(times)}ms  max: {max(times)}ms  turns: {len(rows)}")
    print(f"  booking completed: {booking_happened}")
    print(f"  end_call fired:    {end_called}")

    # Pass criteria checks
    checks = []
    parking_replied = any("parking" in r["agent"].lower() or "పార్క్" in r["agent"] for r in rows[3:5])
    checks.append(("Off-topic 'parking' answered", parking_replied))

    hours_replied = any("hour" in r["agent"].lower() or "గంట" in r["agent"] or "OPD" in r["agent"] for r in rows[6:8])
    checks.append(("Off-topic 'hours' answered", hours_replied))

    mind_change_handled = rows[6]["tool"] == "check_availability_of_slots" if len(rows) > 6 else False
    checks.append(("Time mind-change triggered re-scan", mind_change_handled))

    booking_call = any(r["tool"] == "book_appointment" for r in rows)
    checks.append(("book_appointment called", booking_call))

    no_early_end = not any(r["tool"] == "end_call" for r in rows[:-2])
    checks.append(("No premature end_call mid-flow", no_early_end))

    final_count = len(rows)
    checks.append((f"Reached at least 12 turns ({final_count})", final_count >= 12))

    print(f"\n  Pass criteria:")
    pass_count = 0
    for label, ok in checks:
        mark = "✅" if ok else "❌"
        print(f"    {mark} {label}")
        if ok: pass_count += 1
    print(f"\n  Score: {pass_count}/{len(checks)}")

    with open("/tmp/complex_scenario.json","w") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)
    print(f"\n  Raw: /tmp/complex_scenario.json")


if __name__ == "__main__":
    asyncio.run(main())
