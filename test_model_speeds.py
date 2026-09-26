import os, time
from dotenv import load_dotenv
from groq import Groq

load_dotenv('/opt/zyphra/.env')
client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

models = [
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-20b"
]

prompt = "నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి క్లినిక్ గురించి తెలుసుకోవాలి అనుకుంటున్నాను. మీరు వివరాలు చెప్పగలరా?"

for m in models:
    try:
        t0 = time.time()
        ttft = None
        tok_count = 0
        resp = client.chat.completions.create(
            model=m,
            messages=[{"role": "user", "content": prompt}],
            stream=True,
            max_tokens=60
        )
        for chunk in resp:
            content = chunk.choices[0].delta.content or ""
            if content and ttft is None:
                ttft = time.time() - t0
            tok_count += len(content.split())
        tot = time.time() - t0
        print(f"Model: {m} | TTFT: {ttft*1000:.1f}ms | Words: {tok_count} | Total: {tot*1000:.1f}ms | Rate: {tok_count/tot:.1f} words/s")
    except Exception as e:
        print(f"Model: {m} | ERROR: {e}")
