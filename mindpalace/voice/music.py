"""Music in the voice call: `play <song or link>` → yt-dlp finds it → ffmpeg streams it into the call.

One long-lived AudioSource (Mixer) plays the queue track after track. Ginji's own speech is mixed ON
TOP of the music (music ducks to ~15% while it talks, then comes back) — no stop/restart, no seeking.
Pause keeps the stream alive with silence so speech still works while paused.
"""
import asyncio
import audioop
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading

import discord

log = logging.getLogger("mindpalace.voice.music")

FRAME = 3840                     # 20 ms of 48 kHz s16le stereo — what discord.py reads per tick
SILENCE = b"\x00" * FRAME
DUCK = float(os.getenv("MP_MUSIC_DUCK", "0.15"))
DEFAULT_QUERY = os.getenv("MP_MUSIC_DEFAULT", "chill lofi hip hop mix")


def ytdlp_bin():
    """Newest yt-dlp we can find (old pip copies on py3.9 can't read YouTube any more)."""
    for p in (os.getenv("MP_YTDLP"), "/opt/homebrew/bin/yt-dlp", "/usr/local/bin/yt-dlp", shutil.which("yt-dlp")):
        if p and os.path.exists(p):
            return p
    raise RuntimeError("yt-dlp not installed (brew install yt-dlp)")


def resolve(query: str) -> dict:
    """Search YouTube (or open a link) → {title, url, page, duration, live}. Blocking (~3-6 s)."""
    q = query.strip()
    target = q if re.match(r"https?://", q) else f"ytsearch1:{q}"
    r = subprocess.run([ytdlp_bin(), "-f", "bestaudio/best", "--no-playlist", "--no-warnings", "-j", target],
                       capture_output=True, text=True, timeout=60)
    line = next((x for x in (r.stdout or "").splitlines() if x.startswith("{")), "")
    if not line:
        err = (r.stderr or "").strip().splitlines()
        raise RuntimeError(err[-1] if err else "nothing found")
    d = json.loads(line)
    fd, info = tempfile.mkstemp(prefix="mp-music-", suffix=".info.json")
    with os.fdopen(fd, "w") as f:
        f.write(line)                      # lets the player skip re-extraction (fast start)
    return {"title": d.get("title") or q, "page": d.get("webpage_url") or "", "info": info,
            "duration": d.get("duration") or 0, "live": bool(d.get("is_live"))}


class Track(discord.AudioSource):
    """yt-dlp downloads (it knows YouTube's chunking/headers; raw URLs often 403) → pipe → ffmpeg → PCM."""

    def __init__(self, track):
        self.info = track.get("info")
        self.dl = subprocess.Popen([ytdlp_bin(), "--load-info-json", self.info, "-f", "bestaudio/best",
                                    "-o", "-", "--quiet", "--no-warnings", "--no-part"],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.pcm = discord.FFmpegPCMAudio(self.dl.stdout, pipe=True, before_options="-nostdin",
                                          options="-vn -loglevel error")

    def read(self):
        return self.pcm.read()

    def cleanup(self):
        try:
            self.pcm.cleanup()
        finally:
            if self.dl.poll() is None:
                self.dl.kill()
            try:
                os.remove(self.info)
            except (OSError, TypeError):
                pass


def _ffmpeg(track):
    return Track(track)


class Mixer(discord.AudioSource):
    """Plays the queue; speech overlays get mixed on top with the music ducked."""

    def __init__(self, player):
        self.p = player
        self.cur = None           # FFmpegPCMAudio of the current track
        self.overlays = []        # [(source, done_callback)]
        self.lock = threading.Lock()

    def read(self) -> bytes:
        p = self.p
        with self.lock:
            ov = self.overlays[0] if self.overlays else None
        music = b""
        if not p.paused:
            if self.cur is None:
                self.cur = p._next_source()
            if self.cur is not None:
                music = self.cur.read()
                if len(music) < FRAME:                 # track ended → next one next tick
                    self._close_cur()
                    p._track_ended()
                    music = SILENCE
        if ov is not None:
            src, done = ov
            voice = src.read()
            if len(voice) < FRAME:
                with self.lock:
                    self.overlays.pop(0)
                try:
                    src.cleanup()
                except Exception:
                    pass
                done()
                voice = b""
            if voice:
                if music and len(music) == FRAME:
                    return audioop.add(audioop.mul(music, 2, DUCK * p.volume), voice, 2)
                return voice
        if music:
            return audioop.mul(music, 2, p.volume) if p.volume != 1.0 else music
        if p.paused or self.overlays or p.queue or self.cur is not None or p.loading:
            return SILENCE                              # keep the stream alive
        return b""                                      # nothing left at all → player stops

    def _close_cur(self):
        if self.cur is not None:
            try:
                self.cur.cleanup()
            except Exception:
                pass
            self.cur = None

    def skip(self):
        self._close_cur()

    def cleanup(self):
        self._close_cur()
        with self.lock:
            ovs, self.overlays = self.overlays, []
        for src, done in ovs:
            try:
                src.cleanup()
            except Exception:
                pass
            done()


class MusicPlayer:
    """Per voice session. All public methods are called from the event loop."""

    def __init__(self, vc):
        self.vc = vc
        self.queue = []           # tracks waiting
        self.now = None           # track playing
        self.paused = False
        self.volume = float(os.getenv("MP_MUSIC_VOLUME", "0.5"))
        self.loading = 0
        self.mixer = None
        self._pending_now = None

    # -- state the mixer thread touches
    def _next_source(self):
        if not self.queue:
            self.now = None
            return None
        t = self.queue.pop(0)
        self.now = t
        try:
            return _ffmpeg(t)
        except Exception as e:                          # noqa: BLE001
            log.warning("ffmpeg open failed: %s", e)
            self.now = None
            return None

    def _track_ended(self):
        self.now = None

    @property
    def active(self) -> bool:
        """True while our Mixer owns the voice output (music playing, paused, or queued)."""
        return self.mixer is not None and self.vc.is_connected() and (self.vc.is_playing() or self.vc.is_paused())

    def _ensure_running(self):
        if self.active:
            return
        if self.vc.is_playing():               # a speech clip snuck in: let it finish first
            self.vc.stop()
        self.mixer = Mixer(self)
        mixer = self.mixer

        def after(err):
            if err:
                log.warning("music player stopped: %s", err)
            if self.mixer is mixer:
                self.mixer = None
        self.vc.play(mixer, after=after)

    # -- commands
    async def play(self, query: str) -> dict:
        self.loading += 1
        try:
            t = await asyncio.get_running_loop().run_in_executor(None, resolve, query or DEFAULT_QUERY)
        finally:
            self.loading -= 1
        self.queue.append(t)
        self.paused = False
        t["queued"] = bool(self.now) or len(self.queue) > 1
        if not self.active:
            if self.vc.is_playing():                    # Ginji is mid-sentence: wait for it to finish
                for _ in range(300):
                    await asyncio.sleep(0.1)
                    if not self.vc.is_playing():
                        break
            self._ensure_running()
        return t

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False
        if self.queue and not self.active:
            self._ensure_running()

    def skip(self):
        if self.mixer:
            self.paused = False
            self.mixer.skip()

    def stop(self):
        self.queue.clear()
        self.paused = False
        if self.mixer:
            self.mixer.skip()
        self.now = None

    def set_volume(self, v: float):
        self.volume = max(0.02, min(1.5, v))

    def listing(self) -> str:
        if not self.now and not self.queue:
            return "Nothing playing."
        out = []
        if self.now:
            out.append(("⏸ " if self.paused else "▶️ ") + self.now["title"])
        out += [f"{i}. {t['title']}" for i, t in enumerate(self.queue, 1)]
        return "\n".join(out)

    async def say_over(self, path: str, timeout: float = 120):
        """Speak a TTS clip on top of the music (ducked). Returns when it finished."""
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        src = discord.FFmpegPCMAudio(path)
        with self.mixer.lock:
            self.mixer.overlays.append((src, lambda: loop.call_soon_threadsafe(done.set)))
        await asyncio.wait_for(done.wait(), timeout=timeout)


# ------------------------------------------------------------------ command parsing
_NUM_WORDS = {"ten": 10, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
              "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "a hundred": 100, "max": 100}


def parse(text: str, names=(), music_on=False):
    """→ (cmd, arg) or (None, None). cmd ∈ play/pause/resume/skip/stop/queue/volume.
    Controls other than `play` only count while music is on (so a plain "stop" mid-chat isn't eaten)."""
    url = re.search(r"<?(https?://[^\s>]+)>?", text or "")
    t = (text or "").replace(url.group(0), " zzurlzz ") if url else (text or "")
    t = t.lower().strip()
    t = re.sub(r"^\s*[!/]", "", t)
    t = re.sub(r"[.!?,]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    who = "|".join(re.escape(n) for n in names if n) or "ginji"
    t = re.sub(rf"^((hey|hi|ok|okay|yo)\s+)?({who})\s+", "", t)
    t = re.sub(r"^(can|could|would|will) you (please )?|^please ", "", t).strip()
    t = re.sub(r"\s+(please|for me|for us)$", "", t).strip()

    m = re.fullmatch(r"(play|put on|queue( up)?|add)\s+(.+)", t)
    if m:
        arg = m.group(3).strip()
        arg = re.sub(r"^(me |us )", "", arg)
        arg = re.sub(r"^(the )?(song|track|music|video)\s+", "", arg)
        arg = re.sub(r"\s+(on|from) youtube$", "", arg)
        if m.group(1) == "add":
            arg = re.sub(r"\s+to (the )?queue$", "", arg)
            if not music_on:
                return None, None
        if re.fullmatch(r"(a |some )?(song|music|something|anything|tunes|songs)", arg):
            arg = ""
        else:
            arg = re.sub(r"^some ", "", arg)
        return "play", (arg.replace("zzurlzz", url.group(1)) if url else arg)
    if re.fullmatch(r"play( music| a song| something)?", t):
        return "play", ""
    if not music_on:
        return None, None
    if re.fullmatch(r"(pause|hold on|wait)( (it|the|that|this))?( music| song)?", t):
        return "pause", None
    if re.fullmatch(r"(resume|unpause|continue|keep playing|play it again|carry on)( (it|the|that))?( music| song)?", t):
        return "resume", None
    if re.fullmatch(r"(skip|next)( (it|this|that|the))?( one| song| track)?", t):
        return "skip", None
    if re.fullmatch(r"(stop|turn off|kill|end)( (it|the|that|this))?( music| song| playing)?", t):
        return "stop", None
    if re.fullmatch(r"(queue|show (the )?queue|what'?s (playing|this song|this|next|in the queue)|what song is this)", t):
        return "queue", None
    if re.fullmatch(r"(louder|turn it up|volume up|turn up( the)?( music| volume)?)", t):
        return "volume", "+"
    if re.fullmatch(r"(quieter|softer|turn it down|volume down|turn down( the)?( music| volume)?|lower( the)? (music|volume))", t):
        return "volume", "-"
    m = re.fullmatch(r"(set )?(the )?volume (to )?(\d{1,3}|[a-z ]+?)( percent|%)?", t)
    if m:
        v = m.group(4).strip()
        n = int(v) if v.isdigit() else _NUM_WORDS.get(v)
        if n is not None:
            return "volume", str(n)
    return None, None
