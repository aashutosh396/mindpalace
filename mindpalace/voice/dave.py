"""DAVE (Discord end-to-end voice encryption) support for receiving audio.

discord.py >= 2.7 negotiates DAVE and encrypts what we SEND (via the `davey` library), but
discord-ext-voice-recv only strips the transport layer, so incoming frames are still DAVE
ciphertext. This patch adds the missing step: after transport decryption, pass each opus frame
through the session's `DaveSession.decrypt(user_id, AUDIO, frame)`.

Frames we can't decrypt yet (speaker not mapped, key not ready, epoch transition) become opus
silence instead of ciphertext, and a bad frame can never kill voice-recv's packet router.
"""
import logging
import threading

log = logging.getLogger("mindpalace.voice.dave")
_patched = False
SILENCE = b"\xf8\xff\xfe"
stats = {"dave_ok": 0, "dave_fail": 0, "no_user": 0, "plain": 0, "opus_err": 0}
_slock = threading.Lock()


def _count(k):
    with _slock:
        stats[k] += 1


def patch():
    global _patched
    if _patched:
        return
    try:
        import davey
    except Exception:
        log.warning("davey not installed: E2EE voice channels can't be heard")
        return
    import discord
    from discord.ext.voice_recv import reader, opus as vr_opus

    orig_init = reader.AudioReader.__init__

    def init(self, sink, voice_client, *, after=None):
        orig_init(self, sink, voice_client, after=after)
        raw = self.decryptor.decrypt_rtp

        def decrypt_rtp(packet):
            data = raw(packet)
            if data == SILENCE:
                return data
            st = getattr(voice_client, "_connection", None)
            sess = getattr(st, "dave_session", None)
            if not sess or not getattr(st, "dave_protocol_version", 0):
                _count("plain")
                return data
            uid = voice_client._get_id_from_ssrc(packet.ssrc)
            if uid is None:
                _count("no_user")
                return SILENCE
            try:
                out = sess.decrypt(int(uid), davey.MediaType.audio, bytes(data))
                _count("dave_ok")
                return out
            except Exception as e:
                _count("dave_fail")
                if stats["dave_fail"] % 200 == 1:
                    log.warning("dave decrypt failed for %s (ready=%s): %s", uid, getattr(sess, "ready", "?"), e)
                return SILENCE

        self.decryptor.decrypt_rtp = decrypt_rtp

    reader.AudioReader.__init__ = init

    # never let one corrupt frame kill the router thread
    orig_decode = vr_opus.PacketDecoder._decode_packet

    def safe_decode(self, packet):
        try:
            return orig_decode(self, packet)
        except discord.opus.OpusError:
            _count("opus_err")
            return packet, b"\x00" * 3840     # 20 ms of stereo silence
    vr_opus.PacketDecoder._decode_packet = safe_decode

    _patch_transitions(davey)
    _patched = True


def _patch_transitions(davey):
    """discord.py 2.7.1 processes MLS commits/welcomes but never tells the DaveSession to
    prepare/execute the transition ("in the future, the session should be signaled too"), so
    the new keys are never switched on: we can't decrypt anyone and nobody can decrypt us.
    Signal the session the way the DAVE protocol (opcodes 21/22/29/30) expects."""
    import struct
    from discord import gateway, voice_state

    ws_cls = gateway.DiscordVoiceWebSocket
    st_cls = voice_state.VoiceConnectionState

    def _prep(sess, tid, version):
        try:
            sess.prepare_transition(tid, version)
        except Exception as e:
            log.debug("prepare_transition(%s) skipped: %s", tid, e)

    def _exec(sess, tid):
        try:
            ok = sess.execute_transition(tid)
            log.info("DAVE transition %s executed=%s ready=%s", tid, ok, getattr(sess, "ready", "?"))
        except Exception as e:
            log.debug("execute_transition(%s) skipped: %s", tid, e)

    orig_bin = ws_cls.received_binary_message

    async def received_binary_message(self, msg):
        await orig_bin(self, msg)
        state = self._connection
        sess = state.dave_session
        if not sess or len(msg) < 5:
            return
        op = msg[2]
        if op in (ws_cls.MLS_ANNOUNCE_COMMIT_TRANSITION, ws_cls.MLS_WELCOME):
            tid = struct.unpack_from(">H", msg, 3)[0]
            _prep(sess, tid, state.dave_protocol_version)
            if tid == 0:                     # 0 = apply immediately, no execute op will follow
                _exec(sess, 0)

    orig_exec = st_cls._execute_transition

    async def _execute_transition(self, transition_id):
        version = self.dave_pending_transitions.get(transition_id, self.dave_protocol_version)
        await orig_exec(self, transition_id)
        sess = self.dave_session
        if sess:
            _prep(sess, transition_id, version)   # no-op if already prepared
            _exec(sess, transition_id)

    ws_cls.received_binary_message = received_binary_message
    st_cls._execute_transition = _execute_transition
