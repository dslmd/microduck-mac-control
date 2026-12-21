"""Microphone and speaker for the voice link: one tiny interface, a sounddevice version, and a silent one.

The voice protocol wants 16-bit PCM, mono, 24 kHz, sent at real-time pace in 40 ms frames. Everything
here speaks that format, so the voice client never converts anything.

sounddevice (and the PortAudio library under it) is an optional extra. It is imported only when a
real microphone is asked for, and a missing library becomes an AudioUnavailable with a message that
says what to install, never an ImportError deep inside the event loop.
"""
from __future__ import annotations

import asyncio
import collections
import threading

RATE = 24_000
FRAME_S = 0.040
FRAME_SAMPLES = int(RATE * FRAME_S)  # 960
FRAME_BYTES = FRAME_SAMPLES * 2  # PCM16 mono: 1920
SILENCE = bytes(FRAME_BYTES)
# The mic queue holds at most this many frames. If the sender falls behind, old speech is dropped
# rather than sent late in a burst (the server cuts the link when audio arrives faster than real time).
# The sender takes one frame per 40 ms tick, so a backlog never drains by itself: every frame in the
# queue is latency added to every later word. Kept small, and trimmed in take_frame.
MIC_QUEUE_FRAMES = 3  # 120 ms
# More than this many frames waiting means the loop stalled; drop all but the newest one.
MIC_BACKLOG_FRAMES = 2
# The speaker buffer holds at most this much; anything beyond is dropped from the oldest end.
SPEAKER_MAX_BYTES = RATE * 2 * 30  # 30 s


class AudioUnavailable(RuntimeError):
    """No usable microphone or speaker. The message says why and what to do."""


class Audio:
    """What the voice client needs from a sound device.

    read_frame: one 40 ms frame (FRAME_BYTES of PCM16 mono 24 kHz) if one is ready, else None. It must
    not wait for the next frame: the voice client owns the pace and sends silence on None.
    write: queue PCM16 mono 24 kHz for playback. flush: drop whatever has not been played yet (the
    person started talking). close: release the device.
    """

    async def read_frame(self) -> bytes | None:
        raise NotImplementedError

    def write(self, pcm: bytes) -> None:
        raise NotImplementedError

    def flush(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError


class NullAudio(Audio):
    """No device: the mic is silent and what is played is kept, for tests."""

    def __init__(self, frames: list[bytes] | None = None):
        self.frames = collections.deque(frames or [])
        self.played = bytearray()
        self.flushes = 0
        self.closed = False

    async def read_frame(self) -> bytes | None:
        return self.frames.popleft() if self.frames else None

    def write(self, pcm: bytes) -> None:
        self.played.extend(pcm)

    def flush(self) -> None:
        self.flushes += 1
        self.played.clear()

    async def close(self) -> None:
        self.closed = True


def take_frame(queue: "collections.deque[bytes]") -> bytes | None:
    """The next mic frame. After a stall, the older waiting frames are dropped so latency goes back to
    one frame; losing a few tens of ms of sound is better than hearing every later word late."""
    if len(queue) > MIC_BACKLOG_FRAMES:
        while len(queue) > 1:
            queue.popleft()
    return queue.popleft() if queue else None


def _fit(frame: bytes) -> bytes:
    """Exactly one frame long: PortAudio may hand over a different block size than asked."""
    if len(frame) >= FRAME_BYTES:
        return frame[:FRAME_BYTES]
    return frame + bytes(FRAME_BYTES - len(frame))


class SoundDeviceAudio(Audio):
    """The default microphone and speaker through sounddevice.

    PortAudio calls the stream callbacks on its own thread. The mic callback hands frames to the event
    loop with call_soon_threadsafe; the speaker callback reads a byte buffer under a lock. Nothing in
    here blocks the event loop.
    """

    def __init__(self) -> None:
        try:
            import sounddevice as sd  # optional extra: `uv sync --extra voice`
        except ImportError:
            raise AudioUnavailable(
                "voice needs the sounddevice package, which is not installed. Install it with `uv sync --extra voice`."
            ) from None
        except OSError as exc:  # sounddevice is there but the PortAudio library is not
            raise AudioUnavailable(
                f"voice needs the PortAudio library ({exc}). On a Mac: `brew install portaudio`; on Debian/Ubuntu: `apt install libportaudio2`."
            ) from None
        self._loop = asyncio.get_running_loop()
        self._mic: collections.deque[bytes] = collections.deque(maxlen=MIC_QUEUE_FRAMES)
        self._out = bytearray()
        self._lock = threading.Lock()
        self._input = self._output = None
        try:
            self._input = sd.RawInputStream(
                samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME_SAMPLES, callback=self._on_mic
            )
            self._output = sd.RawOutputStream(
                samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME_SAMPLES, callback=self._on_speaker
            )
            self._input.start()
            self._output.start()
        except Exception as exc:  # noqa: BLE001 - PortAudioError and friends; the text is what matters
            self._close_streams()
            raise AudioUnavailable(
                f"could not open the microphone or speaker ({exc}). If this is a Mac, allow microphone access for this app "
                "in System Settings > Privacy & Security > Microphone, then start voice again."
            ) from None

    # PortAudio thread ──────────────────────────────────────────────────────────
    def _on_mic(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        data = bytes(indata)
        try:
            self._loop.call_soon_threadsafe(self._mic.append, _fit(data))
        except RuntimeError:  # the loop is closed; we are shutting down
            pass

    def _on_speaker(self, outdata, frames, time_info, status) -> None:  # noqa: ARG002
        need = len(outdata)
        with self._lock:
            chunk = bytes(self._out[:need])
            del self._out[:need]
        outdata[: len(chunk)] = chunk
        if len(chunk) < need:
            outdata[len(chunk):] = bytes(need - len(chunk))

    # event loop ────────────────────────────────────────────────────────────────
    async def read_frame(self) -> bytes | None:
        return take_frame(self._mic)

    def write(self, pcm: bytes) -> None:
        with self._lock:
            self._out.extend(pcm)
            if len(self._out) > SPEAKER_MAX_BYTES:
                del self._out[: len(self._out) - SPEAKER_MAX_BYTES]

    def flush(self) -> None:
        with self._lock:
            self._out.clear()

    def _close_streams(self) -> None:
        for stream in (self._input, self._output):
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:  # noqa: BLE001 - closing a broken device must not raise
                    pass
        self._input = self._output = None

    async def close(self) -> None:
        # stop() waits for the PortAudio thread to finish its current block (at most 40 ms).
        await asyncio.to_thread(self._close_streams)


def open_default_audio() -> Audio:
    """The machine's default mic and speaker, or AudioUnavailable with what to do. Call inside the loop."""
    return SoundDeviceAudio()
