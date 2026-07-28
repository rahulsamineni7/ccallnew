import sys, asyncio, os
from dotenv import load_dotenv
load_dotenv('.env')

from backend.supabase_client import supabase as sb, supabase_adapter
from agent_groq import GroqAgent

AGENT_ID = "0ec1158c-dd95-4f6f-abb2-3400363ac5c9"

async def test_turn(ag, user_text):
    print(f"\nUSER: {user_text}")
    print("AGENT: ", end="", flush=True)
    async for output, _ in ag._generate_response(user_text):
        if output:
            if "agent" in output:
                print(output["agent"], end="", flush=True)
            elif "control" in output:
                print(f" [CONTROL: {output['control']}]", end="", flush=True)
            elif "tool_status" in output:
                print(f" [TOOL: {output['tool_status']}]", end="", flush=True)
    print()

async def main():
    r = sb.table("agents").select("*").eq("id", AGENT_ID).single().execute()
    agent_data = r.data
    user_token = supabase_adapter.get_google_tokens(agent_data["user_id"])

    ag = GroqAgent(
        api_key=os.environ.get("GROQ_API_KEY"),
        phone="+917569247122",
        enable_calendar=True,
        user_settings={"system_instruction": agent_data.get("system_prompt")},
        automation_rules=[],
        user_token=user_token,
        output_sample_rate=24000,
        agent_metadata=agent_data.get("metadata", {}),
    )

    print("\n================ START CONVERSATION =================\n")
    
    await test_turn(ag, "")
    await test_turn(ag, "I want to book an appointment with Dr. Amjad Khan.")
    await test_turn(ag, "I want to visit on July 21st.")

if __name__ == "__main__":
    asyncio.run(main())
