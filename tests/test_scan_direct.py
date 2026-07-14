import sys, asyncio, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb, supabase_adapter
from agent_groq import GroqAgent

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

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

    args = {'date': '2026-07-08', 'doctor_name': 'Amjad Khan', 'time': ''}
    res = await ag._execute_tool_native("check_availability_of_slots", args)
    print("TOOL RESULT:", res)

if __name__ == "__main__":
    asyncio.run(main())
