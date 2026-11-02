import os
import sys
from dotenv import load_dotenv

load_dotenv('.env')
from supabase import create_client

url = os.environ.get("SUPABASE_URL")
key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
if not url or not key:
    print("Supabase credentials missing!")
    sys.exit(1)

sb = create_client(url, key)

dr_lakshmi_agent_id = "28ee2d31-1cb3-4c56-aec5-dfba573b51bb"

# 1. Update mappings for 8065491422 to point to Dr. Lakshmi agent
numbers_422 = ["+918065491422", "918065491422", "08065491422", "8065491422"]
for num in numbers_422:
    is_def = (num == "+918065491422")
    res = sb.table("agent_phone_mappings").select("id").eq("phone_number", num).execute()
    if res.data:
        row_id = res.data[0]["id"]
        sb.table("agent_phone_mappings").update({
            "agent_id": dr_lakshmi_agent_id,
            "is_default": is_def
        }).eq("id", row_id).execute()
        print(f"Updated existing mapping {num} (id={row_id}) -> Dr. Lakshmi (default={is_def})")
    else:
        sb.table("agent_phone_mappings").insert({
            "agent_id": dr_lakshmi_agent_id,
            "phone_number": num,
            "is_default": is_def
        }).execute()
        print(f"Inserted new mapping {num} -> Dr. Lakshmi (default={is_def})")

# 2. Set is_default=False for old 8065481676 numbers
numbers_676 = ["+918065481676", "918065481676", "08065481676", "8065481676"]
for num in numbers_676:
    res = sb.table("agent_phone_mappings").select("id").eq("phone_number", num).execute()
    if res.data:
        for r in res.data:
            sb.table("agent_phone_mappings").update({"is_default": False}).eq("id", r["id"]).execute()
            print(f"Set is_default=False for {num} (id={r['id']})")

print("\n=== VERIFYING DR LAKSHMI MAPPINGS ===")
lakshmi_maps = sb.table("agent_phone_mappings").select("*, agents(id, name)").eq("agent_id", dr_lakshmi_agent_id).execute()
for m in lakshmi_maps.data:
    print(f"Phone: {m.get('phone_number')}, Default: {m.get('is_default')}, Agent: {m.get('agents', {}).get('name')}")

print("\n=== VERIFYING 8065491422 LOOKUP ===")
verify_res = sb.table("agent_phone_mappings").select("*, agents(id, name)").ilike("phone_number", "%8065491422%").execute()
for m in verify_res.data:
    print(f"Phone: {m.get('phone_number')}, Agent ID: {m.get('agent_id')}, Agent Name: {m.get('agents', {}).get('name')}")

print("\nSUCCESS: Number +918065491422 successfully switched to Dr. Lakshmi Konduru!")
