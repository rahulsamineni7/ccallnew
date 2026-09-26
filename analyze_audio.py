import wave
import numpy as np

for p in ['1.05', '1.0']:
    wf = wave.open(f'/tmp/test_sarvam_pace_{p}.wav', 'rb')
    frames = wf.readframes(wf.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16)
    
    # Check max, min, clipping, zero crossings
    print(f'=== Pace {p} ===')
    print('Duration:', len(samples)/8000, 's')
    print('Min/Max:', np.min(samples), np.max(samples))
    print('Clipping count (|s| > 32000):', np.sum(np.abs(samples) > 32000))
    # Check high frequency content / noise floor
    # Compute FFT
    fft = np.abs(np.fft.rfft(samples.astype(np.float64)))
    freqs = np.fft.rfftfreq(len(samples), 1/8000)
    # Energy in 0-1000Hz, 1000-3000Hz, 3000-4000Hz
    e_low = np.sum(fft[(freqs >= 0) & (freqs < 1000)]**2)
    e_mid = np.sum(fft[(freqs >= 1000) & (freqs < 3000)]**2)
    e_high = np.sum(fft[(freqs >= 3000) & (freqs <= 4000)]**2)
    tot = e_low + e_mid + e_high
    print(f'Energy distribution: Low={e_low/tot*100:.1f}%, Mid={e_mid/tot*100:.1f}%, High={e_high/tot*100:.1f}%')
    
    # Check end of audio: last 400ms (3200 samples)
    end_samples = samples[-3200:]
    end_fft = np.abs(np.fft.rfft(end_samples.astype(np.float64)))
    end_freqs = np.fft.rfftfreq(len(end_samples), 1/8000)
    end_high = np.sum(end_fft[(end_freqs >= 3000)]**2)
    end_tot = np.sum(end_fft**2)
    print(f'End of audio (last 400ms) high-freq ratio: {end_high/end_tot*100:.2f}%')
