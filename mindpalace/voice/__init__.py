"""mindpalace voice — talk with your agent in a Discord voice channel.

Type `join` in a voice channel's text chat → the bot joins, listens, and answers out loud.
Type `leave` (or just walk out) → it leaves.

Pipeline: Discord voice (DAVE-encrypted) → local Whisper speech-to-text → `claude -p` →
macOS `say` text-to-speech → played back in the channel. Transcript is echoed to the text chat.

Run:   ~/.mindpalace/voice-venv/bin/python -m mindpalace.voice
Needs: pip install "mindpalace[voice]"  (discord.py[voice], discord-ext-voice-recv, faster-whisper)
       ffmpeg + libopus (brew install ffmpeg opus), macOS `say`.
"""

import re as _re

# pip requirements for this feature (mirrors pyproject's [voice] extra; the updater installs them)
VOICE_DEPS = ["discord.py[voice]>=2.7", "discord-ext-voice-recv>=0.5.2a179", "faster-whisper>=1.0", "numpy",
              "piper-tts>=1.2"]

_JOIN_WORDS = _re.compile(r"^\s*(!|/)?(join|come( here)?|hop in|join (me|vc|voice))\s*[!.]*\s*$", _re.I)


def is_join(text: str, my_names=(), default=False) -> bool:
    """A join meant for THIS bot: `join <my name>` / `<my name> join`, or plain `join` if default."""
    t = (text or "").strip().lower()
    if _JOIN_WORDS.match(t):
        return default
    t = _re.sub(r"[!.?]+$", "", _re.sub(r"^\s*[!/]", "", t)).strip()
    for n in my_names:
        n = n.lower()
        if _re.fullmatch(rf"(join|come|hop in)( (me|vc|voice))?\s+@?{_re.escape(n)}", t) or \
           _re.fullmatch(rf"@?{_re.escape(n)},?\s+(join|come|hop in)( (me|vc|voice))?", t):
            return True
    return False


def missing() -> str:
    """'' if voice can run here, else a short human reason."""
    import shutil
    import importlib.util as iu
    for mod in ("discord", "discord.ext.voice_recv", "faster_whisper", "nacl", "davey"):
        try:
            if iu.find_spec(mod) is None:
                return f"voice libraries aren't installed (missing {mod})"
        except Exception:
            return f"voice libraries aren't installed (missing {mod})"
    import ctypes.util
    import os as _os
    if not (ctypes.util.find_library("opus") or any(_os.path.exists(p) for p in
            ("/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib"))):
        return "libopus isn't installed (brew install opus / apt install libopus0)"
    if not shutil.which("ffmpeg"):
        return "ffmpeg isn't installed (brew install ffmpeg / apt install ffmpeg)"
    if not (shutil.which("say") or shutil.which("espeak-ng") or shutil.which("espeak")):
        return "no text-to-speech engine (macOS `say`, or apt install espeak-ng)"
    return ""


def standalone_running() -> bool:
    """The standalone voice bot (python -m mindpalace.voice) owns voice on this machine."""
    import os
    from pathlib import Path
    pid = Path(os.environ.get("MINDPALACE_HOME", Path.home() / ".mindpalace")).expanduser() / "state" / "voice_standalone.pid"
    try:
        os.kill(int(pid.read_text().strip()), 0)
        return True
    except Exception:
        return False


def attach(client):
    """Give a running discord.Client voice powers. Returns the VoiceManager, or None (with
    the reason in .missing()) when this machine can't do voice or the standalone bot owns it."""
    if missing() or standalone_running():
        return None
    from .manager import VoiceManager
    return VoiceManager(client)
