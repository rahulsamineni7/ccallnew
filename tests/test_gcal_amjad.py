import sys, asyncio, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb, supabase_adapter
from google_calendar_integration import GoogleCalendarIntegration

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent_data = r.data
    user_token = supabase_adapter.get_google_tokens(agent_data["user_id"])
    
    docs = agent_data.get("metadata", {}).get("google_sheets_config", {}).get("doctors", [])
    cal_id = next((d.get("calendar_id") for d in docs if d.get("name") == "Amjad Khan"), None)
    
    if not cal_id:
        print("Amjad Khan calendar ID not found!")
        return

    gcal = GoogleCalendarIntegration()
    from agent_groq import GroqAgent
    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        user_settings={},
        user_token=user_token
    )
    access_token = await ag._get_access_token()
    
    day_start = "2026-07-08T13:00:00+05:30"
    day_end = "2026-07-08T16:30:00+05:30"
    
    print("=== EVENTS ===")
    events = await gcal.list_events(access_token, day_start, day_end, calendar_id=cal_id)
    for e in events:
        print(e.get('summary'), e.get('start'), e.get('end'), e.get('transparency'))
        
    print("\n=== FREEBUSY ===")
    busy = await gcal.query_freebusy(access_token, day_start, day_end, calendar_id=cal_id)
    print(busy)

if __name__ == "__main__":
    asyncio.run(main())
