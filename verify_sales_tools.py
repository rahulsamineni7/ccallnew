import json
from backend.supabase_client import supabase

r = supabase.table('agents').select('id,name,metadata,system_prompt').eq('id','6de03da6-8e6b-4d76-ad15-8f3b5aa4e254').execute()
a = r.data[0]
tools = a.get('metadata',{}).get('custom_tools',[])
name = a.get('name')
print(f"Agent: {name} | Custom tools count: {len(tools)}")
for t in tools:
    params = list((t.get('parameters',{}).get('properties',{}) or {}).keys())
    method = t.get('api',{}).get('method','?')
    print(f"  - {t['name']} ({method}) | params: {params}")

prompt = a.get('system_prompt','')
print(f"\nSystem prompt length: {len(prompt)} chars")
print(f"Contains TRIGGER keyword: {'TRIGGER' in prompt}")
print(f"Contains confirm_order: {'confirm_order' in prompt}")
print(f"Contains cancel_order: {'cancel_order' in prompt}")
print(f"Contains reschedule_delivery: {'reschedule_delivery' in prompt}")
print(f"Contains flag_for_review: {'flag_for_review' in prompt}")
print(f"Contains log_call_outcome: {'log_call_outcome' in prompt}")
