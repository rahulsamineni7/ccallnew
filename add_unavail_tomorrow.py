import sys, asyncio, os
import datetime as dt
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb, supabase_adapter
from google_calendar_integration import GoogleCalendarIntegration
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
        user_settings={},
        automation_rules=[],
        user_token=user_token,
        output_sample_rate=24000,
        agent_metadata=agent_data.get("metadata", {}),
    )
    
    gcal = GoogleCalendarIntegration()
    
    docs = agent_data.get("metadata", {}).get("google_sheets_config", {}).get("doctors", [])
    
    # Target date: Tomorrow (July 8, 2026)
    date_to_test = "2026-07-08"
    # Unavailability from 2:00 PM to 4:00 PM
    unavail_start = f"{date_to_test}T14:00:00+05:30"
    unavail_end = f"{date_to_test}T16:00:00+05:30"
    
    print(f"Creating Unavailability Events on Google Calendar for {date_to_test} (14:00 - 16:00)...")
    
    access_token = await ag._get_access_token()
    
    for doc in docs:
        if isinstance(doc, dict):
            name = doc.get("name")
            cal_id = doc.get("calendar_id")
            
            # Insert OOO event
            res = await gcal.insert_event(
                access_token,
                summary="Out of office",
                description="Random unavailability block for testing",
                start_iso=unavail_start,
                end_iso=unavail_end,
                extended_private={},
                calendar_id=cal_id
            )
            if res:
                print(f"Created OOO for {name} on calendar {cal_id}: {res.get('id', 'FAILED')}")
            else:
                print(f"Failed to create OOO for {name}")

if __name__ == "__main__":
    asyncio.run(main())
