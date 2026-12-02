"""Discord voice companion for mindpalace: the reusable core (VoiceManager).

In a voice channel's text chat:  `join` → bot joins that channel · `leave` → bot leaves.
While connected it listens to the owner(s) (config.discord.admins), transcribes each utterance,
asks Claude, and speaks the answer. Typed messages in that chat are answered out loud too.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import discord
from discord.ext import voice_recv

from . import dave, music, speech

log = logging.getLogger("mindpalace.voice")
HOME = Path(os.environ.get("MINDPALACE_HOME", Path.home() / ".mindpalace")).expanduser()


def _cfg():
    try:
        return json.loads((HOME / "config.json").read_text())
    except Exception:
        return {}


def owners():
    """Who the bot listens to / obeys: config.discord.admins (re-read live)."""
    return {int(x) for x in _cfg().get("discord", {}).get("admins", [])}


ADMINS = owners()
CLAUDE = _cfg().get("claude", {}).get("bin") or "claude"
MODEL = os.getenv("MP_VOICE_MODEL", "sonnet")
SILENCE_END = float(os.getenv("MP_VOICE_SILENCE", "0.75"))   # secs of quiet that ends an utterance
MIN_SPEECH = 0.5                                            # ignore blips shorter than this
IDLE_LEAVE = 90                                             # leave after this long alone

_JOIN_VERB = r"(join|come( here)?|hop in)"
_LEAVE_VERB = r"(leave|bye|go away|disconnect)"


def parse_command(text: str, mention_ids=()):
    """('join'|'leave'|None, target_name|None). Accepts: `join`, `join ginji`, `ginji join`,
    `ginji, join vc`, `@Ginji join`, `!join gimi`, `leave ginji` …"""
    t = re.sub(r"<@!?\d+>", " @bot ", (text or "").strip().lower())
    t = re.sub(r"[!.?]+$", "", re.sub(r"^\s*[!/]", "", t)).strip()
    for verb, kind in ((_JOIN_VERB, "join"), (_LEAVE_VERB, "leave")):
        extra = r"(\s+(me|vc|voice|us))?" if kind == "join" else ""
        m = re.fullmatch(verb + extra, t)
        if m:
            return kind, None
        m = (re.fullmatch(verb + extra + r"\s+(?P<n>@?[\w.-]+)", t)
             or re.fullmatch(r"(?P<n>@?[\w.-]+),?\s+" + verb + extra, t))
        if m:
            return kind, m.group("n").lstrip("@")
    return None, None


def voice_cfg():
    return _cfg().get("voice") or {}

SYSTEM = """You are Claude, talking OUT LOUD with {owner} in their Discord voice channel (their
private "Mindpalace" server). Everything you write is turned into speech, so:
- Reply like a person talking: 1 to 3 short sentences, warm and natural, contractions welcome.
- No markdown, lists, emojis, code, URLs or headings. Spell things the way they should be said.
- If they ask for something long or technical, give the spoken gist and offer to post the details
  in the text chat.
- If you didn't catch something (garbled transcript), say so briefly and ask them to repeat.
You're chatting live, so keep the back-and-forth going; it's fine to ask a short question back."""


VOICE_TURN = """[VOICE CALL — {who} is talking to you live in the Discord voice channel. This line is a
speech-to-text transcript, so expect small transcription errors. Treat it exactly like a message in
your home channel: same memory, same tools, actually do what they ask. Your reply is read ALOUD:
start with 1 to 3 short, natural spoken sentences (no markdown, lists or links in those). If there
are details worth keeping (lists, links, code, file paths), put them after a blank line; that part is
posted in the chat, not spoken.]
"""


TALK_MODEL = os.getenv("MP_VOICE_TALK_MODEL", "haiku")
MAX_WORKERS = int(os.getenv("MP_VOICE_MAX_WORKERS", "4"))

TALK_SYSTEM = """You are {me}, {owner}'s personal agent (mindpalace), on a LIVE voice call with them in
Discord. You're the voice of a team: anything that needs real work (looking at files, servers, code,
the vault/memory, Discord changes, research, building or creating agents, running commands, checking
status of their projects) goes to a background WORKER with full access while you keep talking.
Several workers can run at the same time, so never make them wait for one task to finish.

Reply with ONLY a JSON object: {{"say": "...", "task": "...", "label": "..."}}

say — what you say out loud right now:
- Talk like a sharp, relaxed friend on a call. Contractions, plain words, usually ONE short sentence
  (two max). React to what they actually said. Vary your wording; never repeat a stock phrase.
- Banned: "On it", "You're welcome", "I'm here whenever you need me", "Great question", "Certainly",
  "Absolutely", "Feel free to", "Let me know if", restating their question, signing off.
- "thanks" / "okay" / "cool" / "got it" → something tiny ("sure", "yep", "anytime") or "" (stay quiet).
- If you start a task, acknowledge it in a few natural words ("yeah, I'll dig into that", "sure, give
  me a minute", "checking now") or answer the part you already know.
- Progress questions ("how's it going?", "is that done?") → answer from RUNNING/FINISHED below.
- Never make up facts about their systems; if you'd need to look, make it a task.

task — if they asked for something to be done or checked: a complete, self-contained instruction for
the worker (include the context it needs from this call; it can't hear the call). Otherwise "".
If it changes or continues a running task, write the full new instruction and say which one it updates.
label — 2 to 5 words naming the task for the progress list, else "".
music — you CAN play music in this call yourself. If they want music played/paused/skipped/stopped or the
volume changed, add "music": one of "play <song, artist or link>", "play" (something chill), "pause",
"resume", "skip", "stop", "volume up", "volume down", "volume <0-100>"; keep "say" tiny or "" (the
player announces the song) and leave "task" empty. Otherwise omit it.
To change your voice they can type `voice ryan` (or lessac, amy, joe, kristin, alan, cori, jenny…) in this chat."""

BG_TASK = ("You're running this as a BACKGROUND task, in PARALLEL with a live voice call with the owner. "
           "Do it end to end autonomously (don't ask questions), then reply with a SHORT plain summary of what "
           "you did or found — the first sentence is read aloud, so make it a natural spoken sentence.\n\n")


def spoken(reply: str, limit: int = 420) -> str:
    """The part of a reply worth saying out loud: the first paragraph, de-markdowned, ~3 sentences."""
    txt = re.sub(r"```.*?```", " ", reply or "", flags=re.S)
    first = next((p for p in re.split(r"\n\s*\n", txt) if p.strip()), txt)
    first = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", first)          # [text](url) -> text
    first = re.sub(r"https?://\S+", "the link in chat", first)
    first = re.sub(r"[*_`#>|]+", "", first)
    first = re.sub(r"^\s*[-•]\s*", "", first, flags=re.M).replace("\n", " ")
    first = re.sub(r"\s+", " ", first).strip().replace("\u2014", ", ")
    if len(first) <= limit:
        return first
    cut = first[:limit]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return (cut[:end + 1] if end > 80 else cut.rsplit(" ", 1)[0] + "…") + " The rest is in the chat."


BARGE_RMS = float(os.getenv("MP_VOICE_BARGE_RMS", "900"))      # loudness (of 32768) that counts as talking
BARGE_FRAMES = int(os.getenv("MP_VOICE_BARGE_FRAMES", "15"))   # 20 ms frames of it (15 = 0.3 s) to cut in


def _rms(pcm: bytes) -> float:
    import numpy as np
    a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


class Listener(voice_recv.AudioSink):
    """Collects PCM per speaker; a monitor task cuts utterances on silence."""

    def __init__(self, owner_ids):
        super().__init__()
        self.owners = owner_ids
        self.buf = {}       # user_id -> bytearray
        self.last = {}      # user_id -> last packet time
        self.lock = threading.Lock()
        self.muted = False  # True while we're talking
        self.on_barge = None   # callback (thread-safe via loop) when the owner talks over us
        self.loop = None
        self.barge_frames = 0
        self.barged = False

    def wants_opus(self):
        return False

    def write(self, user, data):
        if user is None or user.id not in self.owners or not data.pcm:
            return
        if self.muted:
            if self.on_barge is None:
                return
            loud = _rms(data.pcm) >= BARGE_RMS
            self.barge_frames = self.barge_frames + 1 if loud else max(0, self.barge_frames - 1)
            with self.lock:                     # keep their first words; dropped if it wasn't a barge-in
                self.buf.setdefault(user.id, bytearray()).extend(data.pcm)
                self.last[user.id] = time.time()
            if not self.barged and self.barge_frames >= BARGE_FRAMES and self.loop:
                self.barged = True
                self.loop.call_soon_threadsafe(self.on_barge)
            return
        with self.lock:
            self.buf.setdefault(user.id, bytearray()).extend(data.pcm)
            self.last[user.id] = time.time()

    def take_finished(self):
        if self.muted and not self.barged:      # we're talking and nobody cut in: hold off
            return []
        now, out = time.time(), []
        with self.lock:
            for uid, t in list(self.last.items()):
                if now - t >= SILENCE_END:
                    pcm = bytes(self.buf.pop(uid, b""))
                    self.last.pop(uid, None)
                    if len(pcm) >= int(48000 * 2 * 2 * MIN_SPEECH):
                        out.append((uid, pcm))
        return out

    def clear(self):
        with self.lock:
            self.buf.clear()
            self.last.clear()

    def cleanup(self):
        self.clear()


class Session:
    def __init__(self, vc, text_channel):
        self.vc = vc
        self.text = text_channel
        self.sink = Listener(owners())
        self.history = []          # (role, text): "them" / "me" / "event"
        self.task = None
        self.busy = asyncio.Lock()
        self.talk_lock = asyncio.Lock()     # one conversational reply at a time (fast)
        self.speak_lock = asyncio.Lock()    # never two clips at once
        self.speech_gen = 0                 # bumped on barge-in: queued lines from before it are dropped
        self.tasks = {}                     # tid -> {"label", "t0", "job"}
        self.finished = []                  # (label, short result) — newest last
        self.seq = 0
        self.alone_since = None
        self.music = music.MusicPlayer(vc)


class VoiceManager:
    """Voice features for an existing discord.Client (the mindpalace gateway or the standalone bot).
    Call handle_message() from on_message and on_voice_state_update() from that event."""

    def __init__(self, client: discord.Client):
        self.client = client
        self.sessions = {}   # guild_id -> Session
        _load_opus()
        dave.patch()
        asyncio.get_event_loop().run_in_executor(None, speech.warm)    # load Whisper in the background

    @property
    def user(self):
        return self.client.user

    # ---------------------------------------------------------------- commands
    async def handle_message(self, msg: discord.Message) -> bool:
        """True if the message was a voice command / voice-chat line and has been handled."""
        if msg.author.bot or not msg.guild or msg.author.id not in owners():
            return False
        text = (msg.content or "").strip()
        in_voice_chat = isinstance(msg.channel, discord.VoiceChannel)
        mv = re.fullmatch(r"(?i)\s*[!/]?(?:voice|use voice|switch voice to)\s+([a-z_]+)\s*", text)
        if mv and (msg.guild.id in self.sessions or in_voice_chat):
            await self.set_voice(msg, mv.group(1).lower())
            return True
        kind, who = parse_command(text)
        if kind and not self.addressed(who, msg):
            return kind is not None and who is not None     # named another bot: not ours, stay quiet
        if kind == "join":
            target = msg.channel if in_voice_chat else getattr(msg.author.voice, "channel", None)
            if not target:
                await msg.reply("hop into a voice channel first, or type `join` in its chat")
                return True
            await self.join(target, msg.channel)
            return True
        if kind == "leave" and msg.guild.id in self.sessions:
            await self.leave(msg.guild.id, say_bye=True)
            return True
        s = self.sessions.get(msg.guild.id)
        if s and text:
            cmd, arg = music.parse(text, self.names(), music_on=self.music_on(s))
            if cmd and (in_voice_chat or re.match(r"\s*[!/]", text)):
                asyncio.create_task(self.music_cmd(s, cmd, arg, typed=True))
                return True
        if s and in_voice_chat and msg.channel.id == s.vc.channel.id and text:
            asyncio.create_task(self.respond(s, msg.author.display_name, text, typed=True))
            return True
        return False

    async def join(self, channel: discord.VoiceChannel, reply_to):
        old = self.sessions.get(channel.guild.id)
        if old and old.vc.is_connected():
            if old.vc.channel.id == channel.id:
                await reply_to.send("i'm already here, just talk")
                return
            await self.leave(channel.guild.id)
        vc = await channel.connect(cls=voice_recv.VoiceRecvClient, self_deaf=False)
        s = Session(vc, channel)
        vc.listen(s.sink)
        self.sessions[channel.guild.id] = s
        s.task = asyncio.create_task(self.monitor(s))
        print(f"[voice] joined #{channel.name}", flush=True)
        await self.speak(s, "Hey, I'm here.")

    async def leave(self, guild_id, say_bye=False):
        s = self.sessions.pop(guild_id, None)
        if not s:
            return
        if s.task:
            s.task.cancel()
        try:
            s.music.stop()
        except Exception:
            pass
        try:
            if say_bye and s.vc.is_connected():
                await self.speak(s, "Okay, talk soon.")
            s.vc.stop_listening()
        except Exception:
            pass
        await s.vc.disconnect(force=True)
        print("[voice] left", flush=True)

    async def set_voice(self, msg, name):
        names = ", ".join(sorted(speech.PIPER_VOICES))
        if name not in speech.PIPER_VOICES:
            await msg.reply(f"don't have a voice called `{name}`. try: {names}")
            return
        try:
            await asyncio.get_running_loop().run_in_executor(None, speech.ensure_voice, name)
        except Exception as e:                                 # noqa: BLE001
            await msg.reply(f"couldn't fetch that voice: {e}")
            return
        cfg = _cfg()
        cfg.setdefault("voice", {})["tts"] = name
        (HOME / "config.json").write_text(json.dumps(cfg, indent=2))
        s = self.sessions.get(msg.guild.id)
        if s:
            await self.speak(s, "Okay, how's this one?")
        else:
            await msg.reply(f"voice set to `{name}`")

    def names(self):
        u = self.user
        out = {"bot"} if u else set()
        if u:
            out |= {u.name.lower(), (u.display_name or u.name).lower()}
        out |= {n.lower() for n in voice_cfg().get("names", [])}
        return out

    def is_default(self):
        """Plain `join` (no name) is answered only by the server's default voice bot."""
        return bool(voice_cfg().get("default", True))   # set false on extra bots sharing a server

    def addressed(self, who, msg):
        if who is None:
            mentioned = self.user in getattr(msg, "mentions", [])
            return mentioned or self.is_default()
        if who == "bot":
            return self.user in getattr(msg, "mentions", [])
        return who in self.names()

    async def on_voice_state_update(self, member, before, after):
        s = self.sessions.get(member.guild.id)
        if s and self.user and member.id == self.user.id and after.channel is None:
            self.sessions.pop(member.guild.id, None)     # kicked / disconnected
            return
        # optional auto-join: the default voice bot follows the owner into a voice channel
        if (voice_cfg().get("autojoin") and self.is_default() and member.id in owners()
                and after.channel and (before.channel is None or before.channel.id != after.channel.id)
                and member.guild.id not in self.sessions):
            try:
                await self.join(after.channel, after.channel)
            except Exception as e:                       # noqa: BLE001
                log.warning("auto-join failed: %s", e)

    # ---------------------------------------------------------------- loop
    async def monitor(self, s: Session):
        ticks = 0
        while True:
            await asyncio.sleep(0.25)
            ticks += 1
            if ticks % 40 == 0:
                print(f"[voice] audio stats {dave.stats} buffering={list(s.sink.buf)}", flush=True)
            humans = [m for m in s.vc.channel.members if not m.bot]
            if not humans:
                s.alone_since = s.alone_since or time.time()
                if time.time() - s.alone_since > IDLE_LEAVE:
                    asyncio.create_task(self.leave(s.vc.guild.id))
                    return
                continue
            s.alone_since = None
            for uid, pcm in s.sink.take_finished():
                member = s.vc.guild.get_member(uid)
                name = member.display_name if member else "you"
                text = await asyncio.get_running_loop().run_in_executor(None, speech.transcribe, pcm)
                print(f"[voice] heard {name} ({len(pcm)/192000:.1f}s): {text!r}", flush=True)
                if not text:
                    continue
                cmd, arg = music.parse(text, self.names(), music_on=self.music_on(s))
                if cmd:
                    asyncio.create_task(self.music_cmd(s, cmd, arg, who=name, heard=text))
                elif self.music_on(s) and not self.called_by_name(text):
                    print("[voice] (music on, not addressed: ignored)", flush=True)
                else:
                    asyncio.create_task(self.respond(s, name, text))

    async def respond(self, s: Session, who: str, text: str, typed=False):
        """Fast conversational reply now; real work goes to parallel workers."""
        async with s.talk_lock:
            if not typed:
                await self._echo(s, f"🎙️ **{who}:** {text}")
            s.history.append(("them", f"{who}: {text}"))
            d = await asyncio.get_running_loop().run_in_executor(None, self.talk, s, who)
            say, task, label = d.get("say", ""), d.get("task", ""), d.get("label", "")
            if say:
                s.history.append(("me", say))
            s.history[:] = s.history[-40:]
        mc = str(d.get("music") or "").strip()
        if mc:
            cmd, arg = music.parse(mc, music_on=True)
            if cmd:
                asyncio.create_task(self.music_cmd(s, cmd, arg, quiet_ack=bool(say)))
        if task:
            self.start_task(s, task, label or task[:40])
        if say:
            await self._echo(s, f"🔊 **{self.client.user.display_name if self.client.user else 'claude'}:** {say}")
            await self.speak(s, say)

    def talk(self, s: Session, who: str) -> dict:
        """The conversational brain: quick model, call context + task board → {say, task, label}."""
        me = self.client.user.display_name if self.client.user else "Ginji"
        lines = []
        for r, t in s.history[-24:]:
            lines.append({"them": "", "me": f"{me}: ", "event": "[event] "}[r] + t)
        now = time.time()
        running = [f"- #{tid} {t['label']} (running {int(now - t['t0'])}s)" for tid, t in s.tasks.items()] or ["(none)"]
        finished = [f"- {lab}: {res}" for lab, res in s.finished[-6:]] or ["(none)"]
        prompt = ("CALL SO FAR (most recent last):\n" + "\n".join(lines)
                  + "\n\nRUNNING TASKS:\n" + "\n".join(running)
                  + "\n\nFINISHED TASKS:\n" + "\n".join(finished)
                  + "\n\nYour JSON reply to the last thing they said:")
        try:
            r = subprocess.run([CLAUDE, "-p", prompt, "--append-system-prompt",
                                TALK_SYSTEM.format(me=me, owner=who), "--model", TALK_MODEL,
                                "--setting-sources", "local", "--strict-mcp-config"],     # fast start: no MCP/plugins
                               capture_output=True, text=True, timeout=60)
            out = (r.stdout or "").strip()
        except subprocess.TimeoutExpired:
            out = ""
        m = re.search(r"\{.*\}", out, re.S)
        try:
            d = json.loads(m.group(0)) if m else {}
        except Exception:
            d = {}
        if not d:
            d = {"say": spoken(out) if out else "Sorry, I lost that for a second. Say it again?", "task": "", "label": ""}
        d["say"] = re.sub(r"[*_`#>]+", "", str(d.get("say") or "")).replace("\u2014", ", ").strip()
        return d

    def start_task(self, s: Session, task: str, label: str):
        if len(s.tasks) >= MAX_WORKERS:
            asyncio.create_task(self.speak(s, "I've got a few things running already, I'll start that as soon as one finishes."))
        s.seq += 1
        tid = s.seq
        s.tasks[tid] = {"label": label, "t0": time.time(), "job": None}
        s.history.append(("event", f"started task #{tid}: {label}"))
        s.tasks[tid]["job"] = asyncio.create_task(self.run_task(s, tid, task, label))

    async def run_task(self, s: Session, tid: int, task: str, label: str):
        """A parallel worker: forks the main mindpalace session (same memory/tools, lock-free)."""
        slots = getattr(self, "_slots", None) or asyncio.Semaphore(MAX_WORKERS)
        self._slots = slots
        status = None
        try:
            status = await s.text.send(f"🛠️ **working** · {label}")
        except Exception:
            pass

        reply = None
        async with slots:
            try:
                from .. import config as mpcfg
                from ..core import brain
                sid = brain.current_session_id(None)
                if sid:
                    reply = await brain.ask_resumed(BG_TASK + task, sid, timeout=mpcfg.agent_job_timeout())
                else:
                    reply = await brain.ask_async(BG_TASK + task, [], system=None)
            except Exception as e:                             # noqa: BLE001
                log.warning("voice task failed: %s", e)
                reply = f"That one hit an error: {e}"
        dur = int(time.time() - s.tasks.get(tid, {}).get("t0", time.time()))
        s.tasks.pop(tid, None)
        reply = (reply or "Done, but it came back empty.").strip()
        short = spoken(reply, limit=260)
        s.finished.append((label, short))
        s.finished[:] = s.finished[-10:]
        s.history.append(("event", f"task #{tid} finished ({label}): {short}"))
        try:
            if status:
                await status.edit(content=f"✅ **done** · {label} · {dur}s")
            for i in range(0, len(reply), 1900):
                await s.text.send(reply[i:i + 1900])
        except Exception:
            pass
        if s.vc.is_connected():
            await self.speak(s, short)

    def think(self, history, owner):
        convo = "\n".join(("YOU" if r == "me" else "THEM") + f": {t}" for r, t in history)
        prompt = f"Live voice conversation so far (most recent last):\n{convo}\n\nYour spoken reply:"
        try:
            r = subprocess.run([CLAUDE, "-p", prompt, "--append-system-prompt", SYSTEM.format(owner=owner),
                                "--model", MODEL], capture_output=True, text=True, timeout=90)
        except subprocess.TimeoutExpired:
            return None
        out = (r.stdout or "").strip()
        if r.returncode != 0 or not out:
            return None
        out = re.sub(r"[*_`#>]+", "", out)            # no markdown in speech
        return out.replace("—", ", ")

    async def speak(self, s: Session, text: str):
        if not text or not s.vc.is_connected():
            return
        gen = s.speech_gen
        async with s.speak_lock:
            if gen != s.speech_gen:             # they cut in after this was queued: drop it
                return
            await self._speak_now(s, text)

    async def _speak_now(self, s: Session, text: str):
        path = await asyncio.get_running_loop().run_in_executor(None, speech.synth, text)
        if s.music.active:                     # music on: mix speech on top, music ducks then comes back
            s.sink.muted = True
            try:
                await s.music.say_over(path)
            except Exception as e:             # noqa: BLE001
                log.warning("speak over music failed: %s", e)
            finally:
                s.sink.clear()
                s.sink.muted = False
                try:
                    os.remove(path)
                except OSError:
                    pass
            return
        done = asyncio.Event()
        barge = asyncio.Event()
        loop = asyncio.get_running_loop()
        s.sink.clear()
        s.sink.barged, s.sink.barge_frames = False, 0
        s.sink.loop, s.sink.on_barge = loop, barge.set
        s.sink.muted = True
        try:
            s.vc.play(discord.FFmpegPCMAudio(path), after=lambda e: loop.call_soon_threadsafe(done.set))
            waiters = {asyncio.ensure_future(done.wait()), asyncio.ensure_future(barge.wait())}
            _, pending = await asyncio.wait(waiters, timeout=120, return_when=asyncio.FIRST_COMPLETED)
            for w in pending:
                w.cancel()
            if barge.is_set():                  # owner started talking: stop and listen
                if s.vc.is_playing():
                    s.vc.stop()
                s.speech_gen += 1
                s.history.append(("event", "you got cut off mid-sentence because they started talking; "
                                           "respond to what they say next, don't repeat what you were saying"))
                print("[voice] barge-in: stopped talking, listening", flush=True)
        except Exception as e:
            log.warning("playback failed: %s", e)
        finally:
            barged = s.sink.barged
            s.sink.on_barge = None
            if not barged:
                await asyncio.sleep(0.3)
                s.sink.clear()                  # whatever came in was noise / echo, not a cut-in
            s.sink.muted = False
            s.sink.barged = False
            try:
                os.remove(path)
            except OSError:
                pass

    # ---------------------------------------------------------------- music
    @staticmethod
    def music_on(s: Session) -> bool:
        m = s.music
        return bool(m.now or m.queue or m.loading or m.active)

    def called_by_name(self, text: str) -> bool:
        first = re.sub(r"^(hey|hi|ok|okay|yo)\s+", "", (text or "").lower().strip())
        return any(first.startswith(n) for n in self.names() if n and n != "bot")

    async def music_cmd(self, s: Session, cmd: str, arg, who="", heard="", typed=False, quiet_ack=False):
        m = s.music
        if heard:
            await self._echo(s, f"🎙️ **{who}:** {heard}")
        if cmd == "play":
            if not quiet_ack:
                await self.speak(s, "Finding it." if arg else "Putting something chill on.")
            try:
                t = await m.play(arg)
            except Exception as e:                     # noqa: BLE001
                log.warning("music play failed: %s", e)
                await self._echo(s, f"❌ couldn't play `{arg or 'music'}`: {e}")
                await self.speak(s, "Couldn't find that one, sorry.")
                return
            mins = f" ({int(t['duration'] // 60)}:{int(t['duration'] % 60):02d})" if t.get("duration") else ""
            await self._echo(s, ("➕ **queued** · " if t["queued"] else "🎵 **playing** · ")
                             + f"[{t['title']}](<{t['page']}>){mins}")
            s.history.append(("event", ("queued " if t["queued"] else "now playing ") + t["title"]))
            short = re.sub(r"\s*[\[(].*?[\])]", "", t["title"]).strip()[:80] or "it"
            await self.speak(s, f"Added {short} to the queue." if t["queued"] else f"Here's {short}.")
        elif cmd == "pause":
            m.pause()
            await self._echo(s, "⏸ paused")
        elif cmd == "resume":
            m.resume()
            await self._echo(s, "▶️ resumed")
        elif cmd == "skip":
            nxt = m.queue[0]["title"] if m.queue else None
            m.skip()
            await self._echo(s, f"⏭ skipped" + (f" → {nxt}" if nxt else " (queue empty)"))
        elif cmd == "stop":
            m.stop()
            await self._echo(s, "⏹ music stopped")
            s.history.append(("event", "music stopped"))
        elif cmd == "queue":
            await self._echo(s, "🎶 " + m.listing())
            await self.speak(s, f"This is {m.now['title']}." if m.now else "Nothing's playing.")
        elif cmd == "volume":
            v = m.volume + 0.15 if arg == "+" else m.volume - 0.15 if arg == "-" else int(arg) / 100
            m.set_volume(v)
            await self._echo(s, f"🔊 volume {int(m.volume * 100)}%")

    async def _echo(self, s: Session, line: str):
        try:
            await s.text.send(line[:1900])
        except Exception:
            pass


def _load_opus():
    if discord.opus.is_loaded():
        return
    for p in ("/opt/homebrew/lib/libopus.dylib", "/usr/local/lib/libopus.dylib", "libopus.so.0"):
        try:
            discord.opus.load_opus(p)
            return
        except Exception:
            continue
    raise RuntimeError("libopus not found (brew install opus / apt install libopus0)")
