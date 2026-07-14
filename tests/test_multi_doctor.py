import asyncio
import os
import sys

# Ensure backend imports work
sys.path.insert(0, '/opt/zyphra')

from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')

from agent_groq import GroqAgent
from backend.supabase_client import supabase_adapter

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

async def main():
    # 1. Fetch user credentials
    from backend.supabase_client import supabase as sb
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    user_id = r.data["user_id"]
    user_token = supabase_adapter.get_google_tokens(user_id)
    
    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        user_token=user_token,
        enable_calendar=True,
        agent_metadata=r.data.get("metadata", {})
    )
    

    
    doctors = ["Srinivas Kishore", "Amjad Khan"]
    times_to_test = ["13:00", "14:00", "15:00", "16:00"]
    date_to_test = "2026-07-23"
    
    for doctor in doctors:
        print(f"\n{'='*50}\nTesting for Doctor: {doctor}\n{'='*50}")
        for t in times_to_test:
            print(f"\n--- Testing {t} ---")
            
            # Check availability
            res_avail = await ag._execute_tool_native("check_availability_of_slots", {
                "date": date_to_test,
                "time": t,
                "doctor_name": doctor
            })
            print(f"Availability Scan: {res_avail}")
            
            # If available, try to book it
            if "SLOT_FREE" in res_avail:
                ag.history = [
                    {"role": "assistant", "content": "Are these details correct?"},
                    {"role": "user", "content": "Yes correct"}
                ]
                res_book = await ag._execute_tool_native("book_appointment", {
                    "start_time": f"{date_to_test}T{t}:00+05:30",
                    "customer_name": f"Test {doctor.split()[0]}",
                    "customer_phone": "1234567890",
                    "reason": "Checkup",
                    "doctor_name": doctor
                })
                print(f"Booking: {res_book}")

if __name__ == "__main__":
    asyncio.run(main())
