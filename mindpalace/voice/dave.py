"""DAVE (Discord end-to-end voice encryption) support for receiving audio.

discord.py >= 2.7 negotiates DAVE and encrypts what we SEND (via the `davey` library), but
discord-ext-voice-recv only strips the transport layer, so incoming frames are still DAVE
ciphertext. This patch adds the missing step: after transport decryption, pass each opus frame
through the session's `DaveSession.decrypt(user_id, AUDIO, frame)`.
"""
import logging

log = logging.getLogger("mindpalace.voice.dave")
_patched = False
_SILENCE = b"\xf8\xff\xfe"


def patch():
    global _patched
    if _patched:
        return
    try:
        import davey
    except Exception:
        log.warning("davey not installed: E2EE voice channels can't be heard")
        return
    from discord.ext.voice_recv import reader

    orig_init = reader.AudioReader.__init__

    def init(self, sink, voice_client, *, after=None):
        orig_init(self, sink, voice_client, after=after)
        raw = self.decryptor.decrypt_rtp

        def decrypt_rtp(packet):
            data = raw(packet)
            st = getattr(voice_client, "_connection", None)
            sess = getattr(st, "dave_session", None)
            if not sess or not getattr(st, "dave_protocol_version", 0) or not getattr(sess, "ready", False):
                return data
            if data == _SILENCE:
                return data
            uid = voice_client._get_id_from_ssrc(packet.ssrc)
            if uid is None:
                return data
            try:
                return sess.decrypt(uid, davey.MediaType.audio, bytes(data))
            except Exception as e:      # transitions / passthrough frames
                log.debug("dave decrypt skipped for %s: %s", uid, e)
                return data

        self.decryptor.decrypt_rtp = decrypt_rtp

    reader.AudioReader.__init__ = init
    _patched = True
