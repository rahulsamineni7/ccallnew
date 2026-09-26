import asyncio
import sys
import os

sys.path.insert(0, '/opt/zyphra')
from sarvam_tts import SarvamTTS, sarvam_tts_sync

async def run():
    tts = SarvamTTS(speaker='shreya')
    text = 'నమస్కారం! నేను డాక్టర్ లక్ష్మి కొండూరు గారి AI అసిస్టెంట్‌ని. మీకు ఎలా సహాయపడగలను?'
    chunks = []
    async for c in tts.stream_mulaw(text, lang_code='te-IN'):
        chunks.append(c)
        print('Chunk len:', len(c), 'first 8:', c[:8].hex(), 'last 8:', c[-8:].hex())
    
    total = b''.join(chunks)
    print('Total chunks:', len(chunks), 'total bytes:', len(total))
    print('First 16 bytes:', total[:16].hex())
    print('Last 32 bytes:', total[-32:].hex())

asyncio.run(run())
