import sys
import numpy as np
import wave
sys.path.insert(0, '/opt/zyphra')
from sarvam_tts import SarvamTTS, _lin2ulaw, sarvam_key
import asyncio, json, websockets, base64

def ulaw2lin(data: bytes) -> np.ndarray:
    # Decode 8-bit mulaw to 16-bit linear PCM
    EXP_LUT = np.array([0, 132, 396, 924, 1980, 4092, 8316, 16764], dtype=np.int32)
    ulaw = np.frombuffer(data, dtype=np.uint8)
    ulaw = ~ulaw
    sign = np.where(ulaw & 0x80, -1, 1).astype(np.int32)
    exponent = ((ulaw >> 4) & 0x07).astype(np.int32)
    mantissa = (ulaw & 0x0F).astype(np.int32)
    samples = sign * (EXP_LUT[exponent] + (mantissa << (exponent + 3)))
    return samples.astype(np.int16)

async def check():
    tts = SarvamTTS(speaker='shreya')
    text = 'అవునండి, నేను డాక్టర్ లక్ష్మి కొండూరు గారికి అపాయింట్‌మెంట్ బుక్ చేయగలను. మీకు ఏ రోజు లేదా ఏ తేదీన వీలవుతుంది?'
    chunks = []
    async for c in tts.stream_mulaw(text, lang_code='te-IN', pace=1.05):
        chunks.append(c)
    
    total = b''.join(chunks)
    samples = ulaw2lin(total)
    print(f'Total samples: {len(samples)} (duration: {len(samples)/8000:.2f}s)')
    print(f'Min sample: {np.min(samples)}, Max sample: {np.max(samples)}, Mean: {np.mean(samples):.2f}')
    
    # Check the last 1000 samples (last 125ms)
    last_1000 = samples[-1000:]
    print(f'Last 1000 samples - min: {np.min(last_1000)}, max: {np.max(last_1000)}, mean: {np.mean(last_1000):.2f}')
    print(f'Last 50 samples linear:', last_1000[-50:])
    
    # Check RMS of each 200ms slice across the whole audio
    slice_sz = 1600 # 200ms
    rms_slices = []
    for i in range(0, len(samples), slice_sz):
        sl = samples[i:i+slice_sz]
        rms_val = np.sqrt(np.mean(sl.astype(np.float64)**2))
        rms_slices.append(rms_val)
    print('RMS across slices:', [round(r, 1) for r in rms_slices])

asyncio.run(check())
