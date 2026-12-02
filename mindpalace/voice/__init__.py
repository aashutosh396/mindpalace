"""mindpalace voice — talk with your agent in a Discord voice channel.

Type `join` in a voice channel's text chat → the bot joins, listens, and answers out loud.
Type `leave` (or just walk out) → it leaves.

Pipeline: Discord voice (DAVE-encrypted) → local Whisper speech-to-text → `claude -p` →
macOS `say` text-to-speech → played back in the channel. Transcript is echoed to the text chat.

Run:   ~/.mindpalace/voice-venv/bin/python -m mindpalace.voice
Needs: pip install "mindpalace[voice]"  (discord.py[voice], discord-ext-voice-recv, faster-whisper)
       ffmpeg + libopus (brew install ffmpeg opus), macOS `say`.
"""
