import sys, asyncio, os, json, datetime
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb
from google_calendar_integration import gcal_client
from agent_groq import GroqAgent

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

async def main():
    r = sb.table("agents").select("*, users(oauth_tokens)").eq("id", AGENT_ID).single().execute()
    user_token = r.data.get("users", {}).get("oauth_tokens")
    ag = GroqAgent(api_key="123", phone="123", user_settings={}, agent_metadata=r.data.get("metadata", {}), user_token=user_token)
    
    cal_id = ag._get_calendar_id("Amjad Khan")
    print("Resolved cal_id:", cal_id)
    
    access_token = await ag._get_access_token()
    date_str = "2026-07-08"
    opd_start_hour = 13
    opd_end_hour = 16
    opd_end_min = 30
    
    day_start = f"{date_str}T{opd_start_hour:02d}:00:00+05:30"
    day_end = f"{date_str}T{opd_end_hour:02d}:{opd_end_min:02d}:00+05:30"
    
    print(f"Querying freebusy from {day_start} to {day_end} on {cal_id}")
    busy_ranges = await gcal_client.query_freebusy(access_token, day_start, day_end, calendar_id=cal_id)
    print("Busy ranges:", busy_ranges)

    # Let's also check list_events just in case
    events = await gcal_client.list_events(access_token, day_start, day_end, calendar_id=cal_id)
    print("Events:", events)
    
if __name__ == "__main__":
    asyncio.run(main())
