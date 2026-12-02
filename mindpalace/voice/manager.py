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

from . import dave, speech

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


class Listener(voice_recv.AudioSink):
    """Collects PCM per speaker; a monitor task cuts utterances on silence."""

    def __init__(self, owner_ids):
        super().__init__()
        self.owners = owner_ids
        self.buf = {}       # user_id -> bytearray
        self.last = {}      # user_id -> last packet time
        self.lock = threading.Lock()
        self.muted = False  # True while we're talking (no barge-in for now)

    def wants_opus(self):
        return False

    def write(self, user, data):
        if user is None or self.muted or user.id not in self.owners or not data.pcm:
            return
        with self.lock:
            self.buf.setdefault(user.id, bytearray()).extend(data.pcm)
            self.last[user.id] = time.time()

    def take_finished(self):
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
        self.history = []
        self.task = None
        self.busy = asyncio.Lock()
        self.alone_since = None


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
        await self.speak(s, "Hey! I'm here. Go ahead, I'm listening.")

    async def leave(self, guild_id, say_bye=False):
        s = self.sessions.pop(guild_id, None)
        if not s:
            return
        if s.task:
            s.task.cancel()
        try:
            if say_bye and s.vc.is_connected():
                await self.speak(s, "Okay, talk soon.")
            s.vc.stop_listening()
        except Exception:
            pass
        await s.vc.disconnect(force=True)
        print("[voice] left", flush=True)

    def names(self):
        u = self.user
        out = {"bot"} if u else set()
        if u:
            out |= {u.name.lower(), (u.display_name or u.name).lower()}
        out |= {n.lower() for n in voice_cfg().get("names", [])}
        return out

    def is_default(self):
        """Plain `join` (no name) is answered only by the server's default voice bot."""
        return bool(voice_cfg().get("default", False))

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
                if text:
                    asyncio.create_task(self.respond(s, name, text))

    async def respond(self, s: Session, who: str, text: str, typed=False):
        async with s.busy:
            if not typed:
                await self._echo(s, f"🎙️ **{who}:** {text}")
            s.history.append(("them", f"{who}: {text}"))
            work = asyncio.create_task(self.think_palace(s, who, text))
            done, _ = await asyncio.wait({work}, timeout=4.0)
            if not done:                                   # real work is happening: don't go silent
                await self.speak(s, "On it.")
            reply = await work
            if not reply:
                reply = "Sorry, my brain glitched for a second. Say that again?"
            s.history.append(("me", reply))
            s.history[:] = s.history[-24:]
            said = spoken(reply)
            await self._echo(s, f"🔊 **{self.client.user.display_name if self.client.user else 'claude'}:** {reply}")
            await self.speak(s, said)

    async def think_palace(self, s: Session, who: str, text: str):
        """The SAME pipeline as the home channel: mindpalace's main brain (daily session, vault
        memory, tools, skills, actions). Falls back to a bare `claude -p` if the brain can't load."""
        try:
            from ..core import brain
        except Exception as e:                             # noqa: BLE001
            log.warning("mindpalace brain unavailable (%s); bare claude fallback", e)
            return await asyncio.get_running_loop().run_in_executor(None, self.think, s.history, who)
        chips, status = [], {"msg": None}

        async def on_progress(line):
            if line[:1] not in ("⚡", "📚"):
                return
            chips.append(line)
            body = "\n".join(f"> {c}" for c in chips[-8:])
            try:
                if status["msg"] is None:
                    status["msg"] = await s.text.send(body[:1900])
                else:
                    await status["msg"].edit(content=body[:1900])
            except Exception:
                pass

        prompt = VOICE_TURN.format(who=who) + text
        try:
            return await brain.ask_async_streaming(prompt, [], on_progress, system=None, permissions="full",
                                                   model=MODEL or None)
        except Exception as e:                             # noqa: BLE001
            log.warning("brain turn failed: %s", e)
            return None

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
        if not s.vc.is_connected():
            return
        path = await asyncio.get_running_loop().run_in_executor(None, speech.synth, text)
        done = asyncio.Event()
        loop = asyncio.get_running_loop()
        s.sink.muted = True
        s.sink.clear()
        try:
            s.vc.play(discord.FFmpegPCMAudio(path), after=lambda e: loop.call_soon_threadsafe(done.set))
            await asyncio.wait_for(done.wait(), timeout=120)
        except Exception as e:
            log.warning("playback failed: %s", e)
        finally:
            await asyncio.sleep(0.3)
            s.sink.clear()
            s.sink.muted = False
            try:
                os.remove(path)
            except OSError:
                pass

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
    raise SystemExit("libopus not found (brew install opus)")
