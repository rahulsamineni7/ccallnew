import asyncio
import os
from dotenv import load_dotenv
from supabase import create_client
import uuid
import datetime

load_dotenv()
url = os.environ.get("SUPABASE_URL", "")
key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY", "")
sb = create_client(url, key)

try:
    uid = str(uuid.uuid4())
    res = sb.table('follow_up_leads').insert({
        'user_id': '4c3d4a41-2a1d-400a-8106-c67d3e02ab6c', 
        'agent_id': '176c22ff-0a97-4f6a-9a39-e4887dfc965b',
        'patient_name': 'Test Lead (Delete Me)', 
        'phone': '+123456789',
        'source': 'cal.com',
        'source_uid': uid,
        'reason': 'Appointment',
        'appointment_at': datetime.datetime.now().isoformat(),
        'context_json': {'_calcom_uid': uid},
        'status': 'pending'
    }).execute()
    print('SUCCESS! Inserted test lead!')
except Exception as e:
    print(f'Insert failed: {e}')
