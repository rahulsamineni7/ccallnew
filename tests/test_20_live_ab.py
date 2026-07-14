#!/usr/bin/env python3
"""20-scenario A/B: Cal.com (live) vs Google Calendar (live).
Tools renamed to bolna's style: check_availability_of_slots + book_appointment.
Each backend gets the same 20 scripted scenarios.
"""
import asyncio, os, sys, time, json, re, datetime, statistics
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')

import boto3
from cal_com_integration import calcom
from automation_engine import read_calendar_events, check_availability, create_google_calendar_event
from backend.supabase_client import supabase_adapter

REGION = "us-east-1"
MODEL_ID = "us.meta.llama3-3-70b-instruct-v1:0"

client = boto3.client("bedrock-runtime", region_name=REGION,
    aws_access_key_id=os.environ.get("AWS_KEY", "REDACTED_AWS_ACCESS_KEY"),
    aws_secret_access_key=os.environ.get("AWS_SECRET_KEY", "REDACTED_AWS_SECRET_KEY"))


# bolna-style tool names
TOOLS_BEDROCK = {"tools": [
    {"toolSpec": {"name": "check_availability_of_slots",
        "description": "Fetch the available free slots of appointment booking before booking the appointment. Call as soon as caller names a date.",
        "inputSchema": {"json": {"type": "object",
            "properties": {"date": {"type": "string", "description": "YYYY-MM-DD"}},
            "required": ["date"]}}}},
    {"toolSpec": {"name": "book_appointment",
        "description": "Use this tool to book an appointment with given details and save in calendar. Use only after slots checked + name + 10-digit phone + readback confirmed.",
        "inputSchema": {"json": {"type": "object",
            "properties": {
                "customer_name": {"type": "string"},
                "customer_phone": {"type": "string"},
                "reason": {"type": "string"},
                "start_time": {"type": "string"}},
            "required": ["customer_name", "customer_phone", "reason", "start_time"]}}}},
    {"toolSpec": {"name": "end_call",
        "description": "Hangs up after explicit goodbye.",
        "inputSchema": {"json": {"type": "object", "properties": {}}}}},
]}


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
    valid = ("scan_day", "check_availability_of_slots", "book_appointment", "end_call")
    if m.group(1) not in valid: return None
    return {"id": f"text_{m.group(1)}_{int(time.time()*1000)}", "name": m.group(1), "args": args}


def normalize_book_args(args):
    if not args: return {}
    out = dict(args)
    if "name" in out and "customer_name" not in out:
        out["customer_name"] = out.pop("name")
    if "phone" in out and "customer_phone" not in out:
        out["customer_phone"] = out.pop("phone")
    if "time" in out and "start_time" not in out:
        d = out.get("date", ""); t = out.pop("time")
        out["start_time"] = f"{d}T{t}" if d else t
    # Past-date auto-correct (Llama hallucinates year 2024)
    st = out.get("start_time", "")
    if st:
        try:
            st_clean = st.replace("Z", "+00:00")
            if not re.search(r'[+-]\d{2}:\d{2}$', st_clean):
                st_clean += "+05:30"
            now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
            dt = datetime.datetime.fromisoformat(st_clean)
            if dt < now_ist:
                for off in (0, 1):
                    try_dt = dt.replace(year=now_ist.year + off)
                    if try_dt > now_ist:
                        out["start_time"] = try_dt.strftime("%Y-%m-%dT%H:%M:%S")
                        break
        except Exception:
            pass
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


def history_to_bedrock(history, is_llama=True):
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


def call_llama(history, prompt):
    msgs = history_to_bedrock(history)
    sys_text = prompt + today_ctx() + """

## TOOL CALLS — STRICT FORMAT
When you need a tool, your ENTIRE response must be ONLY this JSON, starting with `{`, no Telugu:

EXACT schemas (use EXACT keys customer_name, customer_phone, start_time):

check_availability_of_slots: {"type":"function","name":"check_availability_of_slots","parameters":{"date":"YYYY-MM-DD"}}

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


# ── Backend executors ───────────────────────────────────────────────
async def exec_calcom(name, args):
    if name in ("check_availability_of_slots", "scan_day"):
        date = args.get("date", "")
        if not date: return "Cannot scan: No date."
        slots = await calcom.get_available_slots(date)
        if slots is None: return f"ERROR scanning {date}"
        if not slots: return f"DAY SCAN for {date}: No free slots."
        lines = [f"DAY SCAN for {date} (OPD 1-5 PM):"]
        for hhmm in sorted(slots.keys()):
            lines.append(f"{hhmm} — FREE")
        return "\n".join(lines)
    if name == "book_appointment":
        args = normalize_book_args(args)
        uid = await calcom.book(args.get("customer_name","Test"), args.get("customer_phone","9999999999"),
                                args.get("start_time",""), args.get("reason","ENT"))
        if uid: return f"Booking SUCCESSFUL! Event ID: {uid}"
        return "Booking FAILED: Cal.com rejected (slot taken or invalid)"
    return "ok"


async def exec_gcal(name, args, token):
    if name in ("check_availability_of_slots", "scan_day"):
        date = args.get("date", "")
        if not date: return "Cannot scan: No date."
        try:
            day_start = f"{date}T13:00:00+05:30"
            day_end = f"{date}T17:00:00+05:30"
            events = await read_calendar_events(day_start, day_end, token)
            # Build 30-min slot list
            slots = []
            base = datetime.datetime.fromisoformat(f"{date}T13:00:00+05:30")
            for i in range(8):  # 1, 1:30, 2, 2:30, 3, 3:30, 4, 4:30
                slot_start = base + datetime.timedelta(minutes=i*30)
                slot_end = slot_start + datetime.timedelta(minutes=30)
                conflict = False
                for ev in events:
                    s = ev.get("start", {}).get("dateTime", "")
                    e = ev.get("end", {}).get("dateTime", "")
                    if not s or not e: continue
                    try:
                        sd = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
                        ed = datetime.datetime.fromisoformat(e.replace("Z", "+00:00"))
                        if slot_start < ed and slot_end > sd:
                            conflict = True; break
                    except Exception: pass
                hhmm = slot_start.strftime("%H:%M")
                slots.append(f"{hhmm} — {'BUSY' if conflict else 'FREE'}")
            return f"DAY SCAN for {date} (OPD 1-5 PM):\n" + "\n".join(slots)
        except Exception as e:
            return f"Error scanning: {e}"
    if name == "book_appointment":
        args = normalize_book_args(args)
        st = args.get("start_time", "")
        if not re.search(r'[+-]\d{2}:\d{2}$|Z$', st):
            st = st + "+05:30"
        try:
            start_dt = datetime.datetime.fromisoformat(st)
            end_dt = start_dt + datetime.timedelta(minutes=30)
            body = {
                "summary": f"{args.get('reason','ENT')} - {args.get('customer_name','Customer')}",
                "description": f"Phone: {args.get('customer_phone','')}\nBooked via voice agent (test)",
                "start": {"dateTime": st, "timeZone": "Asia/Kolkata"},
                "end": {"dateTime": end_dt.isoformat(), "timeZone": "Asia/Kolkata"},
            }
            r = await create_google_calendar_event(body, token)
            if r.get("success"):
                return f"Booking SUCCESSFUL! Event ID: {r.get('event_id')}"
            return f"Booking FAILED: {r.get('error')}"
        except Exception as e:
            return f"Booking FAILED: {e}"
    return "ok"


# ── Turn orchestrator ───────────────────────────────────────────────
async def turn(history, user_msg, prompt, backend, gcal_token, stats):
    history.append({"role":"user","content":user_msg})
    res = call_llama(history, prompt)
    if res.get("error"):
        stats["errors"] += 1
        return None
    if res.get("ttft_ms"): stats["ttfts"].append(res["ttft_ms"])
    stats["totals"].append(res["total_ms"])
    tool = res["tool"]
    if tool:
        stats["tool_calls"].append(tool["name"])
        # Phone override before booking
        if tool["name"] == "book_appointment":
            extracted = extract_phone(history)
            if extracted: tool["args"]["customer_phone"] = extracted
        history.append({"role":"assistant","content":None,
            "tool_calls":[{"id":tool["id"],"type":"function",
                "function":{"name":tool["name"],"arguments":json.dumps(tool["args"])}}]})
        t0 = time.time()
        if backend == "calcom":
            result = await exec_calcom(tool["name"], tool["args"])
        else:
            result = await exec_gcal(tool["name"], tool["args"], gcal_token)
        stats["tool_latencies"].append(int((time.time()-t0)*1000))
        history.append({"role":"tool","tool_call_id":tool["id"],"content":result})
        if tool["name"] == "end_call":
            return (tool["name"], tool["args"], result)
        # Follow-up LLM call
        res2 = call_llama(history, prompt)
        if res2.get("ttft_ms"): stats["ttfts"].append(res2["ttft_ms"])
        stats["totals"].append(res2["total_ms"])
        if res2.get("tool"):
            t2 = res2["tool"]
            stats["tool_calls"].append(t2["name"])
            if t2["name"] == "book_appointment":
                extracted = extract_phone(history)
                if extracted: t2["args"]["customer_phone"] = extracted
            history.append({"role":"assistant","content":None,
                "tool_calls":[{"id":t2["id"],"type":"function",
                    "function":{"name":t2["name"],"arguments":json.dumps(t2["args"])}}]})
            t1 = time.time()
            if backend == "calcom":
                r2 = await exec_calcom(t2["name"], t2["args"])
            else:
                r2 = await exec_gcal(t2["name"], t2["args"], gcal_token)
            stats["tool_latencies"].append(int((time.time()-t1)*1000))
            history.append({"role":"tool","tool_call_id":t2["id"],"content":r2})
            return (t2["name"], t2["args"], r2)
        spoken = sanitize(res2["text"])
        if spoken: history.append({"role":"assistant","content":spoken})
        return (tool["name"], tool["args"], result)
    spoken = sanitize(res["text"])
    if spoken: history.append({"role":"assistant","content":spoken})
    return None


# ── 20 scenarios from existing test_user_scenarios.py ───────────────
SCENARIOS = [
    (1, "Full flow", ["హలో, అపాయింట్మెంట్ బుక్ చేయాలి","శ్రీనివాస్ కిషోర్ గారితో","కొత్త విజిట్","వచ్చే సోమవారం","మూడు గంటలకి","రవి కుమార్","నా నంబర్ తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి","అవును సరే"]),
    (2, "All info upfront", ["నమస్తే, నా పేరు సుధారాణి, నంబర్ డబుల్ తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి, శ్రీనివాస్ కిషోర్ గారికి రేపు మధ్యాహ్నం రెండు గంటలకి అపాయింట్మెంట్","కొత్త విజిట్","అవును"]),
    (3, "Walk-in switch", ["అమ్జద్ గారితో","అయితే శ్రీనివాస్ కిషోర్ గారితో","ఫాలో-అప్","పదిహేను జూన్","నాలుగు గంటలకి","ప్రసాద్ రావు","తొమ్మిది ఎనిమిది సున్నా ఒకటి రెండు మూడు నాలుగు ఐదు ఆరు ఏడు","అవును"]),
    (4, "Sunday correct", ["శ్రీనివాస్ కిషోర్ గారికి","కొత్త","ఆదివారం","సోమవారం అయితే సరే","ఒంటిగంటనర","లక్ష్మి దేవి","తొమ్మిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా సున్నా","సరే చేయండి"]),
    (5, "Outside OPD", ["శ్రీనివాస్ కిషోర్","ఫాలో-అప్","ఇరవై రెండు జూలై","ఉదయం తొమ్మిది","మధ్యాహ్నం రెండు","వెంకట సుబ్బారావు","తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా","అవును"]),
    (6, "Busy slot", ["శ్రీనివాస్ కిషోర్","కొత్త","వచ్చే బుధవారం","మూడు","నాలుగు","అనిత కుమారి","తొమ్మిది ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి ఏడు ఎనిమిది తొమ్మిది","సరేనా అవును"]),
    (7, "Phone correction", ["శ్రీనివాస్ కిషోర్","కొత్త విజిట్","ముప్పై జూన్","రెండున్నర","రాజేశ్వరి","తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి","సారీ, తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా","అవును"]),
    (8, "Double/triple phone", ["శ్రీనివాస్ కిషోర్","ఫాలో-అప్","ఇరవై ఆగస్టు","సాయంత్రం నాలుగు","కిరణ్ కుమార్ శర్మ","డబుల్ తొమ్మిది ఎనిమిది ఏడు డబుల్ ఆరు ఐదు నాలుగు మూడు","హాఁ"]),
    (9, "Off-topic mid", ["శ్రీనివాస్ కిషోర్","కొత్త","కన్సల్టేషన్ ఫీజు ఎంత?","రేపు","మూడు","సత్యనారాయణ మూర్తి","తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి","అవును"]),
    (10, "Ambiguous time", ["శ్రీనివాస్ కిషోర్","కొత్త","వచ్చే శుక్రవారం","పది గంటలకి","మధ్యాహ్నం","రెండు","భవాని శంకర్","తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు సున్నా ఒకటి","సరే"]),
    (11, "Long formal name", ["హలో శ్రీనివాస్ కిషోర్","ఫాలో-అప్","పదిహేను జులై","ఒంటి గంటకి","రామచంద్ర నారాయణ మూర్తి","తొమ్మిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా ఎనిమిది","అవును చేయండి"]),
    (12, "Chandrashekhar switch", ["చంద్రశేఖర్","అయితే శ్రీనివాస్ కిషోర్","కొత్త","ఇరవై రెండు జూన్","మూడున్నర","పద్మావతి","తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు సున్నా సున్నా ఒకటి రెండు మూడు","హాఁ"]),
    (13, "Step by step", ["డాక్టర్ అపాయింట్మెంట్","శ్రీనివాస్ కిషోర్","కొత్తది","ఇరవై ఒకటి జులై","నాలుగు గంటలకి","గోపాల్ రెడ్డి","తొమ్మిది ఆరు ఏడు ఎనిమిది తొమ్మిది సున్నా ఒకటి రెండు మూడు నాలుగు","ok"]),
    (14, "Telugu num date", ["శ్రీనివాస్ కిషోర్","ఫాలో-అప్","పద్నాలుగు జూలై","రెండు గంటలకి","సరస్వతి దేవి","తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి తొమ్మిది","సరేనా అవును"]),
    (15, "Triple digit", ["శ్రీనివాస్ కిషోర్","కొత్త","వచ్చే మంగళవారం","సాయంత్రం నాలుగున్నర","మురళీ కృష్ణ","ట్రిపుల్ తొమ్మిది ఆరు ఏడు ఎనిమిది ఐదు నాలుగు మూడు రెండు","అవును"]),
    (16, "Busy twice", ["శ్రీనివాస్ కిషోర్","కొత్త","వచ్చే గురువారం","ఒంటి గంటకి","రెండు","మూడు","హర్షవర్ధన్","తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా","yes"]),
    (17, "Mixed Tel+En", ["I want to book appointment with Srinivas Kishore garu","new patient","ఇరవై తొమ్మిది జూన్","2 గంటలకి","Sunita Verma","nine eight seven six five four three two one zero","అవును సరే"]),
    (18, "Single shot", ["నమస్తే, నా పేరు ప్రభాకర్ రావు, శ్రీనివాస్ కిషోర్ గారితో రేపు మధ్యాహ్నం మూడు గంటలకి కొత్త అపాయింట్మెంట్, నా నంబర్ తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి","అవును"]),
    (19, "Kiranmayi switch", ["కిరణ్మయి గారు","శ్రీనివాస్ కిషోర్","ఫాలో-అప్","ఇరవై ఏడు జూన్","నాలుగు గంటలకి","వసుంధర","తొమ్మిది ఒకటి రెండు మూడు నాలుగు ఐదు ఆరు ఏడు ఎనిమిది తొమ్మిది","okay"]),
    (20, "Phone correction last10", ["శ్రీనివాస్ కిషోర్","కొత్త","పన్నెండు జులై","మూడు గంటలకి","శంకర్ నారాయణ","సారీ తప్పైంది, తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి తొమ్మిది","అవును"]),
]


async def get_gcal_token():
    tenant_id = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
    user_token = await asyncio.to_thread(supabase_adapter.get_google_tokens, tenant_id)
    if not user_token or not user_token.get("refresh_token"):
        return None
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from auth_config import CLIENT_ID, CLIENT_SECRET, TOKEN_URI
    creds = Credentials(token=None, refresh_token=user_token["refresh_token"],
                        token_uri=TOKEN_URI, client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                        scopes=["https://www.googleapis.com/auth/calendar"])
    await asyncio.to_thread(creds.refresh, Request())
    return creds.token


async def run_backend(backend, prompt, gcal_token):
    print(f"\n{'='*80}\n  BACKEND: {backend.upper()}\n{'='*80}")
    results = []
    for idx, label, turns in SCENARIOS:
        stats = {"ttfts": [], "totals": [], "tool_calls": [], "tool_latencies": [], "errors": 0}
        history = []; booked_args = None; booked_uid = None
        t0 = time.time()
        try:
            for um in turns:
                ti = await turn(history, um, prompt, backend, gcal_token, stats)
                if ti and ti[0] == "book_appointment":
                    booked_args = normalize_book_args(ti[1])
                    result_str = ti[2] or ""
                    m = re.search(r'Event ID:\s*(\S+)', result_str)
                    if m: booked_uid = m.group(1)
                    if booked_uid: break
        except Exception as e:
            print(f"  EXC: {type(e).__name__}: {str(e)[:80]}")
        dur = int(time.time() - t0)
        actually_booked = bool(booked_uid)
        passed = actually_booked
        status = "PASS" if passed else "FAIL"
        med_ttft = int(statistics.median(stats["ttfts"])) if stats["ttfts"] else 0
        med_tool = int(statistics.median(stats["tool_latencies"])) if stats["tool_latencies"] else 0
        n_tools = len(stats["tool_calls"])
        print(f"  [{status}] #{idx:2d} {label:25s} ({dur:2d}s) ttft={med_ttft}ms tool={med_tool}ms n_tools={n_tools}")
        if booked_uid:
            print(f"          uid={booked_uid[:14]}  start_time={booked_args.get('start_time','')!r}")
        results.append({"id":idx,"pass":passed,"booked":actually_booked,"uid":booked_uid,
                        "med_ttft":med_ttft,"med_tool":med_tool,"dur":dur,"tools":stats["tool_calls"]})
    return results


async def main():
    prompt = open('/tmp/prompt_final.txt', 'r', encoding='utf-8').read()
    print(f"\n20-SCENARIO A/B — Cal.com vs Google Calendar (LIVE)")
    print(f"calcom.enabled={calcom.enabled}  event_type_id={calcom.event_type_id}")
    token = await get_gcal_token()
    print(f"GCal token: {'OK' if token else 'MISSING'}")

    t_all = time.time()
    # Run Cal.com FIRST so its rejections aren't caused by GCal events
    cc_results = await run_backend("calcom", prompt, token)

    # Clean Cal.com bookings before GCal run (so GCal events don't conflict with Cal.com on next run)
    print("\n[CLEANUP] Cancelling Cal.com bookings before GCal run...")
    import urllib.request, urllib.error
    API_KEY = os.environ.get("CALCOM_API_KEY", "")
    def cal_api(method, path, body=None, ver="2024-08-13"):
        url = f"https://api.cal.com/v2{path}"
        req = urllib.request.Request(url, data=(json.dumps(body).encode() if body else None), method=method, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/120",
            "Authorization": f"Bearer {API_KEY}",
            "cal-api-version": ver, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()
    c, b = cal_api("GET", "/bookings?status=upcoming&take=50")
    if c == 200:
        items = json.loads(b).get("data") or []
        for it in items:
            uid = it.get("uid")
            if uid:
                cal_api("POST", f"/bookings/{uid}/cancel", {"cancellationReason": "test cleanup"})
        print(f"  Cancelled {len(items)} Cal.com bookings")
    await asyncio.sleep(3)  # let Cal.com sync

    gc_results = await run_backend("gcal", prompt, token)

    print(f"\n{'='*80}\nSUMMARY\n{'='*80}")
    def summarize(label, R):
        pc = sum(1 for r in R if r["pass"])
        tts = [r["med_ttft"] for r in R if r["med_ttft"]]
        tls = [r["med_tool"] for r in R if r["med_tool"]]
        durs = [r["dur"] for r in R]
        print(f"\n{label}")
        print(f"  Booked: {pc}/{len(R)}  ({pc*100//len(R)}%)")
        if tts: print(f"  LLM ttft median:        {int(statistics.median(tts))}ms")
        if tls: print(f"  Backend tool median:    {int(statistics.median(tls))}ms")
        if durs: print(f"  Scenario duration med:  {int(statistics.median(durs))}s")
    summarize("CAL.COM", cc_results)
    summarize("GOOGLE CALENDAR", gc_results)
    print(f"\nWall: {int(time.time()-t_all)}s")
    print(f"\nPer-scenario:")
    print(f"{'#':>3} {'Scenario':25s} {'Cal.com':10s} {'GCal':10s}")
    for cc, gc in zip(cc_results, gc_results):
        print(f"{cc['id']:>3} {('#'+str(cc['id'])):<25s} {'PASS' if cc['pass'] else 'FAIL':10s} {'PASS' if gc['pass'] else 'FAIL':10s}")


if __name__ == "__main__":
    asyncio.run(main())
