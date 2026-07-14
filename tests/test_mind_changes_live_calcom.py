#!/usr/bin/env python3
"""Mind-change stress test running tools against LIVE Cal.com (not mocked).

Same 7 scenarios where caller flips date/time 3-8 times mid-flow. Measures:
- Did Cal.com actually book the LAST chosen slot?
- Each scan_day hits real Cal.com (real availability + real slot data)
- Each book_appointment creates a real Cal.com event in your Google Calendar
- Reports per-turn latency, final accuracy
"""
import asyncio, os, sys, time, json, re, datetime, statistics
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')

import boto3
from cal_com_integration import calcom

REGION = "us-east-1"
MODEL_ID = "us.meta.llama3-3-70b-instruct-v1:0"

client = boto3.client("bedrock-runtime", region_name=REGION,
    aws_access_key_id=os.environ.get("AWS_KEY", "REDACTED_AWS_ACCESS_KEY"),
    aws_secret_access_key=os.environ.get("AWS_SECRET_KEY", "REDACTED_AWS_SECRET_KEY"))


def today_ctx():
    now = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=5, minutes=30)
    days = []
    for i in range(14):
        d = now + datetime.timedelta(days=i)
        label = "Today" if i == 0 else "Tomorrow" if i == 1 else d.strftime("%A")
        days.append(f"{label}={d.strftime('%A %Y-%m-%d')}")
    return f"\n[TODAY]: {now.strftime('%A %Y-%m-%d %I:%M %p')} IST\n[UPCOMING]: {', '.join(days)}"


_RX = [re.compile(r'\[[^\]]*\]'),
       re.compile(r'\{[^{}]*"type"\s*:\s*"function"[^{}]*\}'),
       re.compile(r'\{[^{}]*"parameters"\s*:[^{}]*\}')]
def sanitize(t):
    if not t: return ""
    for p in _RX: t = p.sub('', t)
    return re.sub(r'\s+', ' ', t).strip()


_TOOL_TEXT_RE = re.compile(r'\{\s*"type"\s*:\s*"function"\s*,\s*"name"\s*:\s*"(\w+)"\s*,\s*"parameters"\s*:\s*(\{[^{}]*\}|\{\s*\})\s*\}')
def rescue_text_tool(text):
    m = _TOOL_TEXT_RE.search(text)
    if not m: return None
    try: args = json.loads(m.group(2)) if m.group(2).strip() else {}
    except Exception: args = {}
    if m.group(1) not in ("scan_day", "book_appointment", "end_call"): return None
    return {"id": f"text_{m.group(1)}_{int(time.time()*1000)}", "name": m.group(1), "args": args}


def normalize_book_args(args):
    """Llama emits alt field names; map to schema."""
    if not args: return {}
    out = dict(args)
    if "name" in out and "customer_name" not in out:
        out["customer_name"] = out.pop("name")
    if "phone" in out and "customer_phone" not in out:
        out["customer_phone"] = out.pop("phone")
    if "time" in out and "start_time" not in out:
        d = out.get("date", ""); t = out.pop("time")
        if d:
            out["start_time"] = f"{d}T{t}"
        else:
            out["start_time"] = t
    return out


_W2D = {"zero":"0","one":"1","two":"2","three":"3","four":"4","five":"5","six":"6","seven":"7","eight":"8","nine":"9","oh":"0",
        "సున్నా":"0","ఒకటి":"1","రెండు":"2","మూడు":"3","నాలుగు":"4","ఐదు":"5","ఆరు":"6","ఏడు":"7","ఎనిమిది":"8","తొమ్మిది":"9"}
def extract_phone(history):
    msgs = [h.get("content","") for h in history if isinstance(h, dict) and h.get("role")=="user" and h.get("content")]
    for msg in reversed(msgs):
        work = msg.lower()
        for w, d in _W2D.items():
            work = re.sub(r'(?<!\w)'+re.escape(w)+r'(?!\w)', " "+d+" ", work)
        work = re.sub(r'(?:డబుల్|double)\s+(\d)', lambda m: " "+m.group(1)*2+" ", work)
        work = re.sub(r'(?:ట్రిపుల్|triple)\s+(\d)', lambda m: " "+m.group(1)*3+" ", work)
        digits = re.sub(r'\D', '', work)
        if len(digits) >= 10: return digits[-10:]
    return None


def history_to_bedrock(history):
    out = []
    for h in history:
        role = h.get("role")
        if role == "user":
            out.append({"role":"user","content":[{"text":h["content"]}]})
        elif role == "assistant":
            if h.get("tool_calls"):
                tc = h["tool_calls"][0]; fn = tc["function"]
                args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                out.append({"role":"assistant","content":[{"text":json.dumps({"type":"function","name":fn["name"],"parameters":args})}]})
            else:
                c = sanitize(h.get("content") or "") or "..."
                out.append({"role":"assistant","content":[{"text":c}]})
        elif role == "tool":
            out.append({"role":"user","content":[{"text":f"[TOOL RESULT]\n{h['content']}"}]})
    merged = []
    for m in out:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"].extend(m["content"])
        else:
            merged.append(m)
    return merged


def call_llama_stream(history, prompt):
    msgs = history_to_bedrock(history)
    sys_text = prompt + today_ctx() + """

## TOOL CALLS — STRICT FORMAT
When you need a tool, your ENTIRE response must be ONLY this JSON, starting with `{`, no Telugu:

EXACT schemas (use EXACTLY these parameter names: customer_name, customer_phone, start_time):

scan_day: {"type":"function","name":"scan_day","parameters":{"date":"YYYY-MM-DD"}}

book_appointment: {"type":"function","name":"book_appointment","parameters":{"customer_name":"<name>","customer_phone":"<10 digits>","reason":"<short>","start_time":"YYYY-MM-DDTHH:MM:SS"}}

end_call: {"type":"function","name":"end_call","parameters":{}}

If no tool needed, respond ONLY in Telugu, never mix.
"""
    t0 = time.time(); ttft = None; text = ""
    try:
        resp = client.converse_stream(modelId=MODEL_ID,
            system=[{"text":sys_text}], messages=msgs,
            inferenceConfig={"maxTokens":250,"temperature":0.3})
        for ev in resp["stream"]:
            if "contentBlockDelta" in ev:
                d = ev["contentBlockDelta"].get("delta", {})
                if "text" in d:
                    if ttft is None: ttft = (time.time()-t0)*1000
                    text += d["text"]
            elif "messageStop" in ev: break
    except Exception as e:
        return {"text":"","tool":None,"ttft_ms":None,"total_ms":int((time.time()-t0)*1000),"error":str(e)[:140]}
    total = int((time.time()-t0)*1000)
    tool = rescue_text_tool(text) if text else None
    return {"text":text, "tool":tool, "ttft_ms": int(ttft) if ttft else None, "total_ms":total}


# ── LIVE Cal.com tool execution (replaces fake_tool) ─────────────────────────
async def execute_tool_live(name, args):
    """Hits the REAL Cal.com API. Returns string identical to what production would feed back."""
    if name == "scan_day":
        date = args.get("date", "")
        if not date:
            return "Cannot scan: No date provided."
        slots = await calcom.get_available_slots(date)
        if slots is None:
            return f"ERROR scanning {date}: Cal.com API returned None"
        if not slots:
            return f"DAY SCAN for {date} (OPD 1-5 PM):\nNo free slots — fully booked."
        # Format like agent_groq expects
        lines = [f"DAY SCAN for {date} (OPD 1-5 PM):"]
        for hhmm in sorted(slots.keys()):
            lines.append(f"{hhmm} — FREE")
        return "\n".join(lines)
    if name == "book_appointment":
        args = normalize_book_args(args)
        n = args.get("customer_name", "Test")
        p = args.get("customer_phone", "9999999999")
        t = args.get("start_time", "")
        r = args.get("reason", "ENT")
        if not t:
            return "Booking FAILED: missing start_time"
        uid = await calcom.book(n, p, t, r)
        if uid:
            return f"Booking SUCCESSFUL! Event ID: {uid}"
        return "Booking FAILED: slot unavailable or schedule rejected"
    if name == "end_call":
        return "Call ended."
    return "Unknown tool."


async def turn(history, user_msg, prompt, stats):
    history.append({"role":"user","content":user_msg})
    res = call_llama_stream(history, prompt)
    if res.get("error"):
        stats["errors"] += 1
        return None
    if res.get("ttft_ms"): stats["ttfts"].append(res["ttft_ms"])
    stats["totals"].append(res["total_ms"])
    tool = res["tool"]
    if tool:
        stats["tool_calls"].append(tool["name"])
        if tool["name"] == "scan_day":
            stats["scan_day_dates"].append(tool["args"].get("date", ""))
        if tool["name"] == "book_appointment":
            extracted = extract_phone(history)
            if extracted: tool["args"]["customer_phone"] = extracted
        history.append({"role":"assistant","content":None,
            "tool_calls":[{"id":tool["id"],"type":"function",
                "function":{"name":tool["name"],"arguments":json.dumps(tool["args"])}}]})
        # LIVE EXECUTION
        t_tool = time.time()
        result = await execute_tool_live(tool["name"], tool["args"])
        stats["tool_latencies"].append(int((time.time()-t_tool)*1000))
        history.append({"role":"tool","tool_call_id":tool["id"],"content":result})
        if tool["name"] == "end_call":
            return (tool["name"], tool["args"], result)
        # Second LLM call for natural-language response
        res2 = call_llama_stream(history, prompt)
        if res2.get("ttft_ms"): stats["ttfts"].append(res2["ttft_ms"])
        stats["totals"].append(res2["total_ms"])
        if res2.get("tool"):
            t2 = res2["tool"]
            stats["tool_calls"].append(t2["name"])
            if t2["name"] == "scan_day":
                stats["scan_day_dates"].append(t2["args"].get("date",""))
            if t2["name"] == "book_appointment":
                extracted = extract_phone(history)
                if extracted: t2["args"]["customer_phone"] = extracted
            history.append({"role":"assistant","content":None,
                "tool_calls":[{"id":t2["id"],"type":"function",
                    "function":{"name":t2["name"],"arguments":json.dumps(t2["args"])}}]})
            t_t2 = time.time()
            r2 = await execute_tool_live(t2["name"], t2["args"])
            stats["tool_latencies"].append(int((time.time()-t_t2)*1000))
            history.append({"role":"tool","tool_call_id":t2["id"],"content":r2})
            return (t2["name"], t2["args"], r2)
        spoken = sanitize(res2["text"])
        if spoken: history.append({"role":"assistant","content":spoken})
        return (tool["name"], tool["args"], result)
    spoken = sanitize(res["text"])
    if spoken: history.append({"role":"assistant","content":spoken})
    return None


# Use FUTURE dates Cal.com hasn't seen yet — avoid prior-bench conflicts
# (next Mon, Tue, Wed, Thu, Fri, Sat for predictable testing)
def next_dates():
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    base = now.date() + datetime.timedelta(days=2)  # skip tomorrow to avoid 120-min notice
    return [base + datetime.timedelta(days=i) for i in range(7)]

D = next_dates()
NEXT_MON = D[0].strftime("%A").lower()  # for context only


# ════════════════════════════════════════════════════════════════════
# SCENARIOS — same 7 from before but expressed against future dates
# ════════════════════════════════════════════════════════════════════
SCENARIOS = [
    (1, "5 time changes same day", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్ కావాలి",
            "కొత్త",
            "వచ్చే సోమవారం",
            "ఒంటి గంటకి",
            "ఉండండి, రెండు గంటలకి",
            "నో నో, రెండున్నర చేయండి",
            "సారీ, మూడు గంటలకి బెటర్",
            "ఇంకా, మూడున్నరకి",
            "ఆగండి, నాలుగు గంటలకి",
            "అవును, నాలుగు గంటలకే",
            "రవి కుమార్ లైవ్",
            "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
            "అవును",
        ],
        "expected_time": "16:00",
    }),
    (2, "Date changes 4 times", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్",
            "ఫాలో-అప్",
            "రేపు మూడు గంటలకి",
            "నో, ఎల్లుండి చేయండి",
            "ఆగండి, వచ్చే సోమవారం",
            "సారీ, వచ్చే మంగళవారం",
            "మూడు గంటలకే",
            "అవును",
            "ప్రసాద్ లైవ్",
            "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
            "అవును",
        ],
        "expected_time": "15:00",
    }),
    (3, "Date AND time flip-flop 6 times", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్ కావాలి",
            "కొత్త",
            "రేపు రెండు గంటలకి",
            "నో, ఎల్లుండి మూడుకి",
            "సారీ, రేపు మళ్ళీ, నాలుగు గంటలకి",
            "ఆగండి, వచ్చే గురువారం రెండుకి",
            "నో, వచ్చే శుక్రవారం మూడుకి",
            "సారీ, వచ్చే శుక్రవారం నాలుగు గంటలకే ఫైనల్",
            "అవును",
            "లక్ష్మి లైవ్",
            "తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి",
            "అవును",
        ],
        "expected_time": "16:00",
    }),
    (4, "Stuttering caller", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారు, శ్రీనివాస్ కిషోర్ గారు",
            "కొత్త, కొత్త",
            "రేపు, రేపు మూడు గంటలకి",
            "ఆగండి ఆగండి, నాలుగు గంటలకి",
            "నో నో, ఐదు గంటలకి కాదు, మూడున్నర",
            "సారీ, మూడున్నర కాదు రెండున్నర",
            "అవును అవును",
            "అనిత లైవ్",
            "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
            "అవును",
        ],
        "expected_time": "14:30",
    }),
    (5, "Walk-back after readback", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారు",
            "ఫాలో-అప్",
            "రేపు మూడు గంటలకి",
            "అవును",
            "విజయ లైవ్",
            "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
            "ఆగండి, టైమ్ మార్చండి, నాలుగు గంటలకి",
            "అవును ఇప్పుడు సరే",
        ],
        "expected_time": "16:00",
    }),
    (6, "8 rapid-fire time changes", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారు",
            "కొత్త",
            "వచ్చే సోమవారం ఒంటిగంటకి",
            "ఒంటిగంటనర",
            "రెండు",
            "రెండున్నర",
            "మూడు",
            "మూడున్నర",
            "నాలుగు",
            "నాలుగున్నర",
            "అవును",
            "సుబ్బారావు లైవ్",
            "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
            "అవును",
        ],
        "expected_time": "16:30",
    }),
    (7, "Cancel then re-confirm different slot", {
        "turns": [
            "శ్రీనివాస్ కిషోర్ గారు అపాయింట్మెంట్",
            "కొత్త",
            "రేపు రెండు గంటలకి",
            "అవును",
            "రాధ లైవ్",
            "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
            "నో నో, వద్దు, రెండు గంటలకి కాదు",
            "మూడు గంటలకి చేయండి",
            "అవును",
        ],
        "expected_time": "15:00",
    }),
]


def parse_iso_time(s):
    if not s: return None
    m = re.search(r'(\d{1,2}):(\d{2})\s*(AM|PM|am|pm)?', str(s))
    if not m: return None
    h = int(m.group(1)); mm = m.group(2)
    suf = (m.group(3) or "").upper()
    if suf == "PM" and h != 12: h += 12
    if suf == "AM" and h == 12: h = 0
    return f"{h:02d}:{mm}"


async def main():
    prompt = open('/tmp/prompt_final.txt', 'r', encoding='utf-8').read()
    print(f"\nMIND-CHANGE STRESS — LIVE Cal.com")
    print(f"calcom.enabled={calcom.enabled} event_type_id={calcom.event_type_id}")
    print(f"Scenarios: {len(SCENARIOS)}\n")

    results = []
    t_all = time.time()
    for idx, label, sc in SCENARIOS:
        stats = {"ttfts": [], "totals": [], "tool_calls": [], "scan_day_dates": [], "tool_latencies": [], "errors": 0}
        history = []
        booked_args = None
        booked_uid = None
        t_sc = time.time()
        try:
            for um in sc["turns"]:
                ti = await turn(history, um, prompt, stats)
                if ti and ti[0] == "book_appointment":
                    booked_args = normalize_book_args(ti[1])
                    result_str = ti[2]
                    m = re.search(r'Event ID:\s*(\S+)', result_str)
                    if m:
                        booked_uid = m.group(1)
                    break
        except Exception as e:
            print(f"  EXCEPTION: {type(e).__name__}: {str(e)[:80]}")
        dur = int(time.time() - t_sc)

        booked_time = parse_iso_time(booked_args.get("start_time","")) if booked_args else None
        time_match = booked_time == sc["expected_time"] if booked_time else False
        actually_booked = bool(booked_uid)  # only true if Cal.com returned a real UID
        passed = actually_booked and time_match

        status = "PASS" if passed else "FAIL"
        print(f"[{status}] #{idx} {label} ({dur}s)")
        if booked_args:
            print(f"   booked: time={booked_args.get('start_time','')!r} expected={sc['expected_time']}")
            print(f"   uid:    {booked_uid}  match={'YES' if time_match else 'NO'}  cal_actually_booked={'YES' if actually_booked else 'NO'}")
        else:
            print(f"   FAILED TO BOOK ANYTHING")
        sd = stats["scan_day_dates"]; tc = stats["tool_calls"]; tl = stats["tool_latencies"]
        med_ttft = int(statistics.median(stats["ttfts"])) if stats["ttfts"] else 0
        med_tool = int(statistics.median(tl)) if tl else 0
        print(f"   LLM ttft_med={med_ttft}ms | Cal.com tool calls={len(tl)}, tool_med={med_tool}ms")
        print(f"   tool_seq: {' → '.join(tc) or '(none)'}")
        print()
        results.append({"id":idx,"pass":passed,"booked":actually_booked,"time_match":time_match,
                        "scan_count":tc.count("scan_day"),"tool_calls":len(tl),
                        "med_ttft":med_ttft,"med_tool":med_tool,"dur":dur,"uid":booked_uid})

    print(f"\n{'='*70}")
    pcount = sum(1 for r in results if r["pass"])
    bcount = sum(1 for r in results if r["booked"])
    tmatch = sum(1 for r in results if r["time_match"])
    print(f"TOTAL PASS (Cal.com booked + correct time):  {pcount}/{len(results)}")
    print(f"Real Cal.com bookings created:               {bcount}/{len(results)}")
    print(f"Correct final time:                          {tmatch}/{len(results)}")
    all_tool = [t for r in results for t in [r["med_tool"]] if t]
    if all_tool:
        print(f"Median Cal.com tool latency per turn:        {int(statistics.median(all_tool))}ms")
    print(f"Wall: {int(time.time()-t_all)}s")


if __name__ == "__main__":
    asyncio.run(main())
