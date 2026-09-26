
import os
from dotenv import load_dotenv
load_dotenv("/opt/zyphra/.env")
from agent_groq import GroqAgent

agent = GroqAgent(api_key=os.environ.get("GROQ_API_KEY"), enable_calendar=True)
print("SUCCESS: GroqAgent initialized")
print("Active client type:", type(agent.client))
print("Groq model ID:", agent._groq_model_id)
print("Is GPT-OSS:", agent._is_gptoss)
print("Use Sarvam LLM:", getattr(agent, "_use_sarvam_llm", False))
