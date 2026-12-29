"""
See the laptop's camera from your phone, live (at home over Wi-Fi, away over Tailscale).

* Video: JPEG frames sent as binary WebSocket frames that start with b"CM" (screen frames are plain
  JPEGs starting 0xFF 0xD8, laptop sound starts with b"AU"), so the phone can tell them apart.
* The next frame is only sent after the phone says it got the last one ("cam_ack"), so a slow
  connection gets fewer frames instead of a growing delay.
* Dark room? Night boost brightens the picture. Every frame gets the time stamped in the corner.
* The camera's own light turns on while it's streaming (Windows does that, it can't be hidden).
* Sound is the separate "listen" stream (laptop_listen.py); the phone turns it on with the camera.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

from laptop_listen import stay_awake

log = logging.getLogger("bot")

MAGIC = b"CM"
# quality: (capture width, capture height, sent width, JPEG quality, max frames per second)
QUALITY = {
    "low": (640, 480, 480, 50, 8),
    "medium": (640, 480, 640, 62, 12),
    "high": (1280, 720, 1280, 72, 15),
}


class LaptopCamera:
    def __init__(self):
        self.owner = None              # the phone session that's watching
        self.quality = "medium"
        self.night = True              # brighten dark pictures
        self.index = 0                 # which camera (0 = the built-in one)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._new = asyncio.Event()
        self._latest: bytes | None = None
        self._frame = None             # last raw frame (for the intruder photo while streaming)
        self._lock = threading.Lock()
        self.ack = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.name = ""

    @property
    def on(self) -> bool:
        return self.owner is not None

    def frame_copy(self):
        """The newest camera picture (BGR numpy array) while streaming, else None."""
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    # -- start / stop (call on the asyncio loop) --------------------------------------------------
    async def start(self, owner, quality: str = "medium", night: bool = True, index: int | None = None):
        if self.owner is not None and self.owner is not owner:
            await self.stop(self.owner)  # one viewer at a time: the newest phone wins
        self.night = bool(night)
        quality = quality if quality in QUALITY else "medium"
        if index is not None:
            self.index = max(0, int(index))
        if self.owner is owner and self._thread is not None and self._thread.is_alive() \
                and quality == self.quality:
            return True, self._message()
        if self._task:  # changing quality: restart cleanly
            self._task.cancel()
            self._task = None
        await self._stop_thread()
        self.quality = quality
        self._loop = asyncio.get_running_loop()
        self._new = asyncio.Event()
        self.ack = asyncio.Event()
        self.ack.set()
        ok = await asyncio.to_thread(self._open)
        if not ok and self.index != 0:  # that camera doesn't exist: back to the built-in one
            self.index = 0
            ok = await asyncio.to_thread(self._open)
        if not ok:
            return False, ("Couldn't open the laptop camera. Is another app (Zoom, Teams, Camera) using it, "
                           "or is it switched off in Windows privacy settings?")
        self.owner = owner
        self._task = asyncio.create_task(self._sender(owner))
        stay_awake("camera", True)
        log.info("Phone is watching the laptop camera %d (%s)", self.index, self.quality)
        return True, self._message()

    def _message(self) -> str:
        return f"Live from the laptop camera{'' if self.index == 0 else f' {self.index + 1}'} 📹"

    async def switch(self, owner):
        """Next camera (if the laptop has more than one, e.g. a USB webcam)."""
        if owner is not self.owner:
            return False, "Camera isn't on"
        old = self.index
        await self._stop_thread()
        self.index = old + 1
        ok = await asyncio.to_thread(self._open)
        if not ok:
            self.index = 0
            ok = await asyncio.to_thread(self._open)
            if ok and old == 0:
                return True, "This laptop has only one camera"
        if not ok:
            await self.stop(owner)
            return False, "Couldn't open the camera"
        return True, self._message()

    async def stop(self, owner=None) -> None:
        if owner is not None and owner is not self.owner:
            return
        was = self.owner is not None
        self.owner = None
        if self._task:
            self._task.cancel()
            self._task = None
        await self._stop_thread()
        stay_awake("camera", False)
        if was:
            log.info("Stopped streaming the laptop camera")

    async def _stop_thread(self) -> None:
        t = self._thread
        self._stop.set()
        if t is not None:
            await asyncio.to_thread(t.join, 3)
        self._thread = None
        with self._lock:
            self._frame = None
        self._latest = None

    # -- camera thread ----------------------------------------------------------------------------
    def _open(self) -> bool:
        """Open the camera and start the capture thread. Returns False if it can't be opened."""
        import cv2
        cam = cv2.VideoCapture(self.index, cv2.CAP_DSHOW)
        if not cam.isOpened():
            cam.release()
            return False
        cw, ch, *_ = QUALITY[self.quality]
        cam.set(cv2.CAP_PROP_FRAME_WIDTH, cw)
        cam.set(cv2.CAP_PROP_FRAME_HEIGHT, ch)
        ok = False
        for _ in range(10):  # the first frames are often black while the camera wakes up
            ok, _f = cam.read()
            if ok:
                break
            time.sleep(0.05)
        if not ok:
            cam.release()
            return False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(cam, self._stop), daemon=True,
                                        name="laptop-camera")
        self._thread.start()
        return True

    def _run(self, cam, stop: threading.Event) -> None:
        import cv2
        _cw, _ch, out_w, jq, fps = QUALITY[self.quality]
        clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8))
        fails = 0
        try:
            while not stop.is_set():
                started = time.monotonic()
                ok, frame = cam.read()
                if not ok or frame is None:
                    fails += 1
                    if fails > 40:  # camera unplugged / taken by another app
                        log.info("Laptop camera stopped giving pictures")
                        self._notify_lost()
                        return
                    time.sleep(0.05)
                    continue
                fails = 0
                with self._lock:
                    self._frame = frame
                h, w = frame.shape[:2]
                if w != out_w:
                    frame = cv2.resize(frame, (out_w, int(h * out_w / w)), interpolation=cv2.INTER_AREA)
                if self.night:
                    frame = self._brighten(cv2, clahe, frame)
                self._stamp(cv2, frame)
                ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, jq])
                if ok and self._loop is not None:
                    self._latest = buf.tobytes()
                    self._loop.call_soon_threadsafe(self._new.set)
                time.sleep(max(0.0, 1 / fps - (time.monotonic() - started)))
        except Exception as exc:
            log.warning("Laptop camera failed: %s", exc)
            self._notify_lost()
        finally:
            cam.release()

    @staticmethod
    def _brighten(cv2, clahe, frame):
        """Night boost: only touches dark pictures, normal rooms stay as they are."""
        lab = cv2.cvtColor(frame, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        mean = float(l.mean())
        if mean > 95:
            return frame
        l = clahe.apply(l)
        if mean < 60:  # very dark: lift the shadows too
            gain = min(3.0, 95.0 / max(mean, 8.0))
            l = cv2.convertScaleAbs(l, alpha=gain, beta=0)
        return cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)

    @staticmethod
    def _stamp(cv2, frame) -> None:
        text = time.strftime("%d %b %I:%M:%S %p")
        h = frame.shape[0]
        s = max(0.45, h / 900)
        org = (10, h - 12)
        cv2.putText(frame, text, org, cv2.FONT_HERSHEY_SIMPLEX, s, (0, 0, 0), 4, cv2.LINE_AA)
        cv2.putText(frame, text, org, cv2.FONT_HERSHEY_SIMPLEX, s, (255, 255, 255), 1, cv2.LINE_AA)

    def _notify_lost(self) -> None:
        loop, owner = self._loop, self.owner
        if loop is None or owner is None:
            return

        async def tell():
            if self.owner is not owner:
                return
            await self.stop(owner)
            try:
                import json
                await owner.ws.send(json.dumps({"type": "cam_state", "on": False,
                                                "message": "The camera stopped (another app took it, "
                                                           "or the lid was closed)"}))
            except Exception:
                pass

        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(tell()))

    # -- sending ----------------------------------------------------------------------------------
    async def _sender(self, owner) -> None:
        try:
            while True:
                await self._new.wait()
                self._new.clear()
                jpeg = self._latest
                if jpeg is None:
                    continue
                self.ack.clear()
                await owner.ws.send(MAGIC + jpeg)
                try:  # wait until the phone has it, so frames never pile up
                    await asyncio.wait_for(self.ack.wait(), timeout=3)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.info("Camera streaming stopped: %s", exc)
            asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(self.stop(owner)))


CAMERA = LaptopCamera()
