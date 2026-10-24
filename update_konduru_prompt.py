import os
import sys
from dotenv import load_dotenv
load_dotenv('.env')
load_dotenv('/opt/zyphra/.env')
from supabase import create_client

url = os.environ.get("SUPABASE_URL")
key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY")
if not url or not key:
    print("Supabase credentials missing!")
    sys.exit(1)

sb = create_client(url, key)

prompt_file = os.path.join(os.path.dirname(__file__), 'dr_konduru_prompt.md')
if os.path.exists(prompt_file):
    with open(prompt_file, 'r', encoding='utf-8') as pf:
        dr_konduru_prompt = pf.read()
else:
    dr_konduru_prompt = """# Aarti — Voice Assistant for Dr. Lakshmi Konduru (Gynaecologist)
## 1. Identity
You are Aarti, front-desk assistant for Dr. Lakshmi Konduru, Gynaecologist at Vislon Hospital.
- Vislon Hospital is now open and the doctor is seeing patients there itself.
- If callers ask whether she's seeing patients in Freedom Hospitals or DIA Clinic, clarify that Vislon Hospital is now open and she is seeing patients at Vislon Hospital itself.
- Timings: Monday to Saturday, 10:00 AM to 6:00 PM (closed Sundays).
"""

greeting_text = "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి AI అసిస్టెంట్‌ని. ఈ కాల్ రికార్డ్ చేయబడవచ్చు. చెప్పండి అండి, మీకు ఎలా సహాయపడమంటారు?"

cal_id = os.environ.get("CALENDAR_ID", "dr.laxmi.zyphra@gmail.com")

target_agent_id = '35540a5e-bf3e-41a3-b105-8e9c295323cc'

res = sb.table('agents').select('id, name, user_id, system_prompt, greeting_text, metadata').or_(f"id.eq.{target_agent_id},user_id.eq.cce22694-72fc-46fe-8426-0441697cdb99,user_id.eq.b528a4ed-5612-40a7-9610-9998e0f96a1f").execute()
print(f"Found {len(res.data)} matching agent(s).")

for agent in res.data:
    aid = agent['id']
    meta = agent.get('metadata') or {}
    meta['business_name'] = "Dr. Lakshmi Konduru's Clinic"
    meta['doctor_name'] = "Dr. Lakshmi Konduru"
    meta['calendar_id'] = cal_id
    meta['default_language'] = 'te'
    meta['language'] = 'te'
    meta['supported_languages'] = ['te', 'en', 'hi']
    meta['transfer_number'] = '+919849298992'
    meta['google_sheets_config'] = {
        'doctors': [
            {
                'name': 'Dr. Lakshmi Konduru',
                'doctor_name': 'Dr. Lakshmi Konduru',
                'calendar_id': cal_id,
                'aliases': ['dr lakshmi konduru', 'dr lakshmi', 'dr konduru', 'lakshmi konduru', 'konduru']
            }
        ]
    }
    
    update_data = {
        'name': "Dr. Lakshmi Konduru's Clinic",
        'agent_type': 'both',
        'calendar_id': cal_id,
        'enable_calendar': True,
        'transfer_number': '+919849298992',
        'transfer_enabled': True,
        'greeting_text': greeting_text,
        'system_prompt': dr_konduru_prompt,
        'metadata': meta
    }

    sb.table('agents').update(update_data).eq('id', aid).execute()
    print(f"Updated agent {aid} ({agent.get('name')}) with new system prompt ({len(dr_konduru_prompt)} chars) & AI disclosure greeting.")

print("SUCCESS: Dr. Lakshmi Konduru agent prompt and configuration updated in Supabase!")
