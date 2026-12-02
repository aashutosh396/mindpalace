"""Speech in/out: local Whisper for listening; local Piper neural voices for talking
(fallback: macOS `say`, then espeak-ng)."""
import json
import os
import subprocess
import tempfile
import threading
import urllib.request
import wave
from pathlib import Path

import numpy as np

HOME = Path(os.environ.get("MINDPALACE_HOME", Path.home() / ".mindpalace")).expanduser()
VOICES_DIR = HOME / "voices"
STT_MODEL = os.getenv("MP_VOICE_STT_MODEL", "small.en")
SAY_VOICE = os.getenv("MP_VOICE_TTS_VOICE", "Samantha")
SAY_RATE = os.getenv("MP_VOICE_TTS_RATE", "205")
DEFAULT_VOICE = "ryan"

# short name -> (lang dir, speaker, quality) on huggingface.co/rhasspy/piper-voices
PIPER_VOICES = {
    "ryan": ("en_US", "ryan", "high"), "lessac": ("en_US", "lessac", "high"),
    "amy": ("en_US", "amy", "medium"), "joe": ("en_US", "joe", "medium"),
    "kristin": ("en_US", "kristin", "medium"), "john": ("en_US", "john", "medium"),
    "bryce": ("en_US", "bryce", "medium"), "norman": ("en_US", "norman", "medium"),
    "hfc_female": ("en_US", "hfc_female", "medium"), "hfc_male": ("en_US", "hfc_male", "medium"),
    "alan": ("en_GB", "alan", "medium"), "alba": ("en_GB", "alba", "medium"),
    "cori": ("en_GB", "cori", "high"), "jenny": ("en_GB", "jenny_dioco", "medium"),
    "northern": ("en_GB", "northern_english_male", "medium"),
}

_model = None
_piper = {}
_lock = threading.Lock()
_JUNK = {"", "you", "thank you.", "thanks for watching!", "thank you for watching.", ".", "bye.", "uh", "um"}


# ------------------------------------------------------------------ listening
def _whisper():
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel
            _model = WhisperModel(STT_MODEL, device="cpu", compute_type="int8")
    return _model


def warm():
    _whisper()
    try:
        _piper_voice(current_voice())
    except Exception:
        pass


def pcm48k_stereo_to_16k_mono(pcm: bytes) -> np.ndarray:
    a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    if a.size % 2:
        a = a[:-1]
    return a.reshape(-1, 2).mean(axis=1)[::3].copy()


def transcribe(pcm: bytes) -> str:
    audio = pcm48k_stereo_to_16k_mono(pcm)
    if audio.size < 16000 * 0.4:
        return ""
    segs, _ = _whisper().transcribe(audio, language="en", vad_filter=True, beam_size=1,
                                    condition_on_previous_text=False)
    text = " ".join(s.text.strip() for s in segs).strip()
    return "" if text.lower() in _JUNK else text


# ------------------------------------------------------------------ talking
def current_voice() -> str:
    try:
        v = (json.loads((HOME / "config.json").read_text()).get("voice") or {}).get("tts")
    except Exception:
        v = None
    return (v or os.getenv("MP_VOICE_TTS") or DEFAULT_VOICE).lower()


def ensure_voice(name: str) -> Path:
    """Path to the Piper model for a short voice name, downloading it (~60-120 MB) if needed."""
    if name not in PIPER_VOICES:
        raise KeyError(name)
    lang, spk, q = PIPER_VOICES[name]
    base = f"{lang}-{spk}-{q}"
    VOICES_DIR.mkdir(parents=True, exist_ok=True)
    onnx = VOICES_DIR / f"{base}.onnx"
    for ext in ("onnx", "onnx.json"):
        f = VOICES_DIR / f"{base}.{ext}"
        if not f.exists():
            url = f"https://huggingface.co/rhasspy/piper-voices/resolve/main/en/{lang}/{spk}/{q}/{base}.{ext}"
            tmp = f.with_suffix(f.suffix + ".part")
            urllib.request.urlretrieve(url, tmp)
            tmp.rename(f)
    return onnx


def _piper_voice(name: str):
    with _lock:
        if name not in _piper:
            from piper import PiperVoice
            _piper[name] = PiperVoice.load(str(ensure_voice(name)))
        return _piper[name]


def synth(text: str) -> str:
    """Render text to an audio file; returns the path."""
    name = current_voice()
    if name in PIPER_VOICES:
        try:
            v = _piper_voice(name)
            fd, path = tempfile.mkstemp(suffix=".wav", prefix="mpvoice-")
            os.close(fd)
            with wave.open(path, "wb") as w:
                v.synthesize_wav(text, w)
            return path
        except Exception:
            pass                                    # fall through to the system voice
    import shutil
    if shutil.which("say"):
        fd, path = tempfile.mkstemp(suffix=".aiff", prefix="mpvoice-")
        os.close(fd)
        subprocess.run(["say", "-v", SAY_VOICE, "-r", SAY_RATE, "-o", path, text], check=True, timeout=60)
        return path
    eng = shutil.which("espeak-ng") or shutil.which("espeak")
    if not eng:
        raise RuntimeError("no TTS engine: pip install piper-tts, or espeak-ng")
    fd, path = tempfile.mkstemp(suffix=".wav", prefix="mpvoice-")
    os.close(fd)
    subprocess.run([eng, "-v", "en-us", "-s", "170", "-w", path, text], check=True, timeout=60)
    return path
