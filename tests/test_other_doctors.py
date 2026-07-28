import sys, asyncio, os
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb, supabase_adapter
from agent_groq import GroqAgent

AGENT_ID = "0ec1158c-dd95-4f6f-abb2-3400363ac5c9"

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent_data = r.data
    user_token = supabase_adapter.get_google_tokens(agent_data["user_id"])

    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings={"system_instruction": agent_data.get("system_prompt")},
        automation_rules=[],
        user_token=user_token,
        output_sample_rate=24000,
        agent_metadata=agent_data.get("metadata", {}),
    )

    print("\n--- Testing Dr. Srinivas Kishore on July 8th ---")
    for time_str in ["13:00", "14:00", "15:00", "16:00"]:
        res = await ag._execute_tool_native(
            "check_availability_of_slots",
            {"doctor_name": "Dr. Srinivas Kishore", "date": "2026-07-08", "time": time_str}
        )
        print(f"Time {time_str}: {res}")
        
    print("\n--- Testing Dr. Kiranmay on July 8th ---")
    for time_str in ["13:00", "14:00", "15:00", "16:00"]:
        res = await ag._execute_tool_native(
            "check_availability_of_slots",
            {"doctor_name": "Dr. Kiranmay", "date": "2026-07-08", "time": time_str}
        )
        print(f"Time {time_str}: {res}")

if __name__ == "__main__":
    asyncio.run(main())
