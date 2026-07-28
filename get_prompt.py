import sys, asyncio, os
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb

AGENT_ID = "0ec1158c-dd95-4f6f-abb2-3400363ac5c9"

def main():
    r = sb.table("agents").select("system_prompt").eq("id", AGENT_ID).single().execute()
    prompt = r.data.get("system_prompt")
    with open("current_prompt.txt", "w", encoding="utf-8") as f:
        f.write(prompt)
    print("Prompt saved to current_prompt.txt")

if __name__ == "__main__":
    main()
