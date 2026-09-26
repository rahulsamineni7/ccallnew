import asyncio
import sys
import json
import base64
import websockets
import numpy as np

sys.path.insert(0, '/opt/zyphra')
from sarvam_tts import _lin2ulaw, sarvam_key

text = 'అవునండి, నేను డాక్టర్ లక్ష్మి కొండూరు గారికి అపాయింట్‌మెంట్ బుక్ చేయగలను. మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?'
key = sarvam_key()
url = 'wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v3'

async def get_audio(codec):
    async with websockets.connect(url, additional_headers={'Api-Subscription-Key': key}) as ws:
        cfg = {
            'type': 'config',
            'data': {
                'model': 'bulbul:v3',
                'target_language_code': 'te-IN',
                'speaker': 'shreya',
                'speech_sample_rate': 8000,
                'output_audio_codec': codec,
                'enable_preprocessing': True,
                'pace': 1.05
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
                    chunks.append(base64.b64decode(d.get('data', {}).get('audio', '')))
                elif d.get('type') == 'event' and d.get('data', {}).get('event_type') == 'final':
                    break
            except asyncio.TimeoutError:
                break
        return b''.join(chunks)

async def main():
    aud_mulaw = await get_audio('mulaw')
    aud_pcm = await get_audio('linear16')
    aud_pcm_to_mulaw = _lin2ulaw(aud_pcm)
    print(f'Native mulaw len: {len(aud_mulaw)} bytes')
    print(f'Linear16 len: {len(aud_pcm)} bytes -> local mulaw: {len(aud_pcm_to_mulaw)} bytes')
    
    # Check differences
    min_l = min(len(aud_mulaw), len(aud_pcm_to_mulaw))
    m1 = np.frombuffer(aud_mulaw[:min_l], dtype=np.uint8)
    m2 = np.frombuffer(aud_pcm_to_mulaw[:min_l], dtype=np.uint8)
    diff = np.abs(m1.astype(int) - m2.astype(int))
    print(f'Mean byte diff: {np.mean(diff):.2f}, Max diff: {np.max(diff)}')
    print(f'Samples matching exactly: {np.sum(diff == 0)} / {min_l} ({np.sum(diff == 0)/min_l*100:.1f}%)')

asyncio.run(main())
