import asyncio
from backend.supabase_client import supabase_adapter
import automation_engine
from backend.custom_tools_engine import execute_custom_api_tool
from prefill_aig_agent import AIG_TOOLS

async def test():
    # 1. Fetch valid google token from default tenant user
    user_id = "655b1b48-66b6-4455-9a92-3fcac8c377eb"
    user_tokens = supabase_adapter.get_google_tokens(user_id)
    print("Found user tokens:", bool(user_tokens))
    access_token = await automation_engine.get_google_access_token(user_tokens)
    print("Obtained Google Access Token:", bool(access_token))

    sample_args = {
        "check_availability_of_slots": {"doctor_name": "Srinivas Kishore", "date": "2026-08-20"},
        "book_appointment": {"doctor_name": "Dr. Srinivas Kishore", "customer_name": "Vineel", "start_time": "2026-08-20T11:00:00+05:30", "customer_phone": "7569247122", "reason": "ENT checkup"},
        "find_appointment": {"phone": "7569247122", "patient_name": "Vineel", "original_date": "2026-08-20"},
        "reschedule_appointment": {"appointment_id": "apt_123", "new_start_time": "2026-08-21T14:30:00+05:30", "doctor_name": "Srinivas Kishore"},
        "cancel_appointment": {"appointment_id": "apt_123", "reason": "Not feeling well"},
        "add_to_waitlist": {"patient_name": "Vineel", "phone": "7569247122", "doctor_name": "Srinivas Kishore", "preferred_date": "2026-08-20", "preferred_time": "11:00"},
        "call_transfer": {"reason": "Patient requested human supervisor", "patient_name": "Vineel"},
        "lookup": {"query": "Vineel"}
    }

    for tool in AIG_TOOLS:
        tname = tool["name"]
        args = sample_args.get(tname, {})
        res = await execute_custom_api_tool(tool, args, google_access_token=access_token)
        print(f"[OK] Tool [{tname}]: {str(res)[:120]}...")

if __name__ == "__main__":
    asyncio.run(test())
