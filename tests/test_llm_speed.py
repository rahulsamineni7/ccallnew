#!/usr/bin/env python3
"""LLM speed benchmark — Bedrock Llama 3.3 70B vs Groq Llama 3.3 70B.

Runs the SAME prompts (real Telugu booking turns) through both providers
and measures: TTFT (time-to-first-token) + total stream time.
"""
import os, sys, time, asyncio, statistics, json
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
sys.stdout.reconfigure(line_buffering=True)

GROQ_KEY = os.environ.get("GROQ_API_KEY", "") or os.environ.get("GROQ_KEY", "")
# Bedrock uses AWS creds from env (boto3)
print(f"[KEYS] groq={bool(GROQ_KEY)}  bedrock=boto3-creds")

# Real booking-flow conversation turns
PROMPTS = [
    # Simple greeting reply
    [
        {"role": "system", "content": "You are Ananya, a Telugu hospital receptionist. Reply in ONE short Telugu sentence."},
        {"role": "user", "content": "నాకు డాక్టర్ శ్రీనివాస్ గారితో అపాయింట్‌మెంట్ కావాలి"},
    ],
    # Date confirmation
    [
        {"role": "system", "content": "You are Ananya, a Telugu hospital receptionist. Reply in ONE short Telugu sentence."},
        {"role": "user", "content": "రేపు మూడు గంటలకి"},
    ],
    # Slot-busy response (longer)
    [
        {"role": "system", "content": "You are Ananya. The caller asked for 3 PM tomorrow but it's busy. Suggest 2:30 PM or 3:30 PM in ONE Telugu sentence."},
        {"role": "user", "content": "3 PM tomorrow"},
    ],
    # Phone collection
    [
        {"role": "system", "content": "You are Ananya. Ask caller for their 10-digit phone number in ONE Telugu sentence."},
        {"role": "user", "content": "My name is Rahul Kumar"},
    ],
    # Readback (longer reply)
    [
        {"role": "system", "content": "You are Ananya. Read back the booking details in ONE Telugu sentence: Rahul, 7207871205, June 30 3 PM, Dr Srinivas."},
        {"role": "user", "content": "ok confirm"},
    ],
]

RUNS_PER_PROMPT = 3
MODEL_NAME = "openai/gpt-oss-120b"   # Groq's name
BEDROCK_MODEL = "us.meta.llama3-3-70b-instruct-v1:0"


# ─── Groq streaming ──────────────────────────────────────────────
async def groq_stream(messages):
    from groq import AsyncGroq
    client = AsyncGroq(api_key=GROQ_KEY)
    t0 = time.time()
    first_at = None
    total_tokens = 0
    text = ""
    try:
        stream = await client.chat.completions.create(extra_body={"reasoning_format": "hidden", "reasoning_effort": "low"}, 
            model=MODEL_NAME,
            messages=messages,
            max_tokens=120,
            temperature=0.3,
            stream=True,
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content or ""
            if delta:
                if first_at is None:
                    first_at = time.time()
                text += delta
                total_tokens += 1
        await client.close()
    except Exception as e:
        return None, None, f"(error: {type(e).__name__}: {str(e)[:100]})", 0
    total = int((time.time() - t0) * 1000)
    ttft = int((first_at - t0) * 1000) if first_at else None
    return ttft, total, text.strip(), total_tokens


# ─── Bedrock Converse Stream ─────────────────────────────────────
async def bedrock_stream(messages):
    """Mirror what agent_groq.py's _bedrock_call_stream does."""
    import boto3
    region = os.environ.get("BEDROCK_REGION", "us-east-1")
    aws_key = os.environ.get("AWS_KEY") or os.environ.get("AWS_ACCESS_KEY_ID", "")
    aws_secret = os.environ.get("AWS_SECRET_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY", "")
    def _mk_client():
        if aws_key and aws_secret:
            return boto3.client("bedrock-runtime", region_name=region,
                                aws_access_key_id=aws_key, aws_secret_access_key=aws_secret)
        return boto3.client("bedrock-runtime", region_name=region)
    client = await asyncio.to_thread(_mk_client)

    # Bedrock Converse expects system separated and 'role/content' arrays
    sys_blocks = []
    msgs = []
    for m in messages:
        if m["role"] == "system":
            sys_blocks.append({"text": m["content"]})
        else:
            msgs.append({"role": m["role"], "content": [{"text": m["content"]}]})

    t0 = time.time()
    first_at = None
    text = ""
    n_chunks = 0

    def _call():
        return client.converse_stream(
            modelId=BEDROCK_MODEL,
            messages=msgs,
            system=sys_blocks or None,
            inferenceConfig={"maxTokens": 120, "temperature": 0.3},
        )

    try:
        resp = await asyncio.to_thread(_call)
        # Iterate the EventStream — must run in thread because boto's event iterator is blocking
        def _drain():
            nonlocal first_at, text, n_chunks
            for event in resp["stream"]:
                if "contentBlockDelta" in event:
                    delta = event["contentBlockDelta"].get("delta", {}).get("text", "")
                    if delta:
                        if first_at is None:
                            first_at = time.time()
                        text += delta
                        n_chunks += 1
                if "messageStop" in event:
                    break
        await asyncio.to_thread(_drain)
    except Exception as e:
        return None, None, f"(error: {type(e).__name__}: {str(e)[:100]})", 0

    total = int((time.time() - t0) * 1000)
    ttft = int((first_at - t0) * 1000) if first_at else None
    return ttft, total, text.strip(), n_chunks


# ─── Main ────────────────────────────────────────────────────────
async def main():
    print(f"\n{'═'*100}")
    print(f"  LLM SPEED BENCHMARK — Llama 3.3 70B")
    print(f"  Groq ({MODEL_NAME}) vs Bedrock ({BEDROCK_MODEL})")
    print(f"  {len(PROMPTS)} prompts × {RUNS_PER_PROMPT} runs each")
    print(f"{'═'*100}\n")

    groq_ttfts, groq_totals = [], []
    bed_ttfts, bed_totals = [], []

    for idx, messages in enumerate(PROMPTS, 1):
        user_msg = next((m['content'] for m in messages if m['role']=='user'), '')
        print(f"── Prompt {idx}/{len(PROMPTS)}: {user_msg[:60]}")

        for run in range(RUNS_PER_PROMPT):
            # GROQ
            g_ttft, g_total, g_text, g_tok = await groq_stream(messages)
            if g_ttft is not None:
                groq_ttfts.append(g_ttft); groq_totals.append(g_total)
                preview = g_text[:50].replace('\n', ' ')
                print(f"   GROQ      run{run+1}: ttft={g_ttft:>4}ms total={g_total:>4}ms tokens={g_tok:>3}  → '{preview}'")
            else:
                print(f"   GROQ      run{run+1}: FAILED  → {g_text}")
            await asyncio.sleep(0.3)

            # BEDROCK
            b_ttft, b_total, b_text, b_tok = await bedrock_stream(messages)
            if b_ttft is not None:
                bed_ttfts.append(b_ttft); bed_totals.append(b_total)
                preview = b_text[:50].replace('\n', ' ')
                print(f"   BEDROCK   run{run+1}: ttft={b_ttft:>4}ms total={b_total:>4}ms tokens={b_tok:>3}  → '{preview}'")
            else:
                print(f"   BEDROCK   run{run+1}: FAILED  → {b_text}")
            await asyncio.sleep(0.3)
        print()

    # Summary
    print(f"\n{'═'*100}\n  SUMMARY\n{'═'*100}\n")
    print(f"  {'metric':<14}  {'GROQ':>20}  {'BEDROCK':>20}  {'WINNER':>16}")
    print(f"  {'-'*14}  {'-'*20}  {'-'*20}  {'-'*16}")
    if groq_ttfts and bed_ttfts:
        gm = int(statistics.median(groq_ttfts))
        bm = int(statistics.median(bed_ttfts))
        winner = "GROQ" if gm < bm else "BEDROCK"
        diff = abs(bm - gm)
        print(f"  {'TTFT median':<14}  {gm:>18}ms  {bm:>18}ms  {winner+f' (-{diff}ms)':>16}")

        gt = int(statistics.median(groq_totals))
        bt = int(statistics.median(bed_totals))
        winner = "GROQ" if gt < bt else "BEDROCK"
        diff = abs(bt - gt)
        print(f"  {'Total median':<14}  {gt:>18}ms  {bt:>18}ms  {winner+f' (-{diff}ms)':>16}")

        print()
        for label, gs, bs in [("TTFT p25", groq_ttfts, bed_ttfts), ("TTFT p75", groq_ttfts, bed_ttfts), ("TTFT min", groq_ttfts, bed_ttfts), ("TTFT max", groq_ttfts, bed_ttfts)]:
            if "p25" in label:
                gv = int(statistics.quantiles(gs, n=4)[0]); bv = int(statistics.quantiles(bs, n=4)[0])
            elif "p75" in label:
                gv = int(statistics.quantiles(gs, n=4)[2]); bv = int(statistics.quantiles(bs, n=4)[2])
            elif "min" in label:
                gv = min(gs); bv = min(bs)
            else:
                gv = max(gs); bv = max(bs)
            print(f"  {label:<14}  {gv:>18}ms  {bv:>18}ms")

        print(f"\n  Success rate: GROQ {len(groq_ttfts)}/{len(PROMPTS)*RUNS_PER_PROMPT}   BEDROCK {len(bed_ttfts)}/{len(PROMPTS)*RUNS_PER_PROMPT}")
    else:
        print(f"  GROQ runs: {len(groq_ttfts)}/{len(PROMPTS)*RUNS_PER_PROMPT}")
        print(f"  BEDROCK runs: {len(bed_ttfts)}/{len(PROMPTS)*RUNS_PER_PROMPT}")

    out = {"groq_ttfts": groq_ttfts, "groq_totals": groq_totals,
           "bedrock_ttfts": bed_ttfts, "bedrock_totals": bed_totals}
    with open("/tmp/llm_speed_results.json", "w") as f:
        json.dump(out, f, indent=2)
    print(f"\n  Raw: /tmp/llm_speed_results.json")


if __name__ == "__main__":
    asyncio.run(main())
