import sys, asyncio, time, os
sys.path.insert(0, '/opt/zyphra')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv
load_dotenv('/opt/zyphra/.env')
load_dotenv('.env')

from agent_groq import GroqAgent
from backend.supabase_client import supabase as sb

AGENT_ID = "4456be72-0350-4005-a0d1-02f71f9b89a2" # AIG inbound/outbound

SCENARIOS = [
    # ── ENGLISH SCENARIOS ────────────────────────────────────────────────────
    {
        "name": "EN-1: Happy Path Booking (Dr. Srinivas)",
        "lang": "en",
        "turns": [
            "I want to book an appointment with Dr. Srinivas",
            "new patient",
            "Wednesday",
            "yes correct",
            "3 PM",
            "Rahul Kumar",
            "yes correct",
            "no thanks"
        ]
    },
    {
        "name": "EN-2: Walk-in Redirect to Booking",
        "lang": "en",
        "turns": [
            "I want to book an appointment with Dr. Amjad Khan",
            "okay then book with Dr. Srinivas instead",
            "new patient",
            "Wednesday",
            "yes",
            "4 PM",
            "John Doe",
            "yes correct",
            "no thanks"
        ]
    },
    {
        "name": "EN-3: Follow-up patient (Broad window)",
        "lang": "en",
        "turns": [
            "I want to book with Dr. Srinivas",
            "follow-up patient",
            "Wednesday",
            "no thanks"
        ]
    },
    # ── TELUGU SCENARIOS ────────────────────────────────────────────────────
    {
        "name": "TE-1: Happy Path Booking (Dr. Srinivas)",
        "lang": "te",
        "turns": [
            "నాకు డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ కావాలి",
            "కొత్త పేషెంట్",
            "గురువారం",
            "అవును సరే",
            "మూడు గంటలకి",
            "సురేష్ కుమార్",
            "అవును కరెక్ట్",
            "లేదు ధన్యవాదాలు"
        ]
    },
    {
        "name": "TE-2: Walk-in Redirect to Booking",
        "lang": "te",
        "turns": [
            "నేను డాక్టర్ కిరణ్మయిని కలవాలి, బుకింగ్ చేయండి",
            "సరే అయితే డాక్టర్ శ్రీనివాస్ తో బుక్ చేయండి",
            "కొత్త పేషెంట్",
            "గురువారం",
            "అవును",
            "నాలుగు గంటలకి",
            "రమేష్ బాబు",
            "అవును సరే",
            "లేదు ధన్యవాదాలు"
        ]
    },
    {
        "name": "TE-3: Follow-up patient (Broad window)",
        "lang": "te",
        "turns": [
            "నాకు డాక్టర్ శ్రీనివాస్ గారితో అపాయింట్‌మెంట్ కావాలి",
            "ఫాలో అప్ పేషెంట్",
            "గురువారం",
            "లేదు ధన్యవాదాలు"
        ]
    },
    # ── HINDI SCENARIOS ─────────────────────────────────────────────────────
    {
        "name": "HI-1: Happy Path Booking (Dr. Srinivas)",
        "lang": "hi",
        "turns": [
            "मुझे डॉक्टर श्रीनिवास किशोर के साथ अपॉइंटमेंट चाहिए",
            "नया मरीज",
            "शुक्रवार",
            "हाँ सही है",
            "तीन बजे",
            "अमित शर्मा",
            "हाँ सही है",
            "नहीं धन्यवाद"
        ]
    },
    {
        "name": "HI-2: Walk-in Redirect to Booking",
        "lang": "hi",
        "turns": [
            "मुझे डॉक्टर चंद्र शेखर के साथ बुक करना है",
            "ठीक है तो डॉक्टर श्रीनिवास के साथ बुक कर दीजिए",
            "नया मरीज",
            "शुक्रवार",
            "हाँ",
            "दो बजे",
            "सुनील वर्मा",
            "हाँ सही है",
            "नहीं धन्यवाद"
        ]
    },
    {
        "name": "HI-3: Follow-up patient (Broad window)",
        "lang": "hi",
        "turns": [
            "मुझे डॉक्टर श्रीनिवास से मिलना है",
            "फ़ॉलो अप मरीज",
            "शुक्रवार",
            "नहीं धन्यवाद"
        ]
    },
    # ── TAMIL SCENARIOS ─────────────────────────────────────────────────────
    {
        "name": "TA-1: Happy Path Booking (Dr. Srinivas)",
        "lang": "ta",
        "turns": [
            "எனக்கு டாக்டர் ஸ்ரீனிவாஸ் கிஷோருடன் அப்பாயிண்ட்மெண்ட் வேண்டும்",
            "புதிய நோயாளி",
            "சனிக்கிழமை",
            "ஆம் சரி",
            "மூன்று மணி",
            "கார்த்திக் ராஜா",
            "ஆம் சரி",
            "இல்லை நன்றி"
        ]
    },
    {
        "name": "TA-2: Walk-in Redirect to Booking",
        "lang": "ta",
        "turns": [
            "எனக்கு டாக்டர் அம்ஜத் கானுடன் அப்பாயிண்ட்மெண்ட் வேண்டும்",
            "சரி அப்போ டாக்டர் ஸ்ரீனிவாஸுடன் புக் செய்யுங்கள்",
            "புதிய நோயாளி",
            "சனிக்கிழமை",
            "ஆம்",
            "இரண்டு மணி",
            "விஜய் குமார்",
            "ஆம் சரி",
            "இல்லை நன்றி"
        ]
    },
    {
        "name": "TA-3: Follow-up patient (Broad window)",
        "lang": "ta",
        "turns": [
            "எனக்கு டாக்டர் ஸ்ரீனிவாஸ் கிஷோருடன் அப்பாயிண்ட்மெண்ட் வேண்டும்",
            "ஃபாலோ அப் நோயாளி",
            "சனிக்கிழமை",
            "இல்லை நன்றி"
        ]
    }
]

async def run_scenario(ag, name, lang, turns):
    print(f"\n======================================================================")
    print(f" RUNNING SCENARIO: {name} (Language: {lang.upper()})")
    print(f"======================================================================")
    
    # Initialize history
    ag.history = []
    ag._detected_lang = lang
    ag._lang_locked = True
    
    # Setup contract
    static_sys = ag.OUTPUT_CONTRACT + ag.system_instruction
    import datetime as dt
    ist = dt.datetime.utcnow() + dt.timedelta(hours=5, minutes=30)
    upcoming = [
        f"{('Today' if i==0 else 'Tomorrow' if i==1 else (ist+dt.timedelta(days=i)).strftime('%A'))}={(ist+dt.timedelta(days=i)).strftime('%A %B %d')}"
        for i in range(7)
    ]
    dyn_ctx = f"[TODAY]: {ist.strftime('%A %Y-%m-%d')} IST.\n[UPCOMING DAYS]: {', '.join(upcoming)}"
    
    ag.history.append({"role": "system", "content": static_sys})
    ag.history.append({"role": "system", "content": dyn_ctx})
    
    booking_success = False
    end_call_success = False
    
    for turn_idx, user_text in enumerate(turns, 1):
        print(f" Turn {turn_idx}: User > {user_text}")
        agent_reply_parts = []
        try:
            async for data, audio in ag.process_text_stream(user_text):
                if isinstance(data, dict):
                    if data.get("agent"):
                        agent_reply_parts.append(data["agent"])
                    if data.get("action") == "hangup":
                        end_call_success = True
        except Exception as e:
            print(f"   [ERROR] Turn {turn_idx} failed: {e}")
            break
            
        reply = " ".join(agent_reply_parts).strip()
        print(f"         Agent > {reply}")
        
        # Check if booking succeeded
        for h in ag.history[-3:]:
            if isinstance(h, dict) and h.get("role") == "tool" and "Booking SUCCESSFUL" in str(h.get("content","")):
                booking_success = True
                
        if end_call_success:
            print(f" [End Call action triggered]")
            break
            
    print(f"\n---> Result for {name}:")
    print(f"     Booking Triggered/Successful: {booking_success}")
    print(f"     End Call Triggered: {end_call_success}")
    
    # Check assertions based on scenario type
    passed = False
    if "Follow-up" in name:
        # Follow-up should not trigger book_appointment tool
        passed = not booking_success
    else:
        # Booking paths must trigger book_appointment tool
        passed = booking_success
        
    print(f"     STATUS: {'[PASSED]' if passed else '[FAILED]'}")
    return passed

async def main():
    # Load agent configuration
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent_data = r.data
    user_id = agent_data.get("user_id")
    
    # Get dynamic user token
    from backend.supabase_client import supabase_adapter
    user_token = supabase_adapter.get_google_tokens(user_id)
    
    user_settings = {
        "system_instruction": agent_data.get("system_prompt", ""),
        "voice_id": agent_data.get("voice_id"),
        "enable_calendar": True,
        "supported_languages": ["en", "te", "hi", "ta"],
    }
    
    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings=user_settings,
        automation_rules=[],
        user_token=user_token,
        output_sample_rate=24000,
        agent_metadata=agent_data
    )
    
    # Load dynamically registered doctors
    ag.db_doctors = ag.db.get_doctors_for_agent(AGENT_ID)
    
    passed_count = 0
    total_count = len(SCENARIOS)
    
    for sc in SCENARIOS:
        passed = await run_scenario(ag, sc["name"], sc["lang"], sc["turns"])
        if passed:
            passed_count += 1
        # Pause slightly between runs to avoid rate-limiting
        await asyncio.sleep(2)
        
    print(f"\n======================================================================")
    print(f" OVERALL TEST RUN RESULT: {passed_count}/{total_count} SCENARIOS PASSED")
    print(f"======================================================================")

if __name__ == "__main__":
    # Reconfigure stdout to use UTF-8 to prevent unicode encoding errors on Windows
    sys.stdout.reconfigure(encoding='utf-8')
    asyncio.run(main())
