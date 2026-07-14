import sys, asyncio, os
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb
from agent_groq import GroqAgent

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    ag = GroqAgent(api_key="123", phone="123", user_settings={}, agent_metadata=r.data.get("metadata", {}))

    print("For 'Amjad Khan':", ag._get_calendar_id("Amjad Khan"))
    print("For 'Dr. Amjad Khan':", ag._get_calendar_id("Dr. Amjad Khan"))

if __name__ == "__main__":
    asyncio.run(main())
