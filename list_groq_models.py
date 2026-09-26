import os
from dotenv import load_dotenv
from groq import Groq

load_dotenv("/opt/zyphra/.env", override=True)
client = Groq(api_key=os.environ.get("GROQ_API_KEY"))
for m in client.models.list().data:
    print(m.id)
