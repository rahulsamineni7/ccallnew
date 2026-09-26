import asyncio
import time
import os
import sys
from dotenv import load_dotenv

load_dotenv("/opt/zyphra/.env")
sys.path.insert(0, "/opt/zyphra")
sys.path.insert(0, "/opt/zyphra/Vobiz-Python-SDK")

import vobiz
from backend.supabase_client import supabase
from vobiz_sdk_routes import _get_sessions, _resolve_user_settings, VOBIZ_AUTH_ID, VOBIZ_AUTH_TOKEN, VOBIZ_FROM_NUMBER
from agent_groq import GroqAgent

user_id = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
agent_id = "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"
to_number = "+917207871205"
session_id = f"vobiz-ob-{user_id}-{int(time.time())}"

print(f"[DISPATCH] Starting outbound test call to {to_number} with Agent {agent_id}...")

r = supabase.table("agents").select("*").eq("id", agent_id).execute()
if not r.data:
    print("[ERROR] Agent not found in Supabase")
    sys.exit(1)

agent_data = r.data[0]
settings = _resolve_user_settings(user_id)
system_prompt = agent_data.get("system_prompt", "")
greeting = agent_data.get("greeting_text") or "Hello Vineel, this is Priya calling from SimplifiNest. Can I have two minutes of your time?"

print(f"[DISPATCH] Greeting: {greeting}")
print(f"[DISPATCH] Pre-building agent session...")

pre_agent = GroqAgent(
    api_key=os.environ.get("GROQ_API_KEY"),
    phone=to_number,
    user_settings=settings,
    agent_metadata=agent_data.get("metadata")
)
pre_agent.update_system_prompt(system_prompt)

sessions = _get_sessions()
sessions[session_id] = {
    "user_id": user_id,
    "user_email": "test@zyphralabs.in",
    "settings": settings,
    "pre_rules": [],
    "calendar_enabled": False,
    "context": {
        "Customer Name": "Vineel",
        "Order ID": "ORD-9821",
        "Delivery Address": "67 Gachibowli Street",
        "Amount": "1499",
        "Product": "Premium Kitchen Storage Organizer Rack"
    },
    "system_prompt": system_prompt,
    "agent_id": agent_id,
    "pre_agent": pre_agent,
    "pre_base_prompt": system_prompt,
    "pre_greeting": greeting,
    "pre_audio": b"",
}

answer_url = f"https://zyphralabs.in/answer?call_type=outbound&session_id={session_id}&agent_id={agent_id}"
hangup_url = "https://zyphralabs.in/hangup"
fallback_url = "https://zyphralabs.in/fallback"

client = vobiz.RestClient(auth_id=VOBIZ_AUTH_ID, auth_token=VOBIZ_AUTH_TOKEN)
print(f"[DISPATCH] Calling Vobiz API: from={VOBIZ_FROM_NUMBER} to={to_number}")
print(f"[DISPATCH] Answer URL: {answer_url}")

response = client.calls.create(
    from_=VOBIZ_FROM_NUMBER,
    to_=to_number,
    answer_url=answer_url,
    answer_method="POST",
    hangup_url=hangup_url,
    hangup_method="POST",
    fallback_url=fallback_url,
    fallback_method="POST",
)

print(f"[DISPATCH] Vobiz Response: {response}")
call_uuid = getattr(response, "call_uuid", None) or getattr(response, "request_uuid", None) or str(response)
print(f"[DISPATCH] SUCCESS! Call UUID: {call_uuid}")
