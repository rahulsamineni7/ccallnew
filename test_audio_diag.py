import asyncio
import sys
import os
import json
import base64
import websockets
import wave
import numpy as np

sys.path.insert(0, '/opt/zyphra')
from sarvam_tts import SarvamTTS, _lin2ulaw, sarvam_key

# Let's test different configurations of Sarvam TTS
text = 'అవునండి, నేను డాక్టర్ లక్ష్మి కొండూరు గారికి అపాయింట్‌మెంట్ బుక్ చేయగలను. మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?'
key = sarvam_key()

async def fetch(name, codec, rate, pace, prep):
    url = 'wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v3'
    async with websockets.connect(url, additional_headers={'Api-Subscription-Key': key}) as ws:
        cfg = {
            'type': 'config',
            'data': {
                'model': 'bulbul:v3',
                'target_language_code': 'te-IN',
                'speaker': 'shreya',
                'speech_sample_rate': rate,
                'output_audio_codec': codec,
                'enable_preprocessing': prep,
                'pace': pace
            }
        }
        await ws.send(json.dumps(cfg))
        await ws.send(json.dumps({'type': 'text', 'data': {'text': text}}))
        await ws.send(json.dumps({'type': 'flush'}))
        
        chunks = []
        while True:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=1.0)
                d = json.loads(msg)
                if d.get('type') == 'audio':
                    raw = base64.b64decode(d.get('data', {}).get('audio', ''))
                    chunks.append(raw)
                elif d.get('type') == 'event' and d.get('data', {}).get('event_type') == 'final':
                    break
            except asyncio.TimeoutError:
                break
        
        total = b''.join(chunks)
        print(f'{name}: {len(chunks)} chunks, {len(total)} bytes, last 20 bytes: {total[-20:].hex()}')
        return total

async def main():
    # 1. Current config: mulaw, 8000, pace=1.05, prep=True
    c1 = await fetch('Current (mulaw 8k, pace 1.05)', 'mulaw', 8000, 1.05, True)
    # 2. pace 1.00: mulaw, 8000, pace=1.00
    c2 = await fetch('Pace 1.00 (mulaw 8k, pace 1.0)', 'mulaw', 8000, 1.00, True)
    # 3. linear16 at 8000
    c3 = await fetch('Linear16 (8k, pace 1.05)', 'linear16', 8000, 1.05, True)
    # 4. wav at 8000
    c4 = await fetch('WAV (8k, pace 1.05)', 'wav', 8000, 1.05, True)
    # 5. linear16 at 16000
    c5 = await fetch('Linear16 (16k, pace 1.05)', 'linear16', 16000, 1.05, True)

asyncio.run(main())
