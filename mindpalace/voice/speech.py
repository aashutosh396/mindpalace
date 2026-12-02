"""Speech in/out: local Whisper for listening, macOS `say` for talking."""
import os
import subprocess
import tempfile
import threading

import numpy as np

STT_MODEL = os.getenv("MP_VOICE_STT_MODEL", "small.en")
TTS_VOICE = os.getenv("MP_VOICE_TTS_VOICE", "Samantha")
TTS_RATE = os.getenv("MP_VOICE_TTS_RATE", "190")

_model = None
_lock = threading.Lock()

# Whisper's classic hallucinations on noise / near-silence
_JUNK = {"", "you", "thank you.", "thanks for watching!", "thank you for watching.", ".", "bye.", "uh", "um"}


def _whisper():
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel
            _model = WhisperModel(STT_MODEL, device="cpu", compute_type="int8")
    return _model


def warm():
    _whisper()


def pcm48k_stereo_to_16k_mono(pcm: bytes) -> np.ndarray:
    a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if a.size % 2:
        a = a[:-1]
    mono = a.reshape(-1, 2).mean(axis=1)
    return mono[::3].copy()          # 48k -> 16k (Discord audio is already band-limited)


def transcribe(pcm: bytes) -> str:
    audio = pcm48k_stereo_to_16k_mono(pcm)
    if audio.size < 16000 * 0.4:
        return ""
    segs, _ = _whisper().transcribe(audio, language="en", vad_filter=True, beam_size=1,
                                    condition_on_previous_text=False)
    text = " ".join(s.text.strip() for s in segs).strip()
    return "" if text.lower() in _JUNK else text


def synth(text: str) -> str:
    """Render text to an audio file; returns the path. macOS `say`, else espeak-ng on Linux."""
    import shutil
    if shutil.which("say"):
        fd, path = tempfile.mkstemp(suffix=".aiff", prefix="mpvoice-")
        os.close(fd)
        subprocess.run(["say", "-v", TTS_VOICE, "-r", TTS_RATE, "-o", path, text], check=True, timeout=60)
        return path
    eng = shutil.which("espeak-ng") or shutil.which("espeak")
    if not eng:
        raise RuntimeError("no TTS engine: install espeak-ng (Linux) or run on macOS")
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="mpvoice-")
    os.close(fd)
    subprocess.run([eng, "-v", os.getenv("MP_VOICE_ESPEAK_VOICE", "en-us"), "-s", "170", "-w", path, text],
                   check=True, timeout=60)
    return path
