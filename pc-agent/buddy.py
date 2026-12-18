"""
The desktop buddy: a little orange pixel critter that sits on top of the window you're using.

* Sits on the top edge of your current window (on the taskbar when the window is maximized) and hops
  over when you switch windows. Now and then it strolls a few steps along the edge and comes back.
* Click it: it checks its pockets, pulls out a tiny laptop, types for a moment, puts it away and stands up.
* Throw it: it tumbles, then flies back to its spot by rocket, parachute or aeroplane.
* Quiet: it only talks when you ask for something (voice replies, your reminders, focus timer, dropped files).
* Drop a file / text on it -> phone. Scroll on it -> volume. Hides behind fullscreen videos and games.
"""
from __future__ import annotations

import ctypes
import logging
import math
import queue
import random
import time

from PIL import Image, ImageChops, ImageDraw

import pet_dragdrop
import pet_sprites as sp
import pet_world as world
import win_input
from desktop_pet import HWND_TOPMOST, SS, Pet, _last_input_tick, _Rect, shell32
from overlay import (BUBBLE, PM_REMOVE, WNDCLASSEXW, WNDPROC, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW,
                     WS_EX_TOPMOST, WS_POPUP, kernel32, user32)

log = logging.getLogger("bot")

ORANGE = (90, 232, 255)  # accent (cyan visor glow)
WHITE, SHADE = (238, 242, 250, 255), (176, 186, 210, 255)
VISOR, GLOW = (14, 16, 28, 255), (96, 232, 255, 255)
RED, RED_D = (255, 70, 96, 255), (196, 36, 62, 255)
BOOT, OUTLINE = (54, 60, 84, 255), (22, 24, 38, 255)
INK = (24, 20, 20)
GW, GH = 56, 48          # canvas in pixel-art cells
FEET_ROW = 40            # the buddy's feet stand on this row
BODY_W, BODY_H = 15, 14  # the robot (antenna to boots)
OX, OY = GW // 2 - BODY_W // 2, FEET_ROW - BODY_H   # top-left cell of the robot


# ---- pixel art -------------------------------------------------------------------------------------
def _box(d, x0, y0, x1, y1, col):
    """Fill cells x0..x1, y0..y1 (inclusive)."""
    d.rectangle((x0, y0, x1, y1), fill=col)


def _glyph(d, x, y, kind, col):
    shapes = {"?": ["111", "001", "011", "000", "010"], "!": ["1", "1", "1", "0", "1"],
              "z": ["111", "001", "010", "100", "111"]}
    for j, row in enumerate(shapes[kind]):
        for i, c in enumerate(row):
            if c == "1":
                d.point((x + i, y + j), fill=col)


def _outline(img: Image.Image) -> Image.Image:
    """A crisp 1-cell dark outline around everything (pixel-art style), so it pops on any window."""
    a = img.getchannel("A").point(lambda v: 255 if v > 40 else 0)
    ring = ImageChops.lighter(ImageChops.lighter(ImageChops.offset(a, 1, 0), ImageChops.offset(a, -1, 0)),
                              ImageChops.lighter(ImageChops.offset(a, 0, 1), ImageChops.offset(a, 0, -1)))
    out = Image.new("RGBA", img.size, OUTLINE)
    out.putalpha(ring)
    out.alpha_composite(img)
    return out


def draw_bot(d, ox, oy, pose: dict, t: float) -> None:
    """The little ninja, in cells. pose: eyes, look, arms, legs, stretch, shades, wind, glow, slash."""
    suit, hi, foot = (34, 36, 50, 255), (66, 70, 92, 255), (78, 82, 104, 255)
    skin, eye = (248, 212, 178, 255), (18, 18, 24, 255)
    hy = oy - 1 if pose.get("stretch") else oy        # head (stretches up)
    slash = pose.get("slash")
    # katana on the back (handle over the right shoulder)
    if slash is None:
        d.point((ox + 1, hy - 1), fill=(210, 212, 224, 255))  # wrapped handle over the left shoulder
        d.point((ox + 2, hy), fill=(120, 60, 40, 255))
        d.point((ox + 2, hy + 1), fill=(210, 212, 224, 255))
        d.point((ox + 3, hy + 1), fill=(240, 196, 70, 255))   # gold guard
        d.point((ox + 11, oy + 11), fill=(96, 50, 40, 255))   # sheath tip
    # head + hood
    _box(d, ox + 4, hy + 1, ox + 10, hy + 1, suit)
    _box(d, ox + 3, hy + 2, ox + 11, hy + 6, suit)
    _box(d, ox + 4, hy + 7, ox + 10, oy + 7, suit)
    _box(d, ox + 4, hy + 1, ox + 6, hy + 1, hi)                 # shine on the hood
    d.point((ox + 3, hy + 3), fill=hi)
    # red headband + fluttering tails (they always move a little; stream out when it flies)
    _box(d, ox + 3, hy + 2, ox + 11, hy + 2, RED)
    d.point((ox + 11, hy + 2), fill=RED_D)
    wind = pose.get("wind", 0)
    ph = int(t * (14 if wind else 4)) % 2
    if wind:
        side = -1 if wind > 0 else 1
        start = ox + (3 if side < 0 else 11)
        for k in range(1, 7):  # two ribbons streaming behind, waving
            wave = (k + ph) % 2 if k > 2 else 0
            d.point((start + side * k, hy + 2 + wave), fill=RED if k % 2 else RED_D)
            if k > 1:
                d.point((start + side * k, hy + 3 + wave + (k > 4)), fill=RED_D if k % 2 else RED)
    else:
        for k, (x, y) in enumerate(((12, 2), (13, 3 + ph), (14, 4 + ph), (12, 3), (13, 5))):
            d.point((ox + x, hy + y), fill=RED if k % 2 == 0 else RED_D)
    # eye slit + eyes
    _box(d, ox + 4, hy + 4, ox + 10, hy + 5, skin)
    eyes, lk = pose.get("eyes", "open"), pose.get("look", 0)
    col = GLOW if pose.get("glow") else (eye if eyes != "sleep" else (120, 96, 84, 255))
    for i in (0, 1):
        x, y = ox + (5 if i == 0 else 9) + lk, hy
        inner = x + 1 if i == 0 else x - 1           # the next cell toward the nose
        a0, a1 = min(x, inner), max(x, inner)
        if eyes in ("blink", "sleep"):
            _box(d, a0, y + 5, a1, y + 5, col)
        elif eyes == "down":
            d.point((x, y + 5), fill=col)
        elif eyes == "wide":
            _box(d, a0, y + 4, a1, y + 5, col)
        elif eyes == "squint":  # \ /
            d.point((x, y + 4), fill=col)
            d.point((inner, y + 5), fill=col)
        else:
            _box(d, x, y + 4, x, y + 5, col)
    # sunglasses (s = 0 above the head .. 1 on the eyes)
    s = pose.get("shades")
    if s is not None and s > 0:
        sy = hy + 4 - round((1 - s) * 7)
        _box(d, ox + 3, sy, ox + 11, sy, (8, 8, 12, 255))
        _box(d, ox + 4, sy + 1, ox + 6, sy + 1, (8, 8, 12, 255))
        _box(d, ox + 8, sy + 1, ox + 10, sy + 1, (8, 8, 12, 255))
        d.point((ox + 4, sy), fill=(255, 255, 255, 255))
        d.point((ox + 8, sy), fill=(255, 255, 255, 255))
    # body + red sash
    _box(d, ox + 4, oy + 8, ox + 10, oy + 11, suit)
    _box(d, ox + 4, oy + 8, ox + 4, oy + 11, hi)
    _box(d, ox + 4, oy + 10, ox + 10, oy + 10, RED)
    d.point((ox + 6, oy + 11), fill=RED_D)                      # sash knot tail
    d.point((ox + 8, oy + 9), fill=(120, 126, 150, 255))       # shuriken badge
    # arms (dark sleeves, grey gloves)
    arms = pose.get("arms", "mid")
    glove = foot
    if slash is not None:  # katana out: right arm swings, blade + white slash arc
        _box(d, ox + 3, oy + 8, ox + 3, oy + 9, suit)
        d.point((ox + 3, oy + 10), fill=glove)
        ang = math.radians(-120 + 240 * min(1.0, slash))
        hx, hyy = ox + 11, oy + 8
        d.point((hx, hyy), fill=glove)
        for r in range(1, 7):  # the blade
            d.point((round(hx + r * math.cos(ang)), round(hyy + r * math.sin(ang))), fill=(225, 232, 244, 255))
    elif arms == "up":
        for x, y in ((3, 8), (2, 7), (11, 8), (12, 7)):
            d.point((ox + x, oy + y), fill=suit)
        d.point((ox + 1, oy + 6), fill=glove)
        d.point((ox + 13, oy + 6), fill=glove)
    elif arms in ("hold", "type1", "type2"):
        l_up = 1 if arms == "type1" else 0
        r_up = 1 if arms == "type2" else 0
        _box(d, ox + 3, oy + 8, ox + 3, oy + 9, suit)
        _box(d, ox + 11, oy + 8, ox + 11, oy + 9, suit)
        _box(d, ox + 4, oy + 11 - l_up, ox + 5, oy + 11 - l_up, glove)
        _box(d, ox + 9, oy + 11 - r_up, ox + 10, oy + 11 - r_up, glove)
    else:
        lo = {"pat_l": (1, 0), "pat_r": (0, 1), "down": (1, 1)}.get(arms, (0, 0))
        for x, k in ((3, lo[0]), (11, lo[1])):
            _box(d, ox + x, oy + 8 + k, ox + x, oy + 9 + k, suit)
            d.point((ox + x, oy + 10 + k), fill=glove)
    # legs + tabi boots
    legs = pose.get("legs", "stand")
    for i, (lx, bx) in enumerate(((5, 4), (9, 9))):
        up = legs == "tuck" or (legs == "walk1" and i == 0) or (legs == "walk2" and i == 1)
        if up:
            _box(d, ox + bx, oy + 12, ox + bx + 1, oy + 12, foot)
        else:
            d.point((ox + lx, oy + 12), fill=suit)
            _box(d, ox + bx, oy + 13, ox + bx + 1, oy + 13, foot)


def draw_laptop(d, ox, oy, lid: int, glow: bool) -> None:
    """A tiny laptop in front of the robot (we see the back of the lid). lid = 0..3 rows open."""
    _box(d, ox + 3, oy + 12, ox + 11, oy + 12, (88, 92, 110, 255))      # base
    if lid > 0:
        _box(d, ox + 4, oy + 12 - lid, ox + 10, oy + 11, (150, 158, 182, 255))  # lid (back)
        if lid >= 3:
            d.point((ox + 7, oy + 10), fill=GLOW if glow else (220, 224, 236, 255))  # logo


def draw_rocket(d, ox, oy, flame: int, t: float) -> None:
    """A red rocket strapped on the robot's back, flame below."""
    white, red = (236, 238, 244, 255), (226, 54, 72, 255)
    rx = ox + 12
    _box(d, rx + 1, oy + 1, rx + 2, oy + 1, white)                    # nose
    _box(d, rx, oy + 2, rx + 3, oy + 2, white)
    _box(d, rx, oy + 3, rx + 3, oy + 11, red)                        # body
    _box(d, rx + 1, oy + 5, rx + 2, oy + 6, (90, 200, 255, 255))     # window
    _box(d, rx - 1, oy + 10, rx - 1, oy + 12, (60, 64, 84, 255))      # fins
    _box(d, rx + 4, oy + 10, rx + 4, oy + 12, (60, 64, 84, 255))
    for i in range(flame):
        flick = 1 if (int(t * 20) + i) % 2 else 0
        c = (255, 236, 120, 255) if i < flame / 2 else (255, 140, 40, 230)
        w = max(0, 1 - i // 3) + flick
        _box(d, rx + 1 - (w > 1), oy + 12 + i, rx + 2 + (w > 1), oy + 12 + i, c)


def draw_parachute(d, ox, oy, fold: float = 0.0, strings=None) -> None:
    """Striped parachute above the robot. fold 0..1 collapses it. Strings go on the `strings` layer (behind)."""
    if fold >= 1:
        return
    shrink = int(8 * fold)
    cx = ox + 7
    half = 11 - shrink
    top = oy - 12 + int(6 * fold)
    for i in range(-half, half + 1):
        x = cx + i
        h = 5 - int(round((i / max(1, half)) ** 2 * 4))   # dome
        col = (255, 70, 96, 255) if ((i + half) // 3) % 2 == 0 else (250, 250, 252, 255)
        _box(d, x, top + 5 - h, x, top + 5, col)
    if fold < 0.5 and strings is not None:
        strings.line((cx - half, top + 6, ox + 3, oy + 9), fill=(40, 44, 60, 230))
        strings.line((cx + half, top + 6, ox + 11, oy + 9), fill=(40, 44, 60, 230))


JET_W, JET_H = 38, 14     # fighter jet canvas in cells
SEAT = (15, 5)            # where the robot's feet go on the jet (cells, facing right)


def plane_image(P: int, t: float, left: bool) -> Image.Image:
    """A fighter jet with afterburner (facing right unless left=True). The robot rides at SEAT."""
    img = Image.new("RGBA", (JET_W, JET_H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    light, grey, dark = (184, 194, 212, 255), (132, 142, 162, 255), (80, 88, 108, 255)
    _box(d, 8, 5, 31, 5, light)                     # fuselage
    _box(d, 8, 6, 33, 6, grey)
    _box(d, 8, 7, 32, 7, dark)
    d.point((34, 6), fill=light)                    # pointy nose
    _box(d, 14, 6, 18, 6, GLOW)                     # cyan stripe
    _box(d, 6, 5, 7, 7, (58, 62, 76, 255))          # engine nozzle
    for row, (a, b) in enumerate(((8, 9), (8, 10), (9, 11), (9, 12)), start=1):  # tail fin
        _box(d, a, row, b, row, grey)
        d.point((b, row), fill=light)
    _box(d, 25, 4, 29, 4, (255, 190, 70, 255))      # gold canopy
    _box(d, 26, 3, 28, 3, (255, 190, 70, 255))
    d.point((27, 3), fill=(255, 255, 255, 255))
    _box(d, 20, 7, 23, 7, (44, 48, 60, 255))        # air intake
    _box(d, 13, 8, 24, 8, grey)                     # swept wing
    _box(d, 12, 9, 19, 9, dark)
    _box(d, 11, 10, 15, 10, dark)
    _box(d, 7, 8, 11, 8, grey)                      # tail wing
    _box(d, 6, 9, 8, 9, dark)
    _box(d, 15, 11, 21, 11, (236, 238, 244, 255))   # missile
    d.point((22, 11), fill=RED)
    d.point((15, 12), fill=(120, 124, 136, 255))
    n = 3 + int(t * 30) % 3                         # afterburner
    for k in range(n):
        x = 5 - k
        c = (255, 250, 200, 255) if k == 0 else ((255, 200, 80, 240) if k < 3 else (255, 110, 40, 200))
        _box(d, x, 6, x, 6, c)
        if k < n - 1:
            d.point((x, 5), fill=c)
            d.point((x, 7), fill=c)
    img = _outline(img)
    img = img.resize((JET_W * P, JET_H * P), Image.NEAREST)
    return img.transpose(Image.FLIP_LEFT_RIGHT) if left else img


def _ease(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def _bezier(p0, p1, p2, t):
    u = 1 - t
    return (u * u * p0[0] + 2 * u * t * p1[0] + t * t * p2[0], u * u * p0[1] + 2 * u * t * p1[1] + t * t * p2[1])


# ---- the buddy ---------------------------------------------------------------------------------------
class Buddy(Pet):
    """Same public API as the old desktop BOT (so the agent, tray and phone keep working), new body and manners."""

    def __init__(self):
        super().__init__()
        self._color = ORANGE
        self.mode = "sit"          # sit / hop / tumble / return / drag
        self.fx = self.fy = 0.0    # feet position on the screen
        self.off = 0.0             # stroll offset from the home spot
        self.walk_to: float | None = None
        self.walk_pause = 0.0
        self.next_wander = time.perf_counter() + random.uniform(30, 60)
        self.home_key = None
        self.home = None           # (hx, hy, span_left, span_right, key)
        self.hidden_fs = False     # a fullscreen app is in front
        self.anim_t0 = 0.0         # click animation start (0 = none)
        self.hop: dict = {}
        self.ret: dict = {}        # flying back: rocket / parachute / plane
        self.last_vehicle = ""
        self.plane: sp.Sprite | None = None
        self.next_blink = 0.0
        self.blink_until = 0.0
        self.reminder: dict | None = None
        self._next_check = 0.0
        self._endpoint = None
        self._vol_until = 0.0
        self.land_t = 0.0          # when it last landed (dust puff)
        self._vx_est = 0.0         # horizontal speed (scarf flaps)
        self._last_fx = 0.0
        self.media = world.Media()  # phone music buttons + "now playing"

    # -- sizes -----------------------------------------------------------------------------------------
    def _metrics(self, scale: float) -> None:
        self.scale = scale
        self.P = max(4, round(5 * scale))
        self.JP = round(self.P * 1.6)  # the fighter jet is drawn bigger
        self.W, self.H = GW * self.P, GH * self.P
        self.FX, self.FY = (GW // 2) * self.P, FEET_ROW * self.P
        self.S = BODY_W * self.P
        self.BW, self.BH = 10 * self.P, 7 * self.P
        self.FOOT_GAP = 0
        self.BODY_CY = (OY + 3.5) * self.P

    def _setup(self) -> None:
        try:
            scale = user32.GetDpiForSystem() / 96
        except (AttributeError, OSError):
            scale = 1.0
        self._metrics(scale)
        wa = _Rect()
        user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(wa), 0)
        self.bounds = (wa.left, wa.top, wa.right, wa.bottom)
        home = self._find_home()
        self.fx, self.fy = home[0], home[1]
        self._last_fx = self.fx
        self._place()
        user32.LoadCursorW.restype = ctypes.c_void_p
        user32.LoadCursorW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.SetCursor.argtypes = [ctypes.c_void_p]
        user32.SetCapture.argtypes = [ctypes.c_void_p]
        self._hand = user32.LoadCursorW(None, ctypes.c_void_p(32649))
        self._wndproc = WNDPROC(self._wnd)
        hinst = kernel32.GetModuleHandleW(None)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = "BotDesktopPet"
        user32.RegisterClassExW(ctypes.byref(wc))
        ex = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | 0x00000010
        self._hwnd = user32.CreateWindowExW(ex, "BotDesktopPet", "BOT", WS_POPUP, int(self.x), int(self.y),
                                            self.W, self.H, None, None, hinst, None)
        if not self._hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        shell32.DragAcceptFiles(self._hwnd, True)
        self._drop = pet_dragdrop.register(self._hwnd, lambda files, text: self._q.put(("dropped", files, text)))
        BUBBLE.origin = self.center

    def _place(self) -> None:
        self.x, self.y = self.fx - self.FX, self.fy - self.FY
        self._center = (self.fx, self.y + self.BODY_CY)

    # -- where it lives ----------------------------------------------------------------------------------
    def _find_home(self):
        """Feet spot: the top edge of the window you're using (right side), or the taskbar."""
        left, top, right, bottom = self.bounds
        fg = user32.GetForegroundWindow()
        self.hidden_fs = False
        if fg and fg != self._hwnd_or_none() and world.normal_window(fg):
            r = world.rect(fg)
            sw, sh = world.screen_size()
            if r and not user32.IsZoomed(fg) and r[0] <= 0 and r[1] <= 0 and r[2] >= sw and r[3] >= sh:
                self.hidden_fs = True  # fullscreen video / game: stay out of the way
            self._home_hwnd = fg
        hw = getattr(self, "_home_hwnd", None)
        if hw and world.normal_window(hw):
            r = world.rect(hw)
            body = (BODY_H + 2) * self.P
            if r and not user32.IsZoomed(hw) and r[1] - body > top and r[2] - r[0] > 220 * self.scale:
                hx = min(r[2] - 70 * self.scale, right - self.S)
                hx = max(hx, r[0] + self.S)
                return (hx, float(r[1]), r[0] + self.S - hx, r[2] - self.S - hx, hw)
        hx = right - 90 * self.scale
        return (hx, float(bottom), -260 * self.scale, 0.0, "floor")

    def _hwnd_or_none(self):
        return getattr(self, "_hwnd", None)

    # -- mouse ---------------------------------------------------------------------------------------------
    def _grab(self) -> None:
        if self.mode in ("return",) and self.ret.get("kind") == "plane":
            self._plane_away()
        super()._grab()
        self.mode = "drag"
        self.anim_t0 = 0.0

    def _release(self) -> None:
        if not self.dragging:
            return
        self.dragging = False
        user32.ReleaseCapture()
        now = time.perf_counter()
        if self._moved < 6 and now - self._grab_t < 0.35:  # a click
            cx, cy = win_input.cursor_pos()
            px, py = cx - self.x, cy - self.y
            for x0, y0, x1, y1, value in self._chips:
                if x0 <= px <= x1 and y0 <= py <= y1:
                    self._q.put(("answer", value))
                    break
            else:
                self._q.put(("click",))
            self.mode = "sit"
            return
        recent = [s for s in self._samples if now - s[0] < 0.1] or self._samples[-2:]
        vx = vy = 0.0
        if len(recent) >= 2 and recent[-1][0] > recent[0][0]:
            dt = recent[-1][0] - recent[0][0]
            vx = max(-5000.0, min(5000.0, (recent[-1][1] - recent[0][1]) / dt))
            vy = max(-5000.0, min(5000.0, (recent[-1][2] - recent[0][2]) / dt))
        home = self.home or self._find_home()
        near = math.hypot(self.fx - home[0], self.fy - home[1]) < 140 * self.scale
        if math.hypot(vx, vy) < 500 and near:
            self._start_hop()
        else:
            self._start_tumble(vx, vy)

    # -- movement ------------------------------------------------------------------------------------------
    def _start_hop(self):
        self.mode = "hop"
        self.off, self.walk_to = 0.0, None
        dist = math.hypot(self.fx - self.home[0], self.fy - self.home[1]) if self.home else 0
        hx = self.home[0] if self.home else self.fx
        self.hop = {"t0": time.perf_counter(), "from": (self.fx, self.fy),
                    "T": min(0.9, 0.35 + dist / 2500), "arc": 50 * self.scale + dist * 0.15,
                    "flip": dist > 120 * self.scale, "dir": 1 if hx >= self.fx else -1}

    def _start_tumble(self, vx, vy):
        self.mode = "tumble"
        self.anim_t0 = 0.0
        self.vx, self.vy = vx, vy
        self.spin = vx * 0.15
        self.ret = {"t0": time.perf_counter(), "hard": math.hypot(vx, vy) > 1500}

    def _start_return(self):
        kinds = [k for k in ("rocket", "parachute", "plane") if k != self.last_vehicle]
        kind = random.choice(kinds)
        self.last_vehicle = kind
        self.mode = "return"
        self.angle = 0.0
        now = time.perf_counter()
        self.ret = {"kind": kind, "phase": "start", "t0": now}
        if kind == "plane":
            home = self.home
            go_right = home[0] >= self.fx if abs(home[0] - self.fx) > 40 else random.random() < 0.5
            self.ret.update(dir=1 if go_right else -1)
            if self.plane is None:
                self.plane = sp.Sprite(False)
            left, _top, right, _bottom = self.bounds
            pw = JET_W * self.JP
            self.ret["px"] = (left - pw) if go_right else right  # plane comes in from the other side
            self.ret["phase"] = "arrive"

    def _plane_away(self):
        if self.plane is not None:
            self.plane.hide()
        self.ret = {}

    def _tick(self, st, dt) -> None:
        now = time.perf_counter()
        left, top, right, bottom = self.bounds
        if now > st.get("home_check", 0):
            st["home_check"] = now + (0.05 if self.mode in ("sit", "hop") else 0.25)
            self.home = self._find_home()
        home = self.home
        hx, hy = home[0], home[1]
        if self.dragging:
            cx, cy = win_input.cursor_pos()
            nx, ny = cx - self._grab_off[0], cy - self._grab_off[1]
            self._moved += math.hypot(nx - self.x, ny - self.y)
            self.x, self.y = nx, ny
            self._samples.append((now, float(cx), float(cy)))
            self._samples = [s for s in self._samples if now - s[0] < 0.15]
            self.fx, self.fy = self.x + self.FX, self.y + self.FY
            self.angle *= 0.8
            self._center = (self.fx, self.y + self.BODY_CY)
            return
        m = self.mode
        if m == "sit":
            if home[4] != self.home_key:  # you switched windows: hop over
                first = self.home_key is None
                self.home_key = home[4]
                if not first and math.hypot(self.fx - hx, self.fy - hy) > 6:
                    self._start_hop()
                    return self._tick(st, dt)
            self._stroll(now, dt, home)
            self.fx, self.fy = hx + self.off, hy
            self.angle *= 0.7
        elif m == "hop":
            h = self.hop
            k = (now - h["t0"]) / h["T"]
            e = _ease(k)
            self.fx = h["from"][0] + (hx - h["from"][0]) * e
            self.fy = h["from"][1] + (hy - h["from"][1]) * e - h["arc"] * 4 * min(1, k) * (1 - min(1, k))
            if h.get("flip"):  # ninja flip
                self.angle = -360 * _ease(min(1.0, k * 1.15)) * h["dir"]
            if k >= 1:
                self.mode, self.home_key = "sit", home[4]
                self.fx, self.fy, self.angle = hx, hy, 0.0
                self.land_t = now
        elif m == "tumble":
            self.vy += 2600 * dt
            self.fx += self.vx * dt
            self.fy += self.vy * dt
            self.angle += self.spin * dt
            half = self.S / 2
            if self.fx < left + half or self.fx > right - half:
                self.fx = left + half if self.fx < left + half else right - half
                self.vx, self.spin = -self.vx * 0.6, -self.spin * 0.7
            if self.fy - BODY_H * self.P < top:
                self.fy, self.vy = top + BODY_H * self.P, abs(self.vy) * 0.5
            if self.fy >= bottom:
                self.fy = bottom
                if abs(self.vy) > 300:
                    self.vy, self.vx = -self.vy * 0.4, self.vx * 0.75
                else:
                    self.vy, self.vx = 0.0, self.vx * 0.8
            settled = self.fy >= bottom and abs(self.vy) < 1 and abs(self.vx) < 40
            if settled or now - self.ret.get("t0", now) > 3.0:
                self.vx = self.vy = 0.0
                self._start_return()
        elif m == "return":
            self._fly_back(now, dt, home)
        self.angle = (self.angle + 180) % 360 - 180
        if dt > 0:
            self._vx_est += ((self.fx - self._last_fx) / dt - self._vx_est) * 0.3
        self._last_fx = self.fx
        self._place()

    def _stroll(self, now, dt, home):
        """Now and then: walk a few steps along the edge, wait, walk back."""
        if self.anim_t0 or self.reminder:
            return
        if self.walk_to is None:
            if now > self.next_wander and self.off == 0:
                lo, hi = home[2], home[3]
                choices = [o for o in (random.uniform(-140, -40) * self.scale, random.uniform(40, 140) * self.scale)
                           if lo <= o <= hi]
                if choices:
                    self.walk_to = random.choice(choices)
                self.next_wander = now + random.uniform(45, 100)
            return
        if now < self.walk_pause:
            return
        step = 55 * self.scale * dt
        diff = self.walk_to - self.off
        if abs(diff) <= step:
            self.off = self.walk_to
            if self.walk_to == 0:
                self.walk_to = None
            else:
                self.walk_pause = now + random.uniform(1.5, 3.5)
                self.walk_to = 0.0
        else:
            self.off += step if diff > 0 else -step
        self.off = max(home[2], min(home[3], self.off))

    def _fly_back(self, now, dt, home):
        r = self.ret
        kind, ph = r["kind"], r["phase"]
        el = now - r["t0"]
        hx, hy = home[0], home[1]
        left, top, right, bottom = self.bounds
        if kind == "rocket":
            if ph == "start":  # ignition: shake
                self.angle = math.sin(now * 60) * 3
                if el > 0.6:
                    dist = math.hypot(hx - self.fx, hy - self.fy)
                    r.update(phase="fly", t0=now, p0=(self.fx, self.fy), T=max(1.0, min(2.2, dist / 700)))
            elif ph == "fly":
                k = min(1.0, (now - r["t0"]) / r["T"])
                p0 = r["p0"]
                p1 = ((p0[0] + hx) / 2, max(top + BODY_H * self.P, min(p0[1], hy) - 260 * self.scale))
                nx, ny = _bezier(p0, p1, (hx, hy), _ease(k))
                vx = nx - self.fx
                self.angle = max(-35, min(35, -vx * 1.5)) * (1 - k)
                self.fx, self.fy = nx, ny
                if k >= 1:
                    r.update(phase="land", t0=now)
            elif ph == "land":
                self.fx, self.fy, self.angle = hx, hy, 0.0
                if el > 0.5:
                    self._landed(home)
        elif kind == "parachute":
            if ph == "start":  # jump up off the screen
                self.fy -= 1800 * self.scale * dt
                if self.fy < top - 4 * self.P:
                    r.update(phase="drift", t0=now, x0=hx + random.uniform(-80, 80) * self.scale)
                    self.fx, self.fy = r["x0"], top - 2 * self.P
            elif ph == "drift":
                self.fy += 150 * self.scale * dt
                self.fx += (hx - self.fx) * min(1.0, dt * 1.5) + math.sin(el * 2.4) * 30 * self.scale * dt
                self.angle = math.sin(el * 2.4) * 8
                if self.fy >= hy:
                    self.fx, self.fy, self.angle = hx, hy, 0.0
                    r.update(phase="fold", t0=now)
            elif ph == "fold":
                self.fx, self.fy = hx, hy
                if el > 0.45:
                    self._landed(home)
        elif kind == "plane":
            pw, P = JET_W * self.JP, self.JP
            sx, sy = SEAT[0] * P, SEAT[1] * P  # seat on the jet
            d = r["dir"]
            if ph == "arrive":  # the plane flies in to pick the buddy up
                r["px"] += d * 1600 * self.scale * dt
                py = self.fy - sy
                self._show_plane(r["px"], py, now, d)
                if (d > 0 and r["px"] + sx >= self.fx) or (d < 0 and r["px"] + pw - sx <= self.fx):
                    dist = math.hypot(hx - self.fx, hy - self.fy)
                    r.update(phase="carry", t0=now, p0=(self.fx, self.fy), T=max(1.0, min(2.4, dist / 650)))
            elif ph == "carry":
                k = min(1.0, (now - r["t0"]) / r["T"])
                p0 = r["p0"]
                target = (hx, hy - 50 * self.scale)
                p1 = ((p0[0] + hx) / 2, max(top + 20 * self.scale, min(p0[1], target[1]) - 160 * self.scale))
                self.fx, self.fy = _bezier(p0, p1, target, _ease(k))
                self._show_plane(self.fx - (sx if d > 0 else pw - sx), self.fy - sy, now, d)
                if k >= 1:
                    r.update(phase="drop", t0=now, px=self.fx - (sx if d > 0 else pw - sx), py=self.fy - sy, vy=0.0)
            elif ph == "drop":  # hop off; the plane flies away
                r["px"] += d * 1600 * self.scale * dt
                r["py"] -= 120 * self.scale * dt
                if left - pw < r["px"] < right:
                    self._show_plane(r["px"], r["py"], now, d)
                elif self.plane:
                    self.plane.hide()
                r["vy"] += 2200 * dt
                self.fy = min(hy, self.fy + r["vy"] * dt)
                self.fx = hx
                if self.fy >= hy and not (self.plane and self.plane.visible):
                    self._landed(home)
                elif self.fy >= hy:
                    self.mode = "sit"   # already standing; the plane finishes leaving on its own
                    self.home_key = home[4]
                    r["phase"] = "leaving"
        self.ret = r

    def _show_plane(self, x, y, now, d):
        if self.plane is not None:
            self.plane.show(plane_image(self.JP, now, d < 0), x, y)

    def _landed(self, home):
        self.land_t = time.perf_counter()
        self.mode, self.home_key = "sit", home[4]
        self.fx, self.fy, self.angle = home[0], home[1], 0.0
        self.off, self.walk_to = 0.0, None
        if self.plane is not None:
            self.plane.hide()
        self.ret = {}

    def _plane_tick(self, now, dt):
        """The plane keeps flying away after the buddy hopped off."""
        r = self.ret
        if self.mode == "sit" and r.get("kind") == "plane" and r.get("phase") == "leaving":
            left, _t, right, _b = self.bounds
            r["px"] += r["dir"] * 1600 * self.scale * dt
            r["py"] -= 120 * self.scale * dt
            if left - JET_W * self.JP < r["px"] < right:
                self._show_plane(r["px"], r["py"], now, r["dir"])
            else:
                self._plane_away()

    # -- commands (quiet: only what you ask for) ----------------------------------------------------------
    def _command(self, cmd, st: dict) -> None:
        kind = cmd[0]
        if kind in ("say", "dropped", "swallow", "focus", "focus_stop"):
            super()._command(cmd, st)
        elif kind == "click":
            if self.mode == "sit" and not self.anim_t0:
                self.anim_t0 = time.perf_counter()
                self.off, self.walk_to = 0.0, None
            self._emit("petted")
        elif kind == "answer":
            self._answer(st, cmd[1])
        elif kind == "fun":
            try:
                self._fun(st, cmd[1], *cmd[2:])
            except Exception:
                log.exception("buddy command %s failed", cmd[1])
        elif kind == "bring":
            mx, my = win_input.cursor_pos()
            self.fx, self.fy = float(mx), float(my) + BODY_H * self.P
            self._start_tumble(0.0, 0.0)

    def _answer(self, st: dict, value: str) -> None:
        key, _, val = value.partition(":")
        if key == "rem" and self.reminder:
            r, self.reminder = self.reminder, None
            if val == "snooze":
                self._fun(st, "reminder_add", time.time() + 600, r["text"])
                self._speak(st, "Okay, again in 10 minutes ⏰", 3)
            else:
                self._speak(st, "Done ✅", 2)
            return
        st["speech_until"] = 0

    def _fun(self, st, name, *args) -> None:
        life = self.life
        if name == "reminder_add":
            at, text = args
            life.d["reminders"].append({"id": f"{time.time():.0f}{random.randint(100, 999)}", "at": float(at),
                                        "text": str(text)[:200]})
        elif name == "reminder_del":
            life.d["reminders"] = [r for r in life.d["reminders"] if r["id"] != args[0]]
        elif name == "moment_add":
            life.add_moment(str(args[0]))
        elif name == "moment_del":
            life.del_moment(str(args[0]))
        elif name == "set_option":
            life.d["options"][str(args[0])] = bool(args[1])
        elif name == "set_birthday":
            life.d["birthday"] = str(args[0])
        elif name == "more_cmd":
            self._more(st, args[0], args[1] if len(args) > 1 else None)
            return
        else:
            log.info("Quiet buddy: '%s' isn't part of the pixel buddy", name)
            return
        life._dirty = True
        life.save(force=True)

    def _more(self, st, action, value):
        life = self.life
        if action == "volume":
            self._volume(st, float(value or 0))
        elif action == "chat":
            import pet_more
            import pet_ui
            key = self.gemini_key or ""
            pet_ui.open_chat(lambda text, hist: pet_more.chat_reply(text, hist, key),
                             on_reply=lambda reply: self._q.put(("say", reply, 6.0)))
        elif action == "todo_add":
            text = str(value or "").strip()[:120]
            if text:
                life.d.setdefault("todos", []).append({"id": f"{time.time():.0f}{random.randint(100, 999)}",
                                                      "text": text, "done": False})
                self._speak(st, f"📝 {text}", 3)
        elif action == "todo_toggle":
            for t in life.d.setdefault("todos", []):
                if t["id"] == value:
                    t["done"] = not t["done"]
        elif action == "todo_del":
            life.d["todos"] = [t for t in life.d.setdefault("todos", []) if t["id"] != value]
        elif action == "water":
            day = life.today()
            day["water"] = day.get("water", 0) + 1
            self._speak(st, f"💧 {day['water']}", 2)
        else:
            log.info("Quiet buddy: '%s' isn't part of the pixel buddy", action)
            return
        life._dirty = True
        life.save(force=True)

    def _volume(self, st, notches: float) -> None:
        try:
            import comtypes
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
            if self._endpoint is None:
                comtypes.CoInitialize()
                dev = AudioUtilities.GetSpeakers()
                raw = getattr(dev, "_dev", dev)
                iface = raw.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
                self._endpoint = ctypes.cast(iface, ctypes.POINTER(IAudioEndpointVolume))
            ep = self._endpoint
            v = max(0.0, min(1.0, ep.GetMasterVolumeLevelScalar() + 0.04 * notches))
            ep.SetMasterVolumeLevelScalar(v, None)
            if v > 0 and ep.GetMute():
                ep.SetMute(0, None)
        except Exception as exc:
            self._endpoint = None
            log.debug("volume: %s", exc)
            return
        pct = int(round(v * 100))
        icon = "🔇" if pct == 0 else ("🔈" if pct < 35 else ("🔉" if pct < 70 else "🔊"))
        st["speech"], st["speech_until"], st["options"] = f"{icon} {pct}%", time.perf_counter() + 1.2, ()
        self._vol_until = time.perf_counter() + 1.2

    def _every_second(self, st) -> None:
        now = time.perf_counter()
        if now < self._next_check:
            return
        self._next_check = now + 1.0
        life = self.life
        # your reminders
        if not self.reminder and life.d["reminders"]:
            due = [r for r in life.d["reminders"] if r["at"] <= time.time()]
            if due:
                r = min(due, key=lambda r: r["at"])
                life.d["reminders"] = [x for x in life.d["reminders"] if x["id"] != r["id"]]
                life._dirty = True
                life.save(force=True)
                self._notify("⏰ Reminder", r["text"])
                self.reminder = r
                self._speak(st, f"⏰ {r['text']}", 300, (("Done ✅", "rem:done"), ("10 min later ⏰", "rem:snooze")))
        if self.reminder and time.perf_counter() > st["speech_until"]:
            self.reminder = None
        # focus timer finished
        if self.focus_until and time.time() >= self.focus_until:
            self.focus_until = 0.0
            self._speak(st, "🍅 Focus done! Take a short break ☕", 8)
            self._notify("🍅 Focus done", "Take a short break ☕")
            self._emit("focus_done")

    # -- drawing -----------------------------------------------------------------------------------------
    def _pose(self, st, now) -> dict:
        pose = {"eyes": "open", "look": 0, "arms": "mid", "legs": "stand"}
        extra = {"laptop": None, "rocket": 0, "parachute": None, "glyph": None, "mic": False, "shades": None,
                 "wind": 0, "jets": False, "glow": False, "dust": None, "zzz": False, "slash": None}
        if now > self.next_blink:
            self.blink_until, self.next_blink = now + 0.14, now + random.uniform(2.5, 6.0)
        if now < self.blink_until:
            pose["eyes"] = "blink"
        mx, my = win_input.cursor_pos()
        if abs(mx - self.fx) < 500 * self.scale and abs(my - self.fy) < 400 * self.scale:
            pose["look"] = -1 if mx < self.fx - 30 * self.scale else (1 if mx > self.fx + 30 * self.scale else 0)
        vx = self._vx_est
        if abs(vx) > 60 * self.scale:
            extra["wind"] = 1 if vx > 0 else -1
        m = self.mode
        if m == "drag":
            pose.update(eyes="wide", arms="up", legs="tuck")
        elif m == "hop":
            pose.update(arms="up" if not self.hop.get("flip") else "hold", legs="tuck", eyes="squint" if self.hop.get("flip") else "open")
            extra["wind"] = self.hop.get("dir", 1)
        elif m == "tumble":
            pose.update(eyes="squint", arms="up", legs="tuck")
            extra["wind"] = extra["wind"] or 1
        elif m == "return":
            r = self.ret
            ph = r.get("phase")
            pose.update(legs="tuck", eyes="open")
            if r.get("kind") == "rocket":
                pose["arms"] = "up" if ph == "fly" else "hold"
                extra["rocket"] = {"start": 2 + int(now * 10) % 2, "fly": 5 + int(now * 20) % 2}.get(ph, 1)
                extra["shades"] = 1.0 if ph == "fly" else (min(1.0, (now - r["t0"]) / 0.4) if ph == "start" else 1.0)
                if ph == "land":
                    pose["legs"] = "stand"
                    extra["dust"] = min(1.0, (now - r["t0"]) / 0.4)
            elif r.get("kind") == "parachute":
                if ph == "start":
                    pose.update(arms="up", eyes="squint")
                    extra["jets"] = True
                else:
                    pose.update(arms="up", eyes="down" if ph == "drift" else "open")
                    extra["parachute"] = min(1.0, (now - r["t0"]) / 0.45) if ph == "fold" else 0.0
                    if ph == "fold":
                        pose["legs"] = "stand"
            elif r.get("kind") == "plane":  # riding the fighter jet: shades on
                pose.update(legs="stand", arms="up" if ph == "carry" else "mid")
                extra["shades"] = 1.0
                extra["wind"] = r.get("dir", 1)
        elif self.anim_t0:
            a = now - self.anim_t0
            if a < 1.2:  # pat the pockets, look around
                pose.update(eyes="down", look=-1 if a % 0.6 < 0.3 else 1, arms="pat_l" if a % 0.5 < 0.25 else "pat_r")
                if a > 0.6:
                    extra["glyph"] = "?"
            elif a < 1.5:  # found it!
                pose.update(eyes="wide", arms="up")
                extra["glyph"] = "!"
            elif a < 1.9:  # laptop out, lid opens
                pose.update(eyes="down", arms="hold")
                extra["laptop"] = (int((a - 1.5) / 0.4 * 3) + 1, False)
            elif a < 3.4:  # type type type
                pose.update(eyes="down" if a % 1.0 > 0.15 else "blink", arms="type1" if int(a * 12) % 2 else "type2")
                extra["laptop"], extra["glow"] = (3, True), True
            elif a < 3.7:  # close it, put it away
                pose.update(eyes="open", arms="hold")
                extra["laptop"] = (max(0, 3 - int((a - 3.4) / 0.3 * 3)), False)
            elif a < 4.1:  # stand up and stretch
                pose.update(eyes="blink", arms="up", stretch=True)
            elif a < 4.55:  # katana out: SLASH!
                extra["slash"] = (a - 4.1) / 0.3
                pose["eyes"] = "squint"
            elif a < 4.85:  # sunglasses drop down...
                extra["shades"] = (a - 4.55) / 0.3
            elif a < 6.0:  # ...looking cool 😎
                extra["shades"] = 1.0
            elif a < 6.3:  # shades flip back up
                extra["shades"] = 1 - (a - 6.0) / 0.3
            else:
                self.anim_t0 = 0.0
        elif self.walk_to is not None and time.perf_counter() > self.walk_pause:
            pose["legs"] = "walk1" if int(now * 8) % 2 else "walk2"
            pose["look"] = -1 if self.walk_to < self.off else 1
        elif m == "sit" and st.get("idle", 0) > 300 and not self.reminder:  # you're away: nap
            pose.update(eyes="sleep", arms="down")
            extra["zzz"] = True
        if m == "sit" and now - self.land_t < 0.4:
            extra["dust"] = (now - self.land_t) / 0.4
        if self.mic_on:
            from phone_mic import MIC
            extra["mic"] = MIC.talking
            if extra["mic"]:
                pose["arms"] = "hold"
        extra["shadow"] = self.mode in ("sit", "hop") and not self.dragging
        return {**pose, **extra}

    def compose(self, p: dict, speech: str = "", options=(), pill: bool = False) -> Image.Image:
        t = time.perf_counter()
        under = Image.new("RGBA", (GW, GH), (0, 0, 0, 0))      # shadow, parachute strings, dust (no outline)
        du = ImageDraw.Draw(under)
        cells = Image.new("RGBA", (GW, GH), (0, 0, 0, 0))
        d = ImageDraw.Draw(cells)
        if p.get("shadow"):
            _box(du, OX + 3, FEET_ROW, OX + 11, FEET_ROW, (0, 0, 0, 50))
        if p.get("rocket"):
            draw_rocket(d, OX, OY, p["rocket"], t)
        if p.get("parachute") is not None:
            draw_parachute(d, OX, OY, p["parachute"], du)
        draw_bot(d, OX, OY, p, t)
        if p.get("laptop"):
            draw_laptop(d, OX, OY, p["laptop"][0], p["laptop"][1])
            if p["laptop"][1] and random.random() < 0.7:  # code sparkles
                d.point((OX + random.choice((2, 12)), OY + random.randint(8, 11)), fill=(150, 240, 255, 255))
        if p.get("glyph"):
            _glyph(d, OX + 6, OY - 7, p["glyph"], (255, 214, 102, 255))
        if p.get("zzz"):
            k = (t * 0.8) % 1
            _glyph(d, OX + 12 + int(k * 2), OY - 2 - int(k * 5), "z", (200, 220, 255, int(255 * (1 - k * 0.6))))
        if p.get("mic"):
            _box(d, OX + 13, OY + 8, OX + 13, OY + 10, (110, 114, 126, 255))
            _box(d, OX + 13, OY + 6, OX + 14, OY + 7, (40, 40, 46, 255))
        cells = _outline(cells)
        if p.get("slash") is not None:  # the white slash arc (bright, no outline)
            sl = p["slash"]
            dc = ImageDraw.Draw(cells)
            fade = 1 - max(0.0, sl - 1) * 2
            for k in range(0, 25):
                a2 = math.radians(-120 + 240 * min(1.0, sl) * k / 24)
                for rad in (8, 9):
                    alpha = int(255 * (0.25 + 0.75 * k / 24) * max(0.0, fade))
                    dc.point((round(OX + 11 + rad * math.cos(a2)), round(OY + 8 + rad * math.sin(a2))),
                             fill=(255, 255, 255, alpha) if rad == 8 else (170, 230, 255, alpha))
        if p.get("dust") is not None:
            k = p["dust"]  # ninja smoke puff
            a = int(200 * (1 - k))
            for side in (-1, 1):
                for j, (dx, dy) in enumerate(((5, 0), (7, -1), (6, -2), (9, -1), (8, -3))):
                    x = OX + 7 + side * (dx + round(k * (4 + j)))
                    y = FEET_ROW - 1 + dy - round(k * (1 + j % 3))
                    du.rectangle((x, y, x + (j % 2), y), fill=(214, 218, 230, a))
        under.alpha_composite(cells)
        img = under.resize((self.W, self.H), Image.NEAREST)
        if abs(self.angle) > 0.5:
            img = img.rotate(self.angle, resample=Image.NEAREST, center=(self.FX, self.BODY_CY))
        self._chips = []
        if speech:
            sb, chips = self._speech_bubble(speech, options, pill=pill)
            sb = sb.resize((max(1, sb.width // SS), max(1, sb.height // SS)), Image.LANCZOS)
            lo = max(0, int(self.bounds[0] - self.x) + 2)
            hi = min(self.W, int(self.bounds[2] - self.x) - 2) - sb.width
            bx = int(max(lo, min(hi, self.FX - sb.width / 2))) if hi >= lo else max(0, int(self.FX - sb.width / 2))
            by = max(0, int((OY - 2) * self.P - sb.height))
            img.alpha_composite(sb, (bx, by))
            self._chips = [(bx + a / SS, by + b / SS, bx + c / SS, by + e / SS, v) for a, b, c, e, v in chips]
        return img

    # -- main loop -----------------------------------------------------------------------------------------
    def _keep_on_top(self) -> None:
        if self.hidden_fs:
            return
        for hwnd in (self._hwnd, self.plane.hwnd if self.plane and self.plane.visible else None):
            if hwnd and user32.IsWindowVisible(hwnd):
                user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def _run(self) -> None:
        try:
            self._setup()
            self.enabled = True
            self.media.start()
        except Exception as exc:
            log.warning("Desktop buddy disabled: %s", exc)
            return
        msg = ctypes.wintypes.MSG()
        now = time.perf_counter()
        st = {"t0": now, "speech": "", "speech_until": 0.0, "options": (), "idle": 0.0, "life_tick": now,
              "keys_seen": 0, "active_min": 0.0, "swallow_until": 0.0, "react": None, "react_until": 0.0}
        last_sig, last_pos, last_t = None, None, now
        while True:
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            try:
                while True:
                    self._command(self._q.get_nowait(), st)
                    last_sig = None
            except queue.Empty:
                pass
            try:
                now = time.perf_counter()
                dt, last_t = min(0.05, now - last_t), now
                st["idle"] = max(0.0, (kernel32.GetTickCount() - _last_input_tick()) / 1000)
                if now - st.get("top_check", 0.0) > 2:
                    st["top_check"] = now
                    self._keep_on_top()
                self._life_tick(st)
                self._every_second(st)
                self._tick(st, dt)
                self._plane_tick(now, dt)
                if now > st["speech_until"]:
                    st["speech"], st["options"] = "", ()
                speech, options, pill = st["speech"], st["options"], False
                if not speech and self.focus_until:
                    left = int(self.focus_until - time.time())
                    speech, pill = f"🍅 {max(0, left) // 60:02d}:{max(0, left) % 60:02d}", True
                if self.mode in ("tumble", "return", "drag"):
                    speech = ""
                p = self._pose(st, now)
                target = 255 if self.wanted and not self.hidden_fs else 0
                self._alpha += (target - self._alpha) * 0.35
                if abs(target - self._alpha) < 3:
                    self._alpha = float(target)
                moving = self.mode != "sit" or self.anim_t0 or (self.walk_to is not None) or self.dragging
                sig = (tuple(sorted((k, str(v)) for k, v in p.items())), round(self.angle), speech, options,
                       int(self._alpha), int(now * 12) if moving else int(now * 4))
                pos = (int(self.x), int(self.y))
                if sig != last_sig or self._last_img is None:
                    last_sig, last_pos = sig, pos
                    self._last_img = self.compose(p, speech, options, pill)
                    self._push(self._last_img, self._alpha)
                elif pos != last_pos:
                    last_pos = pos
                    self._push(self._last_img, self._alpha)
                fps = 60 if moving else 15
            except Exception:
                log.exception("desktop buddy frame failed")
                fps = 1
            time.sleep(1 / fps)

    def stats(self) -> dict:
        s = super().stats()
        s["away"] = False
        return s
