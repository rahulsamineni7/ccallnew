import asyncio, sys, json, base64, websockets, numpy as np
sys.path.insert(0, '/opt/zyphra')
from sarvam_tts import sarvam_key

text = 'మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?'
key = sarvam_key()
url = 'wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v3'

async def fetch(codec):
    async with websockets.connect(url, additional_headers={'Api-Subscription-Key': key}) as ws:
        cfg = {'type': 'config', 'data': {
            'model': 'bulbul:v3', 'target_language_code': 'te-IN', 'speaker': 'shreya',
            'speech_sample_rate': 8000, 'output_audio_codec': codec, 'enable_preprocessing': True, 'pace': 1.05
        }}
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
        return chunks

async def main():
    chunks_m = await fetch('mulaw')
    chunks_l = await fetch('linear16')
    print('Mulaw chunks:', [len(c) for c in chunks_m], 'Total:', sum(len(c) for c in chunks_m))
    print('Linear16 chunks:', [len(c) for c in chunks_l], 'Total:', sum(len(c) for c in chunks_l), 'Samples:', sum(len(c) for c in chunks_l)//2)

asyncio.run(main())
