import sys, asyncio, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb, supabase_adapter
from google_calendar_integration import gcal_client
from agent_groq import GroqAgent

AGENT_ID = "0ec1158c-dd95-4f6f-abb2-3400363ac5c9"

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent_data = r.data
    user_token = supabase_adapter.get_google_tokens(agent_data["user_id"])
    
    ag = GroqAgent(api_key="123", phone="123", user_settings={}, agent_metadata=agent_data.get("metadata", {}), user_token=user_token)
    access_token = await ag._get_access_token()
    
    day_start = "2026-07-21T00:00:00+05:30"
    day_end = "2026-07-21T23:59:59+05:30"
    
    cals_to_check = [
        ("primary", "primary"),
        ("Amjad Khan", ag._get_calendar_id("Amjad Khan")),
        ("Srinivas Kishore", ag._get_calendar_id("Srinivas Kishore")),
        ("Dr Kiranmay", ag._get_calendar_id("Dr Kiranmay"))
    ]
    
    for name, cal_id in cals_to_check:
        print(f"\n=== EVENTS FOR {name} (cal_id: {cal_id}) ===")
        events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
        for e in events:
            print(f"Summary: {e.get('summary')}")
            print(f"Desc: {e.get('description')}")
            print(f"Start: {e.get('start')}, End: {e.get('end')}")
            print(f"Transparency: {e.get('transparency')}")
            print(f"Organizer: {e.get('organizer')}")
            print(f"Attendees: {[a.get('displayName') or a.get('email') for a in e.get('attendees', [])]}")
            print("---")
            
        print(f"\n=== FREEBUSY FOR {name} ===")
        busy = await gcal_client.query_freebusy(access_token, day_start, day_end, calendar_id=cal_id)
        print(busy)

if __name__ == "__main__":
    asyncio.run(main())
