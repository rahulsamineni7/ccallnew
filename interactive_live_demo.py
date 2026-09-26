"""
Interactive Live Demo: Talk/Chat with Ananya (AIG Voice AI + Bahmni EHR)
========================================================================
Run:
  python interactive_live_demo.py
"""

import os
import sys
import json
import time
import asyncio
from dotenv import load_dotenv

sys.path.insert(0, os.path.abspath("."))
load_dotenv(".env", override=True)

from agent_groq import GroqAgent, CEREBRAS_TOOLS
from backend.bahmni_openmrs_client import bahmni_client, is_mock_mode


async def run_interactive_demo():
    print("=" * 80)
    print("    LIVE INTERACTIVE DEMO: AIG HOSPITALS VOICE AI & BAHMNI EHR")
    print("=" * 80)
    print(f"EHR Instance: {bahmni_client.base_url}")
    print(f"Mock Mode:    {is_mock_mode()} (False = 100% Real Live Bahmni OpenMRS EHR)")
    print("Type your message to the agent. Type 'exit' or 'quit' to end.")
    print("-" * 80)

    from groq import AsyncGroq
    groq_key = os.environ.get("GROQ_API_KEY") or os.environ.get("GROQ_API_KEY_1", "")
    client = AsyncGroq(api_key=groq_key)
    model = "openai/gpt-oss-120b"

    agent = GroqAgent.__new__(GroqAgent)
    agent.config = {}
    agent.agent_metadata = {}
    agent.system_instruction = (
        "You are Ananya, the warm Voice AI receptionist for AIG Hospital ENT Department. "
        "Keep your responses concise (1-2 sentences). "
        "For returning patients with a UHID, immediately call bahmni_lookup_patient. "
        "For checking slots, call check_availability_of_slots. "
        "For booking, call book_appointment. "
        "Always give the token number and UHID when confirmed."
    )
    agent._calendar_enabled = False
    agent._suppress_tools_this_turn = False
    agent.phone = "+917569247122"
    agent.db_doctors = []
    agent._intent = "book"
    agent.history = []
    agent._collected = {}
    agent._last_checked_time = "2026-08-25T14:00:00+05:30"
    agent._active_workflow = lambda: "book"
    agent._caller_affirmed = lambda: True
    agent._readback_confirmed = lambda: True
    agent._readback_gate_exhausted = lambda action: False
    agent._readback_index = lambda: 0
    agent._coerce_iso_start_time = lambda s: s if ("T" in str(s) or "-" in str(s)) else "2026-08-25T14:00:00+05:30"

    # Initial greeting
    initial_greeting = "Namaste, AIG Hospital ENT Department. Are you a new patient or visiting us again?"
    print(f"\n[VOICE AI]: {initial_greeting}\n")

    messages = [
        {"role": "system", "content": agent.system_instruction},
        {"role": "assistant", "content": initial_greeting}
    ]

    active_tools = [t for t in CEREBRAS_TOOLS if t["function"]["name"] in [
        "bahmni_lookup_patient", "bahmni_register_patient", "bahmni_get_lab_reports",
        "check_availability_of_slots", "book_appointment", "find_appointment",
        "reschedule_appointment", "cancel_appointment", "update_appointment",
        "add_to_waitlist", "call_transfer", "end_call"
    ]]

    while True:
        try:
            user_input = input("[YOU]: ").strip()
            if not user_input:
                continue
            if user_input.lower() in ("exit", "quit", "q"):
                print("\n[DEMO ENDED] Goodbye!")
                break

            messages.append({"role": "user", "content": user_input})
            agent.history.append({"role": "user", "content": user_input})

            t0 = time.perf_counter()
            resp = await client.chat.completions.create(
                model=model,
                messages=messages,
                tools=active_tools,
                tool_choice="auto"
            )
            elapsed = (time.perf_counter() - t0) * 1000

            msg = resp.choices[0].message
            tool_calls = msg.tool_calls

            if tool_calls:
                # Handle tool execution
                for tc in tool_calls:
                    fn_name = tc.function.name
                    fn_args = json.loads(tc.function.arguments)
                    print(f"\n  [EHR TOOL CALLED]: \033[93m{fn_name}\033[0m with args: {fn_args}")

                    # Execute live native Bahmni tool
                    tool_output = await agent._execute_tool_native(fn_name, fn_args)
                    print(f"  [EHR RESULT]: {tool_output}\n")

                    messages.append(msg)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": str(tool_output)
                    })

                # Follow-up LLM response after tool output
                resp2 = await client.chat.completions.create(
                    model=model,
                    messages=messages
                )
                final_text = resp2.choices[0].message.content or ""
                messages.append({"role": "assistant", "content": final_text})
                agent.history.append({"role": "assistant", "content": final_text})
                print(f"[VOICE AI] ({elapsed:.0f}ms): {final_text}\n")
            else:
                reply_text = msg.content or ""
                messages.append({"role": "assistant", "content": reply_text})
                agent.history.append({"role": "assistant", "content": reply_text})
                print(f"[VOICE AI] ({elapsed:.0f}ms): {reply_text}\n")

        except KeyboardInterrupt:
            print("\n[DEMO ENDED]")
            break
        except Exception as e:
            print(f"\n[ERROR]: {e}\n")


if __name__ == "__main__":
    asyncio.run(run_interactive_demo())
