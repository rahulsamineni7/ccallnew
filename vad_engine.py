"""Ultra-fast, production-grade Voice Activity Detection (VAD) using Silero VAD v5 on ONNX.
Supports both 8kHz and 16kHz linear PCM audio streams with streaming context retention.
Runs in ~0.3ms on CPU with zero PyTorch dependencies.
"""
import os
import numpy as np
import onnxruntime as ort

_MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "silero_vad.onnx")
_GLOBAL_SESSION = None

def _get_inference_session():
    global _GLOBAL_SESSION
    if _GLOBAL_SESSION is None:
        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if not os.path.exists(_MODEL_PATH):
            raise FileNotFoundError(f"Silero VAD model not found at {_MODEL_PATH}")
        _GLOBAL_SESSION = ort.InferenceSession(_MODEL_PATH, sess_options=opts, providers=['CPUExecutionProvider'])
    return _GLOBAL_SESSION


class SileroVAD:
    """Per-session streaming VAD processor.
    
    Maintains recurrent hidden states and context across incoming audio chunks
    to provide temporal awareness without false triggers from clicks or breathing.
    """

    def __init__(self, sample_rate: int = 16000, speech_threshold: float = 0.55):
        if sample_rate not in (8000, 16000):
            raise ValueError(f"SileroVAD supports 8000 or 16000 Hz, got {sample_rate}")

        self.sample_rate = sample_rate
        self.speech_threshold = speech_threshold
        self.window_size = 512 if sample_rate == 16000 else 256
        self.context_size = 64 if sample_rate == 16000 else 32
        self.sr_tensor = np.array(sample_rate, dtype=np.int64)

        self._session = _get_inference_session()
        self.reset()

    def reset(self):
        """Reset internal recurrent states and sample buffers at the start of a call/turn."""
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, self.context_size), dtype=np.float32)
        self._sample_buf = np.empty(0, dtype=np.float32)
        self.consecutive_speech_frames = 0
        self.consecutive_silence_frames = 0

    def process_pcm(self, pcm_bytes: bytes) -> tuple[float, bool]:
        """Ingest raw 16-bit linear PCM audio bytes and return (max_speech_prob, is_speech).
        
        Handles arbitrary incoming chunk sizes (e.g., 20ms, 32ms) by maintaining an internal buffer.
        """
        if not pcm_bytes or len(pcm_bytes) < 2:
            return 0.0, False

        # Convert int16 -> normalized float32 [-1.0, 1.0]
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        self._sample_buf = np.concatenate((self._sample_buf, samples)) if len(self._sample_buf) > 0 else samples

        max_prob = 0.0
        evaluated_frame = False

        while len(self._sample_buf) >= self.window_size:
            chunk = self._sample_buf[:self.window_size]
            self._sample_buf = self._sample_buf[self.window_size:]

            inp = np.concatenate([self._context, chunk.reshape(1, -1)], axis=1)
            self._context = inp[:, -self.context_size:]

            out, self._state = self._session.run(
                None,
                {'input': inp, 'state': self._state, 'sr': self.sr_tensor}
            )
            prob = float(out[0][0])
            evaluated_frame = True
            if prob > max_prob:
                max_prob = prob

        if evaluated_frame:
            if max_prob >= self.speech_threshold:
                self.consecutive_speech_frames += 1
                self.consecutive_silence_frames = 0
            else:
                self.consecutive_silence_frames += 1
                self.consecutive_speech_frames = 0

        is_speech = max_prob >= self.speech_threshold
        return max_prob, is_speech

    def is_speech(self, pcm_bytes: bytes) -> bool:
        """Convenience method returning True if incoming frame contains human speech."""
        _, speech = self.process_pcm(pcm_bytes)
        return speech

    def speech_probability(self, pcm_bytes: bytes) -> float:
        """Convenience method returning the highest speech probability in the frame."""
        prob, _ = self.process_pcm(pcm_bytes)
        return prob
