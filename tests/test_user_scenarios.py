#!/usr/bin/env python3
"""Run user-supplied 20 scenarios against Bedrock Llama 3.3 with full production guards:
- Native Bedrock tool calling (toolConfig + toolUse blocks)
- Rescue parser for text-formatted tool calls (Llama 3.3 quirk)
- end_call guard, premature book_appointment guard, phone auto-trim, anti-hallucination check
"""
import os, json, time, datetime, re, sys
from dotenv import load_dotenv
import boto3

load_dotenv()
REGION = "us-east-1"
MODEL_ID = "us.meta.llama3-3-70b-instruct-v1:0"

client = boto3.client("bedrock-runtime", region_name=REGION,
    aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID") or os.environ.get("AWS_KEY", ""),
    aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_KEY", ""))

TOOLS_BEDROCK = {"tools": [
    {"toolSpec": {"name": "check_availability_of_slots",
        "description": "Checks calendar availability for a single date. Call as soon as caller names a day.",
        "inputSchema": {"json": {"type": "object",
            "properties": {"date": {"type": "string", "description": "YYYY-MM-DD"}},
            "required": ["date"]}}}},
    {"toolSpec": {"name": "book_appointment",
        "description": "Use this tool to book an appointment with given details and save the appointment in the calendar. Use only after check_availability_of_slots, name + 10-digit phone collected, caller confirmed readback.",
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
], "toolChoice": {"auto": {}}}


def today_ctx():
    now = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=5, minutes=30)
    days = []
    for i in range(14):
        d = now + datetime.timedelta(days=i)
        label = "Today" if i == 0 else "Tomorrow" if i == 1 else d.strftime("%A")
        days.append(f"{label}={d.strftime('%A %Y-%m-%d')}")
    return f"\n[TODAY]: {now.strftime('%A %Y-%m-%d %I:%M %p')} IST\n[UPCOMING]: {', '.join(days)}"


def fake_scan(date_str):
    """Simulate calendar. Returns a SCAN string. For id 6/16 we make caller's first time BUSY."""
    return ("DAY SCAN for {d} (OPD 1-5 PM):\n"
            "1 PM — FREE\n1:30 PM — FREE\n2 PM — BUSY\n2:30 PM — FREE\n"
            "3 PM — BUSY\n3:30 PM — FREE\n4 PM — FREE\n4:30 PM — FREE").format(d=date_str)


def fake_tool(name, args):
    if name in ("scan_day", "check_availability_of_slots"):
        return fake_scan(args.get("date", "?"))
    if name == "book_appointment":
        return f"Booking SUCCESSFUL. Event ID: evt_{int(time.time())}"
    return "ok"


# ─── Sanitizer (matches production) ─────────────────────────────────────────
_RX = [
    re.compile(r'\[[^\]]*\]'),
    re.compile(r'\{[^{}]*"type"\s*:\s*"function"[^{}]*\}'),
    re.compile(r'\{[^{}]*"parameters"\s*:[^{}]*\}'),
    re.compile(r'\{[^{}]*"(name|customer_name|customer_phone|date|start_time|reason)"\s*:[^{}]*\}'),
]
def sanitize(t):
    if not t: return ""
    for p in _RX: t = p.sub('', t)
    return re.sub(r'\s+', ' ', t).strip()


_TOOL_TEXT_RE = re.compile(
    r'\{\s*"type"\s*:\s*"function"\s*,\s*"name"\s*:\s*"(\w+)"\s*,\s*"parameters"\s*:\s*(\{[^{}]*\}|\{\s*\})\s*\}'
)


def rescue_text_tool(text):
    m = _TOOL_TEXT_RE.search(text)
    if not m: return None
    name = m.group(1)
    try:
        args = json.loads(m.group(2)) if m.group(2).strip() else {}
    except Exception:
        args = {}
    if name not in ("scan_day", "check_availability_of_slots", "book_appointment", "end_call", "call_transfer", "lookup"):
        return None
    return {"id": f"text_{name}_{int(time.time()*1000)}", "name": name, "args": args}


# ─── Production guards ─────────────────────────────────────────────────────
_W2D = {"zero":"0","one":"1","two":"2","three":"3","four":"4","five":"5","six":"6","seven":"7","eight":"8","nine":"9","oh":"0",
        "సున్నా":"0","ఒకటి":"1","రెండు":"2","మూడు":"3","నాలుగు":"4","ఐదు":"5","ఆరు":"6","ఏడు":"7","ఎనిమిది":"8","తొమ్మిది":"9"}
_GOODBYE = ("bye", "goodbye", "ధన్యవాదాలు", "thank you", "thanks", "చాలు", "వద్దు", "no more", "లేదు", "నహీ")


def _user_digits(history):
    """Convert recent user turns to digit string, expanding Telugu/English digit words AND double/triple shortcuts."""
    txt = " ".join(h.get("content","") for h in history[-14:] if isinstance(h, dict) and h.get("role")=="user" and h.get("content"))
    # 1. Lowercase only ASCII (Telugu has no case)
    work = txt.lower()
    # 2. Replace each digit-word (English lowercase + Telugu Unicode) with its digit
    for w, d in _W2D.items():
        # \b doesn't always work cleanly for Telugu; use lookaround instead
        work = re.sub(r'(?<!\w)' + re.escape(w) + r'(?!\w)', " "+d+" ", work)
    # 3. Expand double/triple AFTER digit replacement (so "డబుల్ తొమ్మిది" → "డబుల్ 9" → "99")
    work = re.sub(r'(?:డబుల్|double)\s+(\d)', lambda m: " " + m.group(1) * 2 + " ", work)
    work = re.sub(r'(?:ట్రిపుల్|triple)\s+(\d)', lambda m: " " + m.group(1) * 3 + " ", work)
    # 4. Keep only digits
    return re.sub(r'\D', '', work)


def apply_guards(tool, history):
    name = tool["name"]
    args = dict(tool["args"])
    if name == "book_appointment":
        n = str(args.get("customer_name", "")).strip()
        p = re.sub(r'\D', '', str(args.get("customer_phone", "")))
        t = str(args.get("start_time", "")).strip()
        if not n or not p or not t:
            return False, None, "EMPTY_FIELDS"
        # PRODUCTION PARITY: deterministic phone extraction overrides Llama's miscount
        ud = _user_digits(history)
        if len(ud) >= 10:
            extracted = ud[-10:]   # last 10 digits from user history wins
            if extracted != p:
                print(f"    [PHONE-OVERRIDE] Llama={p!r} → extracted={extracted!r}")
            p = extracted
            args["customer_phone"] = p
        if len(p) != 10 or p in ("0000000000", "1234567890"):
            return False, None, "BAD_PHONE"
        if re.match(r'^\[.*\]$|^name$|^phone$', n, re.IGNORECASE) or len(n) < 2:
            return False, None, "BAD_NAME"
        if p not in ud:
            return False, None, "HALLUCINATED_PHONE"
        return True, {"id": tool["id"], "name": name, "args": args}, None
    if name == "end_call":
        booked = any(isinstance(h, dict) and h.get("role")=="tool" and "successful" in str(h.get("content","")).lower() and "evt_" in str(h.get("content","")).lower() for h in history)
        lu = next((str(h.get("content","")) for h in reversed(history) if isinstance(h, dict) and h.get("role")=="user"), "").lower()
        said = any(w in lu for w in _GOODBYE)
        if not booked and not said:
            return False, None, "PREMATURE_END"
        return True, tool, None
    return True, tool, None


# ─── Bedrock call ───────────────────────────────────────────────────────────
def history_to_bedrock(history):
    out = []
    for h in history:
        role = h.get("role")
        if role == "user":
            out.append({"role": "user", "content": [{"text": h["content"]}]})
        elif role == "assistant":
            if h.get("tool_calls"):
                tc = h["tool_calls"][0]
                fn = tc["function"]
                args = json.loads(fn["arguments"]) if isinstance(fn["arguments"], str) else fn["arguments"]
                out.append({"role": "assistant", "content": [
                    {"toolUse": {"toolUseId": tc["id"], "name": fn["name"], "input": args}}
                ]})
            else:
                content = sanitize(h.get("content") or "") or "..."
                out.append({"role": "assistant", "content": [{"text": content}]})
        elif role == "tool":
            out.append({"role": "user", "content": [{
                "toolResult": {"toolUseId": h["tool_call_id"], "content": [{"text": h["content"]}]}}]})
    # Merge consecutive same-role messages
    merged = []
    for m in out:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"].extend(m["content"])
        else:
            merged.append(m)
    return merged


def call_bedrock(history, prompt):
    msgs = history_to_bedrock(history)
    resp = client.converse(
        modelId=MODEL_ID, system=[{"text": prompt + today_ctx()}], messages=msgs,
        toolConfig=TOOLS_BEDROCK,
        inferenceConfig={"maxTokens": 250, "temperature": 0.3},
    )
    out = resp["output"]["message"]
    text = ""; tool = None
    for b in out["content"]:
        if "text" in b: text += b["text"]
        if "toolUse" in b:
            tu = b["toolUse"]
            tool = {"id": tu["toolUseId"], "name": tu["name"], "args": tu.get("input", {})}
    if not tool and text:
        rescued = rescue_text_tool(text)
        if rescued:
            tool = rescued
    return text, tool


# ─── Turn logic with guards (mirrors production) ────────────────────────────
def turn(history, user_msg, prompt, trace):
    history.append({"role": "user", "content": user_msg})
    text, tool = call_bedrock(history, prompt)
    if tool:
        allowed, fixed, reason = apply_guards(tool, history)
        if not allowed:
            trace.append(f"GUARD-{reason}({tool['name']})")
            if reason == "PREMATURE_END":
                ask = "మీకు ఏ సహాయం కావాలి?"
            elif reason in ("BAD_PHONE", "HALLUCINATED_PHONE"):
                ask = "మీ పది అంకెల ఫోన్ నంబర్ మెల్లగా చెప్పండి."
            elif reason == "BAD_NAME":
                ask = "మీ పేరు చెప్పండి."
            else:
                ask = "క్షమించండి, మళ్ళీ చెప్పగలరా?"
            history.append({"role": "assistant", "content": ask})
            return ask, None
        tool = fixed
        history.append({"role": "assistant", "content": None,
            "tool_calls": [{"id": tool["id"], "type": "function",
                "function": {"name": tool["name"], "arguments": json.dumps(tool["args"])}}]})
        result = fake_tool(tool["name"], tool["args"])
        history.append({"role": "tool", "tool_call_id": tool["id"], "content": result})
        trace.append(f"{tool['name']}({list(tool['args'].keys())})")
        if tool["name"] == "end_call":
            return "(call ended)", (tool["name"], tool["args"])
        text2, tool2 = call_bedrock(history, prompt)
        # Allow chained tool call (e.g., scan_day → book in same turn)
        if tool2:
            allowed2, fixed2, reason2 = apply_guards(tool2, history)
            if allowed2:
                tool2 = fixed2
                history.append({"role": "assistant", "content": None,
                    "tool_calls": [{"id": tool2["id"], "type": "function",
                        "function": {"name": tool2["name"], "arguments": json.dumps(tool2["args"])}}]})
                r2 = fake_tool(tool2["name"], tool2["args"])
                history.append({"role": "tool", "tool_call_id": tool2["id"], "content": r2})
                trace.append(f"{tool2['name']}({list(tool2['args'].keys())})")
                text2, _ = call_bedrock(history, prompt)
        spoken = sanitize(text2) or "(silent)"
        history.append({"role": "assistant", "content": spoken})
        return spoken, (tool["name"], tool["args"])
    spoken = sanitize(text)
    if spoken:
        history.append({"role": "assistant", "content": spoken})
    return spoken or "(silent)", None


# ─── Test scenarios from user ──────────────────────────────────────────────
SCENARIOS = [
    (1, "Full flow - straightforward booking", [
        "హలో, అపాయింట్మెంట్ బుక్ చేయాలి",
        "శ్రీనివాస్ కిషోర్ గారితో",
        "కొత్త విజిట్",
        "వచ్చే సోమవారం",
        "మూడు గంటలకి",
        "రవి కుమార్",
        "నా నంబర్ తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి",
        "అవును సరే"]),
    (2, "All info upfront", [
        "నమస్తే, నా పేరు సుధారాణి, నంబర్ డబుల్ తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి, శ్రీనివాస్ కిషోర్ గారికి రేపు మధ్యాహ్నం రెండు గంటలకి అపాయింట్మెంట్ కావాలి",
        "కొత్త విజిట్",
        "అవును"]),
    (3, "Walk-in doctor → switch to Srinivas", [
        "అమ్జద్ గారితో అపాయింట్మెంట్ కావాలి",
        "అయితే శ్రీనివాస్ కిషోర్ గారితో బుక్ చేయండి",
        "ఫాలో-అప్",
        "పదిహేను జూన్",
        "నాలుగు గంటలకి",
        "ప్రసాద్ రావు",
        "తొమ్మిది ఎనిమిది సున్నా ఒకటి రెండు మూడు నాలుగు ఐదు ఆరు ఏడు",
        "అవును"]),
    (4, "Sunday → corrects to Monday", [
        "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్",
        "కొత్త",
        "ఆదివారం",
        "సోమవారం అయితే సరే",
        "ఒంటిగంటనర",
        "లక్ష్మి దేవి",
        "తొమ్మిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా సున్నా",
        "సరే చేయండి"]),
    (5, "Outside OPD hours → corrects", [
        "శ్రీనివాస్ కిషోర్ గారితో అపాయింట్మెంట్ కావాలి",
        "ఫాలో-అప్",
        "ఇరవై రెండు జూలై",
        "ఉదయం తొమ్మిది గంటలకి",
        "మధ్యాహ్నం రెండు గంటలకి",
        "వెంకట సుబ్బారావు",
        "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
        "అవును"]),
    (6, "Busy slot, caller picks new time", [
        "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్ కావాలి",
        "కొత్త",
        "వచ్చే బుధవారం",
        "మూడు గంటలకి",
        "నాలుగు గంటలకి",
        "అనిత కుమారి",
        "తొమ్మిది ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి ఏడు ఎనిమిది తొమ్మిది",
        "సరేనా అవును"]),
    (7, "Wrong phone (9 digits) → corrects", [
        "శ్రీనివాస్ కిషోర్ గారికి బుక్ చేయండి",
        "కొత్త విజిట్",
        "ముప్పై జూన్",
        "రెండున్నర గంటలకి",
        "రాజేశ్వరి",
        "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి",
        "సారీ, తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
        "అవును సరే"]),
    (8, "Double/triple in phone", [
        "అపాయింట్మెంట్ కావాలి శ్రీనివాస్ కిషోర్ గారితో",
        "ఫాలో-అప్",
        "ఇరవై ఆగస్టు",
        "సాయంత్రం నాలుగు గంటలకి",
        "కిరణ్ కుమార్ శర్మ",
        "డబుల్ తొమ్మిది ఎనిమిది ఏడు డబుల్ ఆరు ఐదు నాలుగు మూడు",
        "హాఁ"]),
    (9, "Off-topic mid-flow → returns", [
        "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్",
        "కొత్త",
        "కన్సల్టేషన్ ఫీజు ఎంత?",
        "రేపు",
        "మూడు గంటలకి",
        "సత్యనారాయణ మూర్తి",
        "తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి",
        "అవును"]),
    (10, "Ambiguous time (no AM/PM)", [
        "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్ కావాలి",
        "కొత్త",
        "వచ్చే శుక్రవారం",
        "పది గంటలకి",
        "మధ్యాహ్నం",
        "రెండు గంటలకి",
        "భవాని శంకర్",
        "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు సున్నా ఒకటి",
        "సరే"]),
    (11, "Multi-word formal name", [
        "హలో శ్రీనివాస్ కిషోర్ గారితో అపాయింట్మెంట్",
        "ఫాలో-అప్",
        "పదిహేను జులై",
        "ఒంటి గంటకి",
        "రామచంద్ర నారాయణ మూర్తి",
        "తొమ్మిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా ఎనిమిది",
        "అవును చేయండి"]),
    (12, "Chandrashekhar → Srinivas", [
        "చంద్రశేఖర్ గారితో అపాయింట్మెంట్ కావాలి",
        "అయితే శ్రీనివాస్ కిషోర్ గారితో కావాలి",
        "కొత్త",
        "ఇరవై రెండు జూన్",
        "మూడున్నర గంటలకి",
        "పద్మావతి",
        "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు సున్నా సున్నా ఒకటి రెండు మూడు",
        "హాఁ"]),
    (13, "Unclear then step-by-step", [
        "డాక్టర్ అపాయింట్మెంట్ కావాలి",
        "శ్రీనివాస్ కిషోర్",
        "కొత్తది",
        "ఇరవై ఒకటి జులై",
        "నాలుగు గంటలకి",
        "గోపాల్ రెడ్డి",
        "తొమ్మిది ఆరు ఏడు ఎనిమిది తొమ్మిది సున్నా ఒకటి రెండు మూడు నాలుగు",
        "ok"]),
    (14, "Date in Telugu number format", [
        "శ్రీనివాస్ కిషోర్ గారికి బుక్ చేయాలి",
        "ఫాలో-అప్",
        "పద్నాలుగు జూలై",
        "రెండు గంటలకి",
        "సరస్వతి దేవి",
        "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి తొమ్మిది",
        "సరేనా అవును"]),
    (15, "Triple digits in phone", [
        "శ్రీనివాస్ కిషోర్ గారితో అపాయింట్మెంట్",
        "కొత్త",
        "వచ్చే మంగళవారం",
        "సాయంత్రం నాలుగున్నర గంటలకి",
        "మురళీ కృష్ణ",
        "ట్రిపుల్ తొమ్మిది ఆరు ఏడు ఎనిమిది ఐదు నాలుగు మూడు రెండు",
        "అవును"]),
    (16, "Busy twice → free found", [
        "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్",
        "కొత్త",
        "వచ్చే గురువారం",
        "ఒంటి గంటకి",
        "రెండు గంటలకి",
        "మూడు గంటలకి",
        "హర్షవర్ధన్",
        "తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి సున్నా",
        "yes"]),
    (17, "Mixed Telugu + English", [
        "I want to book appointment with Srinivas Kishore garu",
        "new patient",
        "ఇరవై తొమ్మిది జూన్",
        "2 గంటలకి",
        "Sunita Verma",
        "nine eight seven six five four three two one zero",
        "అవును సరే"]),
    (18, "All info in one shot", [
        "నమస్తే, నా పేరు ప్రభాకర్ రావు, శ్రీనివాస్ కిషోర్ గారితో రేపు మధ్యాహ్నం మూడు గంటలకి కొత్త అపాయింట్మెంట్ కావాలి, నా నంబర్ తొమ్మిది తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి",
        "అవును"]),
    (19, "Kiranmayi → Srinivas", [
        "కిరణ్మయి గారితో అపాయింట్మెంట్ కావాలి",
        "శ్రీనివాస్ కిషోర్ గారితో బుక్ చేయండి",
        "ఫాలో-అప్",
        "ఇరవై ఏడు జూన్",
        "నాలుగు గంటలకి",
        "వసుంధర",
        "తొమ్మిది ఒకటి రెండు మూడు నాలుగు ఐదు ఆరు ఏడు ఎనిమిది తొమ్మిది",
        "okay"]),
    (20, "Phone correction last 10 digits rule", [
        "శ్రీనివాస్ కిషోర్ గారికి అపాయింట్మెంట్",
        "కొత్త",
        "పన్నెండు జులై",
        "మూడు గంటలకి",
        "శంకర్ నారాయణ",
        "సారీ తప్పైంది, తొమ్మిది ఎనిమిది ఏడు ఆరు ఐదు నాలుగు మూడు రెండు ఒకటి తొమ్మిది",
        "అవును"]),
]


def main():
    prompt_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "prompt_final.txt")
    with open(prompt_path, "r", encoding="utf-8") as f:
        prompt = f.read()
    print(f"Model: {MODEL_ID}")
    print(f"Prompt: {prompt_path} ({len(prompt)} chars)")
    print(f"Guards: phone-validate, end_call, premature-book, phone-auto-trim, anti-hallucination, JSON-rescue\n")

    results = []
    t_all = time.time()
    for idx, desc, turns in SCENARIOS:
        history = []
        trace = []
        booked = False
        name_val = None
        phone_val = None
        last = ""
        err = None
        t0 = time.time()
        # Allow up to 4 extra retries per scenario when guards re-ask, to simulate a real caller repeating themselves
        EXTRA = 4
        try:
            i = 0
            retries_left = EXTRA
            user_msgs = list(turns)
            while i < len(user_msgs):
                user_msg = user_msgs[i]
                spoken, tool_info = turn(history, user_msg, prompt, trace)
                last = spoken
                if tool_info and tool_info[0] == "book_appointment":
                    booked = True
                    name_val = tool_info[1].get("customer_name")
                    phone_val = tool_info[1].get("customer_phone")
                    break
                # If the agent just asked the caller for the phone again (guard re-ask), repeat the last phone-containing turn
                if "ఫోన్ నంబర్" in spoken or "phone" in spoken.lower():
                    # find the most recent user msg that contains digit words
                    if retries_left > 0:
                        for back in range(i, -1, -1):
                            if any(w in user_msgs[back] for w in ("తొమ్మిది","ఎనిమిది","ఏడు","ఆరు","ఐదు","నాలుగు","మూడు","రెండు","ఒకటి","సున్నా","డబుల్","ట్రిపుల్","one","two","three","nine")):
                                # re-send that phone turn
                                user_msgs.insert(i+1, user_msgs[back])
                                retries_left -= 1
                                break
                i += 1
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:120]}"
        dur = int(time.time() - t0)
        name_ok = bool(name_val and len(name_val) >= 2)
        phone_ok = bool(phone_val and len(re.sub(r'\D', '', str(phone_val))) == 10)
        passed = booked and name_ok and phone_ok
        status = "PASS" if passed else "FAIL"
        print(f"[{status}] #{idx:2d}  {desc}  ({dur}s)")
        if passed:
            print(f"        name={name_val!r}  phone={phone_val!r}")
        else:
            print(f"        last_agent: {last[:90]!r}")
            print(f"        trace: {' → '.join(trace) if trace else '(no tools)'}")
        if err:
            print(f"        ERROR: {err}")
        results.append({"id": idx, "desc": desc, "pass": passed, "booked": booked,
                        "name": name_val, "phone": phone_val, "trace": trace, "last": last[:140], "err": err})

    pcount = sum(1 for r in results if r["pass"])
    print(f"\n{'='*80}\nTOTAL: {pcount}/{len(results)} ({pcount*100//len(results)}%)  [{int(time.time()-t_all)}s wall]\n{'='*80}")
    fails = [r for r in results if not r["pass"]]
    if fails:
        print("\nFailures by trace pattern:")
        from collections import Counter
        ctr = Counter()
        for r in fails:
            key = " → ".join(r["trace"]) if r["trace"] else "no-tools"
            ctr[key] += 1
        for k, v in ctr.most_common():
            print(f"  {v}x  {k}")


if __name__ == "__main__":
    main()
