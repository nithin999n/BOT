"""
Free, offline noise cancelling for live audio (16 kHz mono), used by "Listen to laptop".

Streaming spectral noise suppression: the sound is cut into 32 ms frames (50% overlap), each frame's
spectrum is compared with a continuously-learned noise floor (fan hiss, hum, mic hiss, AC), and the
noisy parts are turned down. Real sounds (voices, a door, footsteps) stand out above the floor and
pass through. A high-pass removes rumble below ~90 Hz. Latency: ~32 ms.

Modes: "normal" (keeps every sound, removes steady noise) and "strong" (also quiets everything that
isn't voice-like: harder suppression and a voice-band emphasis).
"""
from __future__ import annotations

import numpy as np

N = 512           # frame (32 ms at 16 kHz)
H = N // 2        # hop (50% overlap)
RATE = 16000
BIAS = 3.0        # the tracked floor sits below the true average noise; scale it up
DD = 0.96         # decision-directed smoothing (higher = smoother, slower to react)

MODES = {
    #          over-subtraction, gain floor, low cut (Hz), high cut (Hz) or None
    "normal": (1.0, 0.06, 90, None),
    "strong": (1.8, 0.03, 120, 6000),
}


class Denoiser:
    def __init__(self, mode: str = "normal"):
        n = np.arange(N)
        self.win = np.sqrt(0.5 - 0.5 * np.cos(2 * np.pi * n / N))  # sqrt periodic Hann: perfect overlap-add
        self.freqs = np.fft.rfftfreq(N, 1 / RATE)
        self.mode = ""
        self.set_mode(mode)
        self.reset()

    def set_mode(self, mode: str) -> None:
        mode = mode if mode in MODES else "normal"
        if mode == self.mode:
            return
        self.mode = mode
        over, floor, lo, hi = MODES[mode]
        self.over, self.floor = over, floor
        shape = np.ones_like(self.freqs)
        shape[self.freqs < lo] = 0.0
        ramp = (self.freqs >= lo) & (self.freqs < lo * 2)
        shape[ramp] = (self.freqs[ramp] - lo) / lo           # gentle slope above the cut
        if hi:
            above = self.freqs > hi
            shape[above] = np.maximum(0.15, 1 - (self.freqs[above] - hi) / 2500)
        self.shape = shape

    def reset(self) -> None:
        self.inbuf = np.zeros(H, dtype=np.float64)   # H samples of history so frames line up
        self.outbuf = np.zeros(N, dtype=np.float64)
        self.noise: np.ndarray | None = None
        self.smooth: np.ndarray | None = None
        self.gain = np.ones(N // 2 + 1)
        self.prev = np.zeros(N // 2 + 1)
        self.frames = 0

    def process(self, x: np.ndarray) -> np.ndarray:
        """Feed any number of samples (float, int16 scale); returns the same number of cleaned samples."""
        self.inbuf = np.concatenate([self.inbuf, np.asarray(x, dtype=np.float64)])
        out = []
        while len(self.inbuf) >= N:
            frame = self.inbuf[:N] * self.win
            spec = np.fft.rfft(frame)
            power = spec.real ** 2 + spec.imag ** 2 + 1e-3
            g = self._gain(power)
            y = np.fft.irfft(spec * g, N) * self.win
            self.outbuf += y
            out.append(self.outbuf[:H].copy())
            self.outbuf = np.concatenate([self.outbuf[H:], np.zeros(H)])
            self.inbuf = self.inbuf[H:]
        if not out:
            return np.zeros(0)
        return np.concatenate(out)

    def _gain(self, power: np.ndarray) -> np.ndarray:
        self.frames += 1
        if self.smooth is None:
            self.smooth = power.copy()
            self.noise = power.copy()
        self.smooth = 0.75 * self.smooth + 0.25 * power
        # noise floor: follows quiet moments down quickly, creeps up slowly (so real sounds don't become "noise")
        down = self.smooth < self.noise
        learn = 0.5 if self.frames < 30 else 0.12               # learn fast during the first second
        self.noise = np.where(down, self.noise + (self.smooth - self.noise) * learn, self.noise * 1.004)
        # decision-directed Wiener gain (Ephraim-Malah): steady, no "musical" chirps
        noise = BIAS * self.noise
        gamma = power / noise                                         # this frame vs the noise
        xi = DD * self.prev / noise + (1 - DD) * np.maximum(gamma - 1.0, 0.0)  # estimated signal-to-noise
        g = np.maximum(self.floor, xi / (xi + self.over))
        g = np.convolve(g, (0.15, 0.7, 0.15), mode="same")
        self.prev = g * g * power
        self.gain = g
        return self.gain * self.shape
