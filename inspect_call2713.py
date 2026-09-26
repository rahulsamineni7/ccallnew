import os, io, wave, httpx, numpy as np
from dotenv import load_dotenv
from groq import Groq

load_dotenv('/opt/zyphra/.env')
client = Groq(api_key=os.environ.get("GROQ_API_KEY"))

wf = wave.open('/tmp/call2713_real.wav', 'rb')
rate = wf.getframerate()
nframes = wf.getnframes()
frames = wf.readframes(nframes)

def transcribe_chunk(pcm_bytes):
    bio = io.BytesIO()
    with wave.open(bio, 'wb') as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(8000)
        f.writeframes(pcm_bytes)
    bio.seek(0)
    bio.name = "audio.wav"
    try:
        res = client.audio.transcriptions.create(
            file=bio,
            model="whisper-large-v3-turbo",
            language="te"
        )
        return res.text
    except Exception as e:
        return str(e)

print('0-3s:', transcribe_chunk(frames[:3 * 8000 * 2]))
print('3-6s:', transcribe_chunk(frames[3 * 8000 * 2 : 6 * 8000 * 2]))
print('6-10s:', transcribe_chunk(frames[6 * 8000 * 2 : 10 * 8000 * 2]))
