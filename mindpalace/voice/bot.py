"""Standalone voice bot: runs ONLY the voice feature on the main bot token.

Use this when the full mindpalace daemon isn't running on this machine. When the daemon runs,
its Discord gateway attaches the same VoiceManager itself (and skips if this is running).
"""
import logging
import os

import discord

from .manager import HOME, VoiceManager, owners

PIDFILE = HOME / "state" / "voice_standalone.pid"


class VoiceBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        super().__init__(intents=intents)
        self.voice = None

    async def on_ready(self):
        if self.voice is None:
            self.voice = VoiceManager(self)
        print(f"[voice] ready as {self.user}; owners={sorted(owners())}", flush=True)

    async def on_message(self, msg):
        if self.voice:
            await self.voice.handle_message(msg)

    async def on_voice_state_update(self, member, before, after):
        if self.voice:
            await self.voice.on_voice_state_update(member, before, after)


def main():
    logging.basicConfig(level=os.getenv("MP_VOICE_LOG", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("discord.ext.voice_recv").setLevel(logging.WARNING)
    token = (HOME / "secrets" / "bot_main.token").read_text().strip()
    PIDFILE.parent.mkdir(parents=True, exist_ok=True)
    PIDFILE.write_text(str(os.getpid()))
    try:
        VoiceBot().run(token, log_handler=None)
    finally:
        try:
            PIDFILE.unlink()
        except OSError:
            pass
