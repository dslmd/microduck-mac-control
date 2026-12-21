"""Meta's Muse driving the duck: a text runner (Chat Completions tool loop) and a realtime voice link.

Both go through duck_bridge.tools, so the safety layer sees every command. Only one of them should
drive at a time; each exposes `busy` and the caller decides.
"""
from .audio import Audio, AudioUnavailable, NullAudio, open_default_audio
from .runner import MuseRunner, key_present
from .voice import MuseVoice

__all__ = ["Audio", "AudioUnavailable", "MuseRunner", "MuseVoice", "NullAudio", "key_present", "open_default_audio"]
