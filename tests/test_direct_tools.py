import sys, asyncio, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb, supabase_adapter

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent_data = r.data
    user_token = supabase_adapter.get_google_tokens(agent_data["user_id"])

    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings={},
        automation_rules=[],
        user_token=user_token,
        output_sample_rate=24000,
        agent_metadata=agent_data.get("metadata", {}),
    )
    
    print("Testing scan_day_availability for July 23, 2026...")
    res1 = await ag._execute_tool("scan_day_availability", {"date": "2026-07-23", "time": ""})
    print("Result 1 (Day Scan):", res1)

    print("\nTesting scan_day_availability for July 23, 1:00 PM...")
    res2 = await ag._execute_tool("scan_day_availability", {"date": "2026-07-23", "time": "13:00"})
    print("Result 2 (1 PM Scan):", res2)
    
    print("\nTesting book_calendar_event for July 23, 3:00 PM...")
    # NOTE: In test, we shouldn't actually book unless we want to litter the calendar, 
    # but since the prompt says 'try booking', we can test it once.
    ag.history.append({"role": "assistant", "content": "is this correct?"})
    ag.history.append({"role": "user", "content": "yes"})
    res3 = await ag._execute_tool_native("book_appointment", {
        "start_time": "2026-07-23T15:00:00+05:30",
        "customer_name": "Test Script",
        "customer_phone": "1234567890",
        "reason": "Follow-up"
    })
    print("Result 3 (3 PM Booking):", res3)

if __name__ == "__main__":
    asyncio.run(main())
