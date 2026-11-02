import os
import sys
from dotenv import load_dotenv

load_dotenv('.env')
from supabase import create_client

url = os.environ.get("SUPABASE_URL")
key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
sb = create_client(url, key)

print("=== AGENTS ===")
res = sb.table('agents').select('*').limit(10).execute()
for a in res.data:
    print(f"ID: {a.get('id')}, Name: {a.get('name')}, UserID: {a.get('user_id')}, AgentType: {a.get('agent_type')}")

print("\n=== AGENT PHONE MAPPINGS ===")
m_res = sb.table('agent_phone_mappings').select('*').execute()
for m in m_res.data:
    print(m)
