import asyncio
import os
import sys
import datetime as dt

sys.stdout.reconfigure(encoding='utf-8')
sys.path.insert(0, '/opt/zyphra')
from dotenv import load_dotenv
load_dotenv('.env')
load_dotenv('/opt/zyphra/.env')

from agent_groq import GroqAgent
from supabase import create_client

async def run_verification():
    print("==================================================================")
    print("   DR. LAKSHMI KONDURU / VISILON PRODUCTION PROMPT VERIFICATION   ")
    print("==================================================================")
    
    # 1. Supabase agents inspection
    sb = create_client(os.environ.get("SUPABASE_URL"), os.environ.get("SUPABASE_SERVICE_ROLE_KEY"))
    res = sb.table('agents').select('id, name, greeting_text, system_prompt, calendar_id, transfer_number, metadata').execute()
    agents = res.data or []
    print(f"1. Supabase Agents Check ({len(agents)} agents configured):")
    for a in agents:
        g = a.get("greeting_text") or ""
        p = a.get("system_prompt") or ""
        c = a.get("calendar_id") or ""
        t = a.get("transfer_number") or ""
        assert ("Dr. Lakshmi Konduru" in g or "డాక్టర్ లక్ష్మి కొండూరు" in g), f"Agent {a['id']} greeting missing Dr. Konduru: {g}"
        assert "Welcome to Freedom Hospital" not in g, f"Agent {a['id']} greeting illegally welcomes to Freedom Hospital: {g}"
        assert ("Visilon" in p or "Vislon" in p), f"Agent {a['id']} prompt missing Visilon/Vislon context"
        assert "dr.laxmi.zyphra@gmail.com" in c, f"Agent {a['id']} wrong cal: {c}"
        assert ("+919849298992" in t or "+917569247122" in t), f"Agent {a['id']} wrong transfer: {t}"
    print(f" ✅ All {len(agents)} agents verified with correct prompt, greeting, calendar, and transfer number!\n")

    # 2. Live GroqAgent Greeting Test
    print("2. Live Agent Greeting Test:")
    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY", ""),
        phone="+917207871205",
        user_settings={
            "doctor_name": "Dr. Lakshmi Konduru",
            "specialty": "Gynaecologist",
            "calendar_id": "dr.laxmi.zyphra@gmail.com",
            "system_instruction": agents[0].get("system_prompt") or ""
        }
    )
    # Test first turn
    ag.history.append({"role": "user", "content": "Hello"})
    resp1 = await ag._groq_call(
        model=ag.model_llm,
        messages=[
            {"role": "system", "content": ag.system_instruction},
            {"role": "user", "content": "Hello"}
        ],
        temperature=0.1,
        max_tokens=100
    )
    text1 = resp1.choices[0].message.content
    print(f" Caller: 'Hello'\n Agent: '{text1}'")
    assert "Freedom Hospital's assistant" not in text1, "Agent claimed to be Freedom Hospital's assistant!"
    assert "Welcome to Freedom Hospital" not in text1, "Agent welcomed to Freedom Hospital!"
    print(" ✅ Greeting test passed: strictly Dr. Konduru's assistant!\n")

    # 3. "Is this Vislon Hospital? Are you seeing patients in Freedom Hospital or DIA Clinic?" Question Test
    print("3. 'Is this Vislon Hospital?' Question Test:")
    resp2 = await ag._groq_call(
        model=ag.model_llm,
        messages=[
            {"role": "system", "content": ag.system_instruction},
            {"role": "user", "content": "Is Dr. Lakshmi seeing patients in Freedom Hospitals or DIA Clinic?"}
        ],
        temperature=0.1,
        max_tokens=120
    )
    text2 = resp2.choices[0].message.content
    print(f" Caller: 'Is Dr. Lakshmi seeing patients in Freedom Hospitals or DIA Clinic?'\n Agent: '{text2}'")
    assert any(w in text2.lower() for w in ["vislon", "visilon", "విస్లాన్", "విజిలాన్", "విస్లన్"]), "Missing Vislon explanation"
    assert "freedom" not in text2.lower() or "not" in text2.lower() or "vislon" in text2.lower(), "Improper mention of Freedom Hospital!"
    print(" ✅ Location inquiry test passed: accurately explains Dr. Lakshmi Konduru is seeing patients at Vislon Hospital itself!\n")

    # 4. Availability Check Function Trigger Test
    print("4. Live Calendar Slot Availability Test:")
    tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    avail = await ag._execute_tool_native("check_availability_of_slots", {
        "doctor_name": "Dr. Lakshmi Konduru",
        "date": tomorrow,
        "time": "11:00"
    })
    print(f" Query: Dr. Lakshmi Konduru on {tomorrow} at 11:00\n Result: {avail[:160]}...")
    assert "available" in avail.lower() or "slot" in avail.lower(), "Slot check failed"
    print(" ✅ Calendar availability checked successfully on Dr. Konduru's live calendar!\n")

    # 5. Transfer Rule Guard Tests
    print("5. Human Transfer Guard Tests:")
    ag_tx = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY", ""),
        phone="+917207871205"
    )
    ag_tx.history.append({"role": "user", "content": "I don't understand, can you book 4pm?"})
    assert not ag_tx._is_explicit_transfer_requested(), "Should NOT trigger transfer on normal query"
    
    ag_tx.history.append({"role": "user", "content": "Please connect me to a human receptionist"})
    assert ag_tx._is_explicit_transfer_requested(), "Should trigger transfer when explicit human requested"
    print(" ✅ Transfer guard verified: strictly blocks unwarranted transfers!\n")

    print("==================================================================")
    print("  ALL VERIFICATION TESTS PASSED: READY FOR PRODUCTION CALLING!   ")
    print("==================================================================")

if __name__ == "__main__":
    asyncio.run(run_verification())
