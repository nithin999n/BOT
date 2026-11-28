"""
Phone mic: you talk into the phone and your voice comes out of the laptop.

The phone streams raw audio (16-bit mono PCM) as binary WebSocket frames. Two ways to use it:
* "speaker": your voice plays on the laptop's speakers (talk to people in the room, announce "dinner!" etc.)
* "mic":     your voice goes into the free VB-CABLE virtual cable, so apps like Google Meet, Zoom, Discord or
             the voice recorder can use the phone as the laptop's microphone (pick "CABLE Output" as the mic there).

A small jitter buffer keeps the sound smooth over Wi-Fi without building up a delay.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("bot.phone_mic")

CABLE_NAMES = ("cable input",)   # VB-Audio Virtual Cable (free): https://vb-audio.com/Cable/
START_MS = 90                    # wait for this much audio before playing (smooths out Wi-Fi hiccups)
MAX_MS = 450                     # never lag behind more than this: drop the oldest audio


def _devices():
    import sounddevice as sd
    try:
        apis = sd.query_hostapis()
        devs = sd.query_devices()
    except Exception as exc:
        log.info("No audio devices: %s", exc)
        return [], []
    return apis, devs


def find_cable() -> int | None:
    """Index of the VB-CABLE playback device (prefers the MME version, which accepts any sample rate)."""
    apis, devs = _devices()
    best = None
    for i, d in enumerate(devs):
        if d.get("max_output_channels", 0) < 1:
            continue
        if not d.get("name", "").lower().startswith(CABLE_NAMES):
            continue
        api = apis[d["hostapi"]]["name"] if apis else ""
        if api == "MME":
            return i
        if best is None:
            best = i
    return best


def has_cable() -> bool:
    try:
        return find_cable() is not None
    except Exception:
        return False


class PhoneMic:
    def __init__(self):
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._stream = None
        self._playing = False
        self.owner = None           # the phone session that is talking
        self.mode = ""
        self.rate = 16000
        self.gain = 1.0
        self.last_audio = 0.0       # time.time() of the last packet

    @property
    def on(self) -> bool:
        return self._stream is not None

    @property
    def talking(self) -> bool:
        return self.on and time.time() - self.last_audio < 0.6

    def start(self, owner, mode: str, rate: int = 16000) -> tuple[bool, str]:
        """Open the laptop's speakers (or the virtual mic cable). Returns (ok, message)."""
        import sounddevice as sd
        mode = "mic" if mode == "mic" else "speaker"
        rate = int(rate) if int(rate) in (8000, 16000, 22050, 24000, 44100, 48000) else 16000
        self.stop()
        device = None
        if mode == "mic":
            device = find_cable()
            if device is None:
                return False, ("To use your phone as the laptop's microphone, install the free VB-CABLE "
                               "(vb-audio.com/Cable) on the PC once, then try again.")
        try:
            stream = sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16", device=device,
                                        blocksize=int(rate * 0.02), latency="low", callback=self._callback)
            stream.start()
        except Exception as exc:
            log.warning("Phone mic: can't open audio output: %s", exc)
            return False, f"Can't play sound on the laptop ({exc})"
        with self._lock:
            self._buf.clear()
            self._playing = False
        self._stream, self.owner, self.mode, self.rate = stream, owner, mode, rate
        log.info("Phone mic on (%s, %d Hz)", mode, rate)
        if mode == "mic":
            return True, "Your phone is the laptop's mic now 🎙️ In Meet / Zoom / Discord pick \"CABLE Output\" as the microphone."
        return True, "Talk! Your voice is coming out of the laptop 🔊"

    def feed(self, owner, data: bytes) -> None:
        if owner is not self.owner or self._stream is None or not data:
            return
        if len(data) % 2:
            data = data[:-1]
        if self.gain != 1.0:
            try:
                import numpy as np
                a = np.frombuffer(data, dtype=np.int16).astype(np.float32) * self.gain
                data = np.clip(a, -32768, 32767).astype(np.int16).tobytes()
            except Exception:
                pass
        max_bytes = int(self.rate * MAX_MS / 1000) * 2
        with self._lock:
            self._buf += data
            if len(self._buf) > max_bytes:  # fell behind (Wi-Fi burst): skip ahead
                del self._buf[:len(self._buf) - int(self.rate * START_MS / 1000) * 2]
        self.last_audio = time.time()

    def _callback(self, outdata, frames, _time, _status):
        need = frames * 2
        with self._lock:
            if not self._playing and len(self._buf) >= int(self.rate * START_MS / 1000) * 2:
                self._playing = True
            if self._playing and len(self._buf) >= need:
                outdata[:] = bytes(self._buf[:need])
                del self._buf[:need]
                return
            if self._playing and self._buf:  # ran dry: play what's left, then wait to refill
                n = len(self._buf)
                outdata[:n] = bytes(self._buf)
                outdata[n:] = b"\x00" * (need - n)
                self._buf.clear()
            else:
                outdata[:] = b"\x00" * need
            self._playing = False

    def set_gain(self, value) -> None:
        try:
            self.gain = max(0.5, min(4.0, float(value)))
        except (TypeError, ValueError):
            pass

    def stop(self, owner=None) -> None:
        if owner is not None and owner is not self.owner:
            return
        stream, self._stream, self.owner = self._stream, None, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
            log.info("Phone mic off")
        with self._lock:
            self._buf.clear()
            self._playing = False


MIC = PhoneMic()
