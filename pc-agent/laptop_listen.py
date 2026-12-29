"""
Listen to the laptop from your phone: the laptop's microphone streams live to the BOT app
(at home over Wi-Fi, away over Tailscale).

* Audio: 16 kHz mono PCM16, sent as binary WebSocket frames that start with b"AU" (screen frames are
  JPEGs, which start with 0xFF 0xD8, so the phone can tell them apart).
* While someone is listening, the laptop is kept awake, and closing the lid does nothing (instead of
  sleeping) so it keeps listening with the lid shut. The old lid setting is put back as soon as
  listening stops - also after a crash (saved in config, restored on the next start).
"""
from __future__ import annotations

import asyncio
import ctypes
import logging
import subprocess

import numpy as np

from denoise import Denoiser

log = logging.getLogger("bot")

RATE = 16000
BLOCK = 960                 # 60 ms per frame
MAGIC = b"AU"
MAX_QUEUE = 12              # ~0.7 s; older audio is dropped so it stays live

ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_AWAYMODE_REQUIRED = 0x80000000, 0x00000001, 0x00000040
LID = ["SCHEME_CURRENT", "SUB_BUTTONS", "LIDACTION"]
NO_WINDOW = 0x08000000


def _powercfg(*args: str) -> str:
    return subprocess.run(["powercfg", *args], capture_output=True, text=True, timeout=10,
                          creationflags=NO_WINDOW).stdout


def lid_actions() -> tuple[int, int] | None:
    """(on charger, on battery): 0 do nothing, 1 sleep, 2 hibernate, 3 shut down."""
    try:
        out = _powercfg("/qh", *LID)
        ac = dc = None
        for line in out.splitlines():
            if "Current AC" in line:
                ac = int(line.split(":")[-1].strip(), 16)
            elif "Current DC" in line:
                dc = int(line.split(":")[-1].strip(), 16)
        return (ac, dc) if ac is not None and dc is not None else None
    except Exception as exc:
        log.warning("Couldn't read the lid setting: %s", exc)
        return None


def set_lid(ac: int, dc: int) -> bool:
    try:
        _powercfg("/setacvalueindex", *LID, str(int(ac)))
        _powercfg("/setdcvalueindex", *LID, str(int(dc)))
        _powercfg("/setactive", "SCHEME_CURRENT")
        return True
    except Exception as exc:
        log.warning("Couldn't change the lid setting: %s", exc)
        return False


_AWAKE: set[str] = set()  # who needs the laptop awake right now ("listen", "camera", "charging")


def stay_awake(reason: str, on: bool) -> None:
    """Keep the laptop from sleeping while anyone (listening, camera) still needs it.
    Call on the asyncio thread (the setting belongs to the thread that set it)."""
    (_AWAKE.add if on else _AWAKE.discard)(reason)
    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if _AWAKE else 0)
    if _AWAKE & {"listen", "camera"}:
        flags |= ES_AWAYMODE_REQUIRED
    if not ctypes.windll.kernel32.SetThreadExecutionState(flags) and _AWAKE:
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)


def default_mic() -> str:
    try:
        import sounddevice as sd
        return str(sd.query_devices(kind="input")["name"])
    except Exception:
        return ""


class LaptopListen:
    def __init__(self):
        self.owner = None          # the phone session that's listening
        self.gain = 1.0          # your volume on top of auto volume
        self.auto = True         # auto volume: quiet rooms get boosted, loud sounds don't blast
        self._agc = 3.0
        self.denoise = "normal"   # noise cancelling: off / normal / strong
        self._dn = Denoiser()
        self.keep_lid = True
        self._stream = None
        self._queue: asyncio.Queue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task | None = None
        self._ratio = 1.0          # device rate / 16000 (when the mic can't do 16 kHz itself)
        self.cfg: dict = {}
        self.save_cfg = lambda: None

    @property
    def on(self) -> bool:
        return self.owner is not None

    # -- lid + staying awake -------------------------------------------------------------------
    def restore_lid(self) -> None:
        old = self.cfg.pop("lid_restore", None)
        if old:
            if set_lid(*old):
                log.info("Lid setting restored (%s)", old)
            self.save_cfg()

    def _hold_lid(self) -> bool:
        if "lid_restore" in self.cfg:
            return True
        cur = lid_actions()
        if cur is None:
            return False
        if cur == (0, 0):
            return True
        self.cfg["lid_restore"] = list(cur)
        self.save_cfg()             # saved first, so a crash can't leave the lid stuck on "do nothing"
        if set_lid(0, 0):
            log.info("Lid: do nothing while listening (was %s)", cur)
            return True
        self.restore_lid()
        return False

    @staticmethod
    def _stay_awake(on: bool) -> None:
        stay_awake("listen", on)

    # -- start / stop (call on the asyncio loop) --------------------------------------------------
    async def start(self, owner, gain: float = 2.0, keep_lid: bool = True) -> tuple[bool, str]:
        import sounddevice as sd
        if self.owner is not None and self.owner is not owner:
            await self.stop(self.owner)  # only one listener at a time: the newest phone wins
        self.set_gain(gain)
        if self.owner is owner and self._stream is not None:
            self._set_lid(keep_lid)
            return True, "Listening 🎧"
        self._loop = asyncio.get_running_loop()
        self._queue = asyncio.Queue(maxsize=MAX_QUEUE)
        dev = sd.query_devices(kind="input")
        try:
            self._ratio = 1.0
            stream = sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=BLOCK,
                                       callback=self._callback)
        except Exception:
            rate = int(dev["default_samplerate"])
            self._ratio = rate / RATE
            try:
                stream = sd.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                           blocksize=int(BLOCK * self._ratio), callback=self._callback)
            except Exception as exc:
                log.warning("Laptop mic failed: %s", exc)
                return False, f"Couldn't open the laptop microphone ({exc}). Is it turned on in Windows settings?"
        self._stream = stream
        self.owner = owner
        stream.start()
        self._dn.reset()
        self._task = asyncio.create_task(self._sender(owner))
        self._stay_awake(True)
        self._set_lid(keep_lid)
        log.info("Listening to the laptop mic (%s) from the phone", dev["name"])
        return True, f"Listening to: {dev['name']}"

    def _set_lid(self, keep: bool) -> None:
        self.keep_lid = keep
        if keep:
            self._hold_lid()
        else:
            self.restore_lid()

    async def stop(self, owner=None) -> None:
        if owner is not None and owner is not self.owner:
            return
        was = self.owner is not None
        self.owner = None
        if self._task:
            self._task.cancel()
            self._task = None
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._stay_awake(False)
        self.restore_lid()
        if was:
            log.info("Stopped listening to the laptop mic")

    def set_gain(self, value) -> None:
        try:
            self.gain = max(0.25, min(6.0, float(value)))
        except (TypeError, ValueError):
            pass

    # -- audio -------------------------------------------------------------------------------------
    def _callback(self, indata, frames, _time, status) -> None:
        if self._loop is None or self._queue is None:
            return
        pcm = np.frombuffer(bytes(indata), dtype=np.int16).astype(np.float32)
        if self._ratio != 1.0:  # resample to 16 kHz
            n = int(len(pcm) / self._ratio)
            pcm = np.interp(np.linspace(0, len(pcm) - 1, n), np.arange(len(pcm)), pcm)
        if self.denoise != "off":  # noise cancelling (fan hiss, hum, mic hiss...)
            self._dn.set_mode(self.denoise)
            pcm = self._dn.process(pcm)
            if not len(pcm):
                return
        g = self.gain
        if self.auto:
            rms = float(np.sqrt(np.mean(pcm * pcm))) if len(pcm) else 0.0
            if rms > 120 or rms * self._agc > 2500:  # only real sounds move the volume; silence keeps it
                want = max(1.0, min(8.0, 2500.0 / (rms + 1.0)))
                # loud -> turn down at once; quiet -> turn up slowly
                self._agc = want if want < self._agc else self._agc + (want - self._agc) * 0.03
            g *= self._agc
        pcm = np.clip(pcm * g, -32768, 32767).astype("<i2").tobytes()
        self._loop.call_soon_threadsafe(self._put, pcm)

    def _put(self, pcm: bytes) -> None:
        q = self._queue
        if q is None:
            return
        if q.full():  # the phone's connection is slow: drop the oldest so it stays live
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        q.put_nowait(pcm)

    async def _sender(self, owner) -> None:
        q = self._queue
        try:
            while True:
                pcm = await q.get()
                await owner.ws.send(MAGIC + pcm)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.info("Listening stopped: %s", exc)
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.stop(owner)))


LISTEN = LaptopListen()
