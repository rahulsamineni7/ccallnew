import sys, asyncio, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb, supabase_adapter
from google_calendar_integration import GoogleCalendarIntegration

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
    
    date_to_test = "2026-07-24"
    unavail_start = f"{date_to_test}T13:30:00+05:30"
    unavail_end = f"{date_to_test}T14:30:00+05:30"
    
    print("Creating Unavailability Events on Google Calendar...")
    for doc in docs:
        if isinstance(doc, dict):
            name = doc.get("name")
            cal_id = doc.get("calendar_id")
            
            # Insert OOO event
            access_token = await ag._get_access_token()
            res = await gcal.insert_event(
                access_token,
                summary="Out of office",
                description="Doctor is on personal leave",
                start_iso=unavail_start,
                end_iso=unavail_end,
                extended_private={},
                calendar_id=cal_id
            )
            if res:
                print(f"Created OOO for {name} on calendar {cal_id}: {res.get('id', 'FAILED')}")
            else:
                print(f"Failed to create OOO for {name}")
            
    doctors_to_test = ["Srinivas Kishore", "Amjad Khan", "Dr Kiranmay"]
    times_inside = ["14:00"] # Inside 13:30 - 14:30 block
    times_outside = ["15:00"]
    
    for doctor in doctors_to_test:
        print(f"\n{'='*50}\nTesting for Doctor: {doctor}\n{'='*50}")
        
        print(f"\n--- Testing INSIDE Unavailability (14:00) ---")
        res_inside = await ag._execute_tool_native("check_availability_of_slots", {
            "date": date_to_test,
            "time": "14:00",
            "doctor_name": doctor
        })
        print(f"Result (Inside): {res_inside}")
        
        print(f"\n--- Testing OUTSIDE Unavailability (15:00) ---")
        res_outside = await ag._execute_tool_native("check_availability_of_slots", {
            "date": date_to_test,
            "time": "15:00",
            "doctor_name": doctor
        })
        print(f"Result (Outside): {res_outside}")

if __name__ == "__main__":
    asyncio.run(main())
