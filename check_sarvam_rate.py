import os, io, wave, base64, httpx
from dotenv import load_dotenv

load_dotenv('/opt/zyphra/.env')
key = os.environ.get('SARVAM_API_KEY')
headers = {'api-subscription-key': key, 'Content-Type': 'application/json'}
payload = {
    'inputs': ['నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి AI అసిస్టెంట్‌ని. మీకు ఎలా సహాయపడగలను?'],
    'target_language_code': 'te-IN',
    'speaker': 'priya',
    'speech_sample_rate': 8000,
    'model': 'bulbul:v3'
}
r = httpx.post('https://api.sarvam.ai/text-to-speech', headers=headers, json=payload, timeout=10)
data = r.json()
raw = base64.b64decode(data['audios'][0])
if raw.startswith(b'RIFF'):
    wf = wave.open(io.BytesIO(raw), 'rb')
    print('RATE:', wf.getframerate(), 'CH:', wf.getnchannels(), 'SAMPWIDTH:', wf.getsampwidth(), 'FRAMES:', wf.getnframes(), 'DUR:', wf.getnframes()/wf.getframerate())
else:
    print('RAW LEN:', len(raw))
