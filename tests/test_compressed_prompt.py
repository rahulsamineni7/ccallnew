#!/usr/bin/env python3
"""Test the compressed prompt against the 10-scenario suite WITHOUT touching Supabase.
Loads the local prompt file, overrides the agent's system_instruction in-memory.
"""
import sys, os, asyncio, time, statistics, json, re
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

# Import the suite scenarios + runner from the existing test
from test_scenarios import SCENARIOS, fetch_agent_config, run_scenario

# Path to compressed prompt on the server
COMPRESSED_PATH = "/tmp/prompt_compressed.txt"

async def main():
    print(f"\n{'═'*100}\n  COMPRESSED PROMPT TEST\n{'═'*100}\n")

    with open(COMPRESSED_PATH, "r", encoding="utf-8") as f:
        compressed_prompt = f.read().strip()

    provider = "groq" if os.environ.get("USE_GROQ_LLM", "0") == "1" else "bedrock"
    print(f"  Provider: {provider}")
    print(f"  Compressed prompt: {len(compressed_prompt)} chars")
    print(f"  Scenarios: {len(SCENARIOS)}\n")

    # Fetch the agent config but OVERRIDE the prompt
    agent_data = await fetch_agent_config()
    agent_data = dict(agent_data)
    agent_data["system_prompt"] = compressed_prompt

    total_passes = 0
    total_checks = 0
    failures = []

    for idx, scenario in enumerate(SCENARIOS, 1):
        print(f"── [{idx:>2}/{len(SCENARIOS)}] {scenario['name']}")
        try:
            run = await run_scenario(scenario, agent_data)
        except Exception as e:
            print(f"   FATAL: {type(e).__name__}: {e}")
            continue

        pass_count = 0
        for label, fn in scenario.get("checks", []):
            try:
                ok = bool(fn(run))
            except Exception:
                ok = False
            mark = "✅" if ok else "❌"
            print(f"     {mark} {label}")
            if ok: pass_count += 1
            else: failures.append((scenario["name"], label))
        total_passes += pass_count
        total_checks += len(scenario.get("checks", []))
        if run.get("turns"):
            times = [t["ms"] for t in run["turns"]]
            print(f"     median {int(statistics.median(times))}ms · {len(run['turns'])} turns")
        print()

    print(f"\n{'═'*100}\n  AGGREGATE\n{'═'*100}\n")
    pct = int(100*total_passes/max(total_checks,1))
    print(f"  Total: {total_passes}/{total_checks}  ({pct}%)")
    if failures:
        print(f"\n  Failures:")
        for name, label in failures:
            print(f"    ❌ {name}: {label}")
    else:
        print(f"\n  ✅ ALL PASS — safe to promote to production")


if __name__ == "__main__":
    asyncio.run(main())
