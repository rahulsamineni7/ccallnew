import sys
import numpy as np
import wave
sys.path.insert(0, '/opt/zyphra')
from sarvam_tts import SarvamTTS, _lin2ulaw, sarvam_key
import asyncio, json, websockets, base64

def ulaw2lin(data: bytes) -> np.ndarray:
    EXP_LUT = np.array([0, 132, 396, 924, 1980, 4092, 8316, 16764], dtype=np.int32)
    ulaw = np.frombuffer(data, dtype=np.uint8)
    ulaw = ~ulaw
    sign = np.where(ulaw & 0x80, -1, 1).astype(np.int32)
    exponent = ((ulaw >> 4) & 0x07).astype(np.int32)
    mantissa = (ulaw & 0x0F).astype(np.int32)
    samples = sign * (EXP_LUT[exponent] + (mantissa << (exponent + 3)))
    return samples.astype(np.int16)

async def test():
    key = sarvam_key()
    url = 'wss://api.sarvam.ai/text-to-speech/ws?model=bulbul:v3'
    
    # Compare pace=1.05 vs pace=1.00 vs pace=0.95
    for pace in [1.05, 1.00]:
        async with websockets.connect(url, additional_headers={'Api-Subscription-Key': key}) as ws:
            cfg = {
                'type': 'config',
                'data': {
                    'model': 'bulbul:v3',
                    'target_language_code': 'te-IN',
                    'speaker': 'shreya',
                    'speech_sample_rate': 8000,
                    'output_audio_codec': 'mulaw',
                    'enable_preprocessing': True,
                    'pace': pace
                }
            }
            await ws.send(json.dumps(cfg))
            text = 'మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?'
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
            
            raw_audio = b''.join(chunks)
            samples = ulaw2lin(raw_audio)
            
            # Save as WAV to /tmp
            fname = f'/tmp/test_sarvam_pace_{pace}.wav'
            with wave.open(fname, 'wb') as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(8000)
                wf.writeframes(samples.tobytes())
            print(f'Pace {pace}: saved {len(samples)} samples to {fname}')

asyncio.run(test())
