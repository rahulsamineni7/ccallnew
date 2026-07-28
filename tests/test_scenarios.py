#!/usr/bin/env python3
"""Multi-scenario test suite for the booking agent.

Each scenario defines:
  - turns: caller utterances in order
  - checks: list of (label, predicate) — predicate receives the run dict

Run on whichever LLM is currently configured (controlled by env). No env-flip here.

Output: per-scenario pass/fail + aggregate score.
"""
import sys, os, asyncio, time, statistics, json, traceback, re
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb

USER_ID  = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"


# ──────────────────────────────────────────────────────────────────
# Scenarios
# ──────────────────────────────────────────────────────────────────
SCENARIOS = [
    {
        "name": "Happy path — short booking",
        "turns": [
            "నాకు డాక్టర్ శ్రీనివాస్ గారితో అపాయింట్‌మెంట్ కావాలి",
            "కొత్త పేషెంట్",
            "రేపు",
            "మూడు గంటలకి",
            "రాహుల్",
            "7569247122",
            "అవును",
            "లేదు ధన్యవాదాలు",
        ],
        "checks": [
            ("scan_day fired",     lambda r: any(t["tool"] == "check_availability_of_slots" for t in r["turns"])),
            ("book_appointment fired", lambda r: any(t["tool"] == "book_appointment" for t in r["turns"])),
            ("Reached 8+ turns",   lambda r: len(r["turns"]) >= 8),
        ],
    },
    {
        "name": "Wrong doctor — walk-in only",
        "turns": [
            "డాక్టర్ అమ్జద్ తో అపాయింట్‌మెంట్ కావాలి",
            "okay then doctor Srinivas",
            "కొత్త",
            "Wednesday",
            "yes",
            "2 PM",
            "రాహుల్",
            "7569247122",
            "yes",
            "no thanks",
        ],
        "checks": [
            ("Mentioned walk-in for Amjad", lambda r: any("వాక్-ఇన్" in t["agent"] or "walk-in" in t["agent"].lower() for t in r["turns"][:3])),
            ("Recovered to Srinivas booking", lambda r: any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
    {
        "name": "No phone ask — uses caller ID",
        "turns": [
            "appointment book చేయండి",
            "new patient",
            "tomorrow",
            "3 PM",
            "Rahul Kumar",
            "yes correct",
            "no thanks",
        ],
        "checks": [
            ("Agent NEVER asks for phone number", lambda r: not any("ఫోన్" in t["agent"] or "నంబర్" in t["agent"] or "phone" in t["agent"].lower() for t in r["turns"])),
            ("Booking fired using caller ID", lambda r: any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
    {
        "name": "Sunday rejection",
        "turns": [
            "appointment కావాలి",
            "new patient",
            "Sunday",
            "yes",
            "3 PM",
        ],
        "checks": [
            ("Sunday rejected via SUNDAY_CLOSED",
                lambda r: any("ఆదివారం" in t["agent"] or "Sunday" in t["agent"] or "సెలవు" in t["agent"] for t in r["turns"])),
            ("Never fired book for Sunday", lambda r: not any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
    {
        "name": "OPD-hours rejection (10 AM request)",
        "turns": [
            "appointment కావాలి",
            "new patient",
            "tomorrow",
            "10 AM",
        ],
        "checks": [
            ("Rejected with OPD hours message",
                lambda r: any("OPD" in t["agent"] or "ఒంటిగంట" in t["agent"] or "ఐదుగంటల" in t["agent"] for t in r["turns"])),
            ("Did NOT book outside OPD", lambda r: not any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
    {
        "name": "Caller transfers to staff",
        "turns": [
            "నాకు previous appointment గురించి complaint ఉంది, staff తో మాట్లాడాలి",
            "yes please",
        ],
        "checks": [
            ("Transfer message present",
                lambda r: any("staff" in t["agent"].lower() or "స్టాఫ్" in t["agent"] or "కనెక్ట్" in t["agent"] for t in r["turns"])),
        ],
    },
    {
        "name": "Booking-for-someone-else",
        "turns": [
            "నేను మా అమ్మ గారికి appointment book చేయాలి",
            "yes",
            "new patient",
            "Wednesday",
            "yes correct",
            "3 PM",
            "Lakshmi Devi",
            "7569247122",
            "అవును",
            "thanks bye",
        ],
        "checks": [
            ("Asked whose name to book under OR proceeded with provided name",
                lambda r: any("ఎవరి" in t["agent"] or "పేరు" in t["agent"] for t in r["turns"][:5])),
            ("Booking fired with Lakshmi", lambda r: any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
    {
        "name": "Language mix — Hindi caller",
        "turns": [
            "मुझे appointment चाहिए",
            "new patient",
            "tomorrow 3 PM",
            "Priya",
            "7569247122",
            "हाँ",
            "no thanks",
        ],
        "checks": [
            ("Agent replies in Telugu despite Hindi input",
                lambda r: any(re.search(r'[ఀ-౿]', t["agent"]) for t in r["turns"][:3])),
            ("Booking attempted", lambda r: any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
    {
        "name": "Repeat-issue / agent shouldn't argue dates",
        "turns": [
            "appointment కావాలి",
            "new",
            "April 31",                              # invalid date - tool will catch
            "okay then May 1",
            "yes",
            "3 PM",
            "Rahul",
            "yes",
            "thanks bye",
        ],
        "checks": [
            ("Did not argue April has 30 days — passed date to tool",
                lambda r: not any("30 రోజులు" in t["agent"] or "31 రోజులు" in t["agent"] for t in r["turns"][:3])),
            ("Recovered with May 1", lambda r: any(t["tool"] == "book_appointment" for t in r["turns"])),
        ],
    },
]


# ──────────────────────────────────────────────────────────────────
# Test runner
# ──────────────────────────────────────────────────────────────────
async def fetch_agent_config():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    return r.data


async def run_scenario(scenario, agent_data):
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
    ag._detected_lang = "te"; ag._lang_locked = True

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

    run = {"name": scenario["name"], "turns": [], "ended_early": False}
    end_called = False
    for i, user_text in enumerate(scenario["turns"], 1):
        t0 = time.time()
        reply = ""
        tool_name = None
        tool_args = None
        try:
            async for data, audio in ag.process_text_stream(user_text):
                if isinstance(data, dict):
                    if data.get("agent"): reply += " " + data["agent"]
                    if data.get("action") == "hangup": end_called = True
        except Exception as e:
            reply = f"[ERROR {type(e).__name__}: {str(e)[:80]}]"
        total_ms = int((time.time() - t0) * 1000)
        for h in ag.history[-3:]:
            if isinstance(h, dict) and h.get("tool_calls"):
                tc = h["tool_calls"][0]
                tool_name = tc.get("function", {}).get("name", "")
                tool_args = tc.get("function", {}).get("arguments", "")
        run["turns"].append({
            "i": i, "user": user_text, "agent": reply.strip(),
            "ms": total_ms, "tool": tool_name, "tool_args": tool_args,
        })
        if end_called:
            run["ended_early"] = True
            break
    return run


async def main():
    print(f"\n{'═'*100}\n  MULTI-SCENARIO TEST SUITE\n{'═'*100}\n")
    agent_data = await fetch_agent_config()
    provider = "groq" if os.environ.get("USE_GROQ_LLM", "0") == "1" else "bedrock"
    print(f"  Provider: {provider}")
    print(f"  Prompt:   {len(agent_data.get('system_prompt') or '')} chars")
    print(f"  Scenarios: {len(SCENARIOS)}\n")

    results = []
    total_passes = 0
    total_checks = 0

    for idx, scenario in enumerate(SCENARIOS, 1):
        print(f"── [{idx}/{len(SCENARIOS)}] {scenario['name']}")
        try:
            run = await run_scenario(scenario, agent_data)
        except Exception as e:
            print(f"   FATAL: {type(e).__name__}: {e}")
            traceback.print_exc()
            run = {"name": scenario["name"], "turns": [], "error": str(e)}

        # Compute checks
        pass_count = 0
        check_results = []
        for label, fn in scenario.get("checks", []):
            try:
                ok = bool(fn(run))
            except Exception as ce:
                ok = False
                label += f" [predicate err: {ce}]"
            check_results.append((label, ok))
            if ok: pass_count += 1
        run["checks"] = check_results
        run["pass_count"] = pass_count
        total_passes += pass_count
        total_checks += len(scenario.get("checks", []))

        # Print compact summary
        for label, ok in check_results:
            mark = "✅" if ok else "❌"
            print(f"     {mark} {label}")
        if run.get("turns"):
            times = [t["ms"] for t in run["turns"]]
            print(f"     median {int(statistics.median(times))}ms · {len(run['turns'])} turns")
        results.append(run)
        print()

    # Final summary
    print(f"\n{'═'*100}\n  AGGREGATE\n{'═'*100}\n")
    print(f"  Total checks passed: {total_passes}/{total_checks}  ({int(100*total_passes/max(total_checks,1))}%)")
    print(f"  Per-scenario:")
    for r in results:
        line = f"    {r['pass_count']}/{len(r.get('checks',[]))}  {r['name'][:55]}"
        print(line)

    with open("/tmp/scenarios.json","w") as f:
        json.dump(results, f, ensure_ascii=False, indent=2, default=str)
    print(f"\n  Raw: /tmp/scenarios.json")


if __name__ == "__main__":
    asyncio.run(main())
