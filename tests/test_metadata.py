import sys, asyncio, os, json
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2"

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    metadata = r.data.get("metadata", {})
    print("Metadata Unavailability:", json.dumps(metadata.get("unavailability", []), indent=2))
    
    docs = metadata.get("google_sheets_config", {}).get("doctors", [])
    print("Doctors config:")
    for d in docs:
        print(f" - {d.get('name')}: cal_id={d.get('calendar_id')}")

if __name__ == "__main__":
    asyncio.run(main())
