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

# Read prompt
prompt_path = os.path.join(os.path.dirname(__file__), "finedent_nanakramguda_prompt.md")
with open(prompt_path, "r", encoding="utf-8") as f:
    prompt_content = f.read()

greeting = "నమస్కారం! ఫైన్‌డెంట్ డెంటల్ క్లినిక్స్ నానక్‌రామ్‌గూడకు స్వాగతం. నేను అనన్య, క్లినిక్ యొక్క AI అసిస్టెంట్‌ని. ఈ రోజు మీకు ఎలా సహాయపడగలను? మెరుగైన సేవల కొరకు ఈ కాల్ రికార్డ్ చేయబడవచ్చు."

rahul_user_id = "655b1b48-66b6-4455-9a92-3fcac8c377eb" # rahulsamineni1234@gmail.com
vineel_user_id = "d2c59666-24b4-400a-9e6e-c01880695e75"
vineel_calendar_id = "vineelrenigunta8143@gmail.com"

# Fetch Vineel's Google Refresh Token from user_profiles
p_res = sb.table("user_profiles").select("google_refresh_token").eq("user_id", vineel_user_id).execute()
vineel_refresh_token = p_res.data[0]["google_refresh_token"] if p_res.data else None
print(f"Vineel's Google Refresh Token available: {bool(vineel_refresh_token)}")

metadata = {
    "business_name": "Finedent Dental Clinics",
    "clinic_name": "Finedent Dental Clinics",
    "doctor_name": "Dr. Ashwin Deshpande",
    "calendar_id": vineel_calendar_id,
    "branch": "Nanakramguda",
    "city": "Hyderabad",
    "address": "3rd Floor, Rajpurohit Towers, Nanakramguda Circle, above Pure O Natural, Hyderabad 500008",
    "transfer_number": "+917660000225",
    "default_language": "te",
    "language": "te",
    "voice_id": "kavitha_te_conversation",
    "supported_languages": ["te", "en", "hi", "ta", "kn"],
    "opd_hours_label": "Mon-Sat: 10:00 AM - 9:00 PM, Sun: 10:00 AM - 6:00 PM",
    "consultation_fee": 500,
    "doctors": [
        {
            "name": "Dr. Ashwin Deshpande",
            "role": "Orthodontist",
            "experience": "16 years",
            "calendar_id": vineel_calendar_id,
            "specialties": ["braces", "Invisalign", "aligners", "retainers", "implants"]
        },
        {
            "name": "Dr. Venugopal Rao Nadella",
            "role": "Prosthodontist & Implantologist",
            "experience": "26 years",
            "calendar_id": vineel_calendar_id,
            "specialties": ["dental implants", "dentures", "crowns & bridges", "cosmetic dentistry", "veneers"]
        },
        {
            "name": "Dr. Vamsi Deepak B",
            "role": "General Dentist & Dental Surgeon",
            "experience": "10 years",
            "calendar_id": vineel_calendar_id,
            "specialties": ["general dentistry", "root canal", "extractions", "fillings", "pediatric dentistry"]
        }
    ],
    "google_sheets_config": {
        "doctors": [
            {
                "name": "Dr. Ashwin Deshpande",
                "doctor_name": "Dr. Ashwin Deshpande",
                "aliases": ["ashwin", "dr ashwin", "ashwin deshpande", "dr ashwin deshpande", "orthodontist", "braces specialist"],
                "calendar_id": vineel_calendar_id
            },
            {
                "name": "Dr. Venugopal Rao Nadella",
                "doctor_name": "Dr. Venugopal Rao Nadella",
                "aliases": ["venugopal", "dr venugopal", "dr venugopal rao", "dr venugopal rao nadella", "prosthodontist", "implantologist"],
                "calendar_id": vineel_calendar_id
            },
            {
                "name": "Dr. Vamsi Deepak B",
                "doctor_name": "Dr. Vamsi Deepak B",
                "aliases": ["vamsi", "dr vamsi", "dr vamsi deepak", "vamsi deepak", "general dentist", "dentist"],
                "calendar_id": vineel_calendar_id
            }
        ]
    },
    "branches": {
        "nanakramguda": "+917660000225",
        "madhapur": "+917660000223",
        "kukatpally": "+917660000224",
        "nallagandla": "+917660000226"
    }
}

agent_data = {
    "user_id": rahul_user_id,
    "name": "Finedent Dental Clinics - Nanakramguda",
    "agent_type": "both",
    "system_prompt": prompt_content,
    "greeting_text": greeting,
    "voice_id": "kavitha_te_conversation",
    "transfer_enabled": True,
    "transfer_number": "+917660000225",
    "dtmf_enabled": False,
    "dtmf_greeting": "",
    "enable_calendar": True,
    "calendar_id": vineel_calendar_id,
    "google_refresh_token": vineel_refresh_token,
    "supported_languages": ["te", "en", "hi", "ta", "kn"],
    "enabled": True,
    "metadata": metadata
}

# Check if agent already exists
res = sb.table("agents").select("id, system_prompt, greeting_text").eq("name", "Finedent Dental Clinics - Nanakramguda").execute()
if res.data and len(res.data) > 0:
    agent_id = res.data[0]["id"]
    existing_row = res.data[0]
    # Preserve prompt and greeting if already configured in dashboard
    update_payload = dict(agent_data)
    if existing_row.get("system_prompt"):
        del update_payload["system_prompt"]
    if existing_row.get("greeting_text"):
        del update_payload["greeting_text"]
    sb.table("agents").update(update_payload).eq("id", agent_id).execute()
    print(f"Updated existing Finedent agent {agent_id} (preserved dashboard prompt: {bool(existing_row.get('system_prompt'))})")
else:
    insert_res = sb.table("agents").insert(agent_data).execute()
    agent_id = insert_res.data[0]["id"]
    print(f"Created new Finedent agent: {agent_id}")

# Phone numbers to map to this agent
phone_numbers = ["+918065491422", "918065491422", "08065491422", "8065491422"]

for num in phone_numbers:
    m_check = sb.table("agent_phone_mappings").select("id, agent_id").eq("phone_number", num).execute()
    if m_check.data and len(m_check.data) > 0:
        row_id = m_check.data[0]["id"]
        sb.table("agent_phone_mappings").update({"agent_id": agent_id}).eq("id", row_id).execute()
        print(f"Updated mapping for {num} -> agent {agent_id}")
    else:
        sb.table("agent_phone_mappings").insert({
            "agent_id": agent_id,
            "phone_number": num,
            "is_default": False
        }).execute()
        print(f"Inserted new mapping for {num} -> agent {agent_id}")

print("\nAll mappings for 8065491422:")
verify_res = sb.table("agent_phone_mappings").select("*, agents(id, name)").ilike("phone_number", "%8065491422%").execute()
for row in verify_res.data:
    print(" ", row)

print("\nSUCCESS: Finedent Dental Clinics agent configured and linked to +918065491422!")
