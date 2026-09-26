import asyncio
import os
import sys

# Add /opt/zyphra to path
sys.path.insert(0, "/opt/zyphra")

from agent_groq import GroqAgent

async def test_booking_turn():
    agent = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings={"opd_start_hour": 13, "opd_end_hour": 16, "opd_end_min": 30}
    )
    agent._detected_lang = "te"
    agent._lang_locked = True
    
    print("--- Turn 1: Caller asks for Dr. Srinivas Kishore tomorrow ---")
    async for d, a in agent._generate_response("నాకు రేపు డాక్టర్ శ్రీనివాస్ కిషోర్ గారితో అపాయింట్‌మెంట్ కావాలి"):
        if isinstance(d, dict) and d.get("agent"):
            print("Agent (Turn 1):", d["agent"])
            
    print("\n--- Turn 2: Caller selects 3 PM ---")
    async for d, a in agent._generate_response("3 PM అన్నాను అండి."):
        if isinstance(d, dict) and d.get("agent"):
            print("Agent (Turn 2):", d["agent"])
            
    print("\n--- Turn 3: Caller gives their name ---")
    async for d, a in agent._generate_response("నా పేరు రాహుల్."):
        if isinstance(d, dict) and d.get("agent"):
            print("Agent (Turn 3):", d["agent"])

if __name__ == "__main__":
    asyncio.run(test_booking_turn())
