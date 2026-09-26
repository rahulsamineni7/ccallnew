import os
import sys
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
import datetime as dt
from dotenv import load_dotenv
load_dotenv('.env')

from routes.scheduled_calls_worker import _render, _format_appointment_time, _kind_prompt_block, _KIND_GREETINGS
from agent_groq import GroqAgent

print("=== 1. VERIFYING APPOINTMENT TIME FORMATTER & GREETINGS ===")
sample_ctx_iso = {
    "patient_name": "రాహుల్",
    "doctor_name": "Dr. Lakshmi Konduru",
    "appointment_at": (dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30))) + dt.timedelta(days=1)).replace(hour=11, minute=0, second=0).isoformat(),
    "language": "te"
}

formatted_te = _format_appointment_time(sample_ctx_iso, "te")
print("Telugu formatted time:", repr(formatted_te))

sample_ctx_iso["language"] = "en"
sample_ctx_iso["patient_name"] = "Rahul"
formatted_en = _format_appointment_time(sample_ctx_iso, "en")
print("English formatted time:", repr(formatted_en))

sample_ctx_iso["language"] = "hi"
formatted_hi = _format_appointment_time(sample_ctx_iso, "hi")
print("Hindi formatted time:", repr(formatted_hi))

raw_te_greeting = _KIND_GREETINGS["reminder"]["te"]
rendered_te = _render(raw_te_greeting, {**sample_ctx_iso, "clinic": "Vislon Hospital", "language": "te", "patient_name": "రాహుల్"})
print("\nRendered Telugu greeting:\n", rendered_te)
assert "11:00" in rendered_te
assert "Vislon Hospital" in rendered_te or "Clinic" in rendered_te

raw_en_greeting = _KIND_GREETINGS["reminder"]["en"]
rendered_en = _render(raw_en_greeting, {**sample_ctx_iso, "clinic": "Vislon Hospital", "language": "en", "patient_name": "Rahul"})
print("\nRendered English greeting:\n", rendered_en)
assert "11:00" in rendered_en

print("\n=== 2. VERIFYING OUTBOUND REMINDER PROMPT BLOCK ===")
prompt_block = _kind_prompt_block("reminder", {**sample_ctx_iso, "language": "te"}, "Vislon Hospital")
print("Telugu reminder prompt block:\n", prompt_block[:300], "...\n")
assert "Vislon Hospital" in prompt_block
assert "700" in prompt_block
assert "reschedule_appointment" in prompt_block

print("\n=== 3. VERIFYING AGENT TOOL SCOPE FOR OUTBOUND REMINDER ===")
# Build dummy GroqAgent with reminder tool scope
agent = GroqAgent(
    api_key=os.environ.get("GROQ_API_KEY", "dummy"),
    phone="+919876543210",
    enable_calendar=True,
    output_sample_rate=8000
)
agent._is_outbound_campaign = True
agent._tool_scope = {
    "scan_day", "check_availability_of_slots", "book_appointment",
    "find_appointment", "reschedule_appointment", "cancel_appointment",
    "update_appointment", "add_to_waitlist", "call_transfer"
}
tools = agent._get_active_tools()
tool_names = {t.get("function", {}).get("name") for t in tools}
print("Active tool names for reminder agent:", tool_names)
assert "scan_day" in tool_names or "check_availability_of_slots" in tool_names
assert "book_appointment" in tool_names or "reschedule_appointment" in tool_names
assert getattr(agent, "_scheduled_no_tool", False) is False

print("\n=== 4. VERIFYING VISLON HOSPITAL LOCATION DISAMBIGUATION ===")
agent.detected_language = "te"
reloc_resp = agent._get_visilon_relocation_response()
print("Telugu relocation response:", reloc_resp)
assert "విస్లాన్" in reloc_resp or "Vislon" in reloc_resp or "హాస్పిటల్" in reloc_resp

print("\n>>> ALL OUTBOUND APPOINTMENT & PRODUCTION CHECKS PASSED! <<<")
