import sys, asyncio, os, json
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb

def check():
    r = sb.table("agents").select("id, name, metadata").execute()
    for row in r.data:
        print(f"Agent {row['id']} ({row['name']}):")
        meta = row.get("metadata", {})
        has_docs = "google_sheets_config" in meta
        print(f"  Has google_sheets_config: {has_docs}")
        if has_docs:
            print("  Doctors:", [d.get("name") for d in meta["google_sheets_config"].get("doctors", [])])
        print()

if __name__ == "__main__":
    check()
