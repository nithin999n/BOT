"""
BOT's security guard.

* Trusted phones: every phone has its own secret id. You see who connects, and can trust, kick, block
  or forget phones. "Trusted phones only" refuses everyone else, even with the right PIN.
* Guard mode: lock the laptop and walk away. If someone touches it, unplugs the charger or plugs in a
  USB device, you get an alert and a photo (and a siren if you want).
* Watched sign: whenever a phone uses the laptop's camera or mic, the laptop shows it on screen.
  There is no switch for this on purpose: if someone else ever gets in, you can see it.
* Alerts: a new app used the camera / mic, a new program starts with Windows, new Wi-Fi, wrong PINs.
* Panic button, find-my-laptop siren, new PIN, clipboard guard, security check-up and a security diary.

Everything runs on this laptop; nothing is sent to any online service.
"""
from __future__ import annotations

import asyncio
import ctypes
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import struct
import subprocess
import threading
import time
import wave
import winreg
from datetime import datetime
from pathlib import Path

import health

log = logging.getLogger("bot")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULTS = {
    "trusted_only": False,   # refuse phones you haven't trusted, even with the right PIN
    "strict_wifi": False,    # on unknown Wi-Fi only accept phones over Tailscale
    "spy_alert": True,       # a new app used the camera / mic
    "startup_alert": True,   # a new program starts with Windows
    "clip_guard": False,     # clear copied passwords / keys after a minute
    "siren": False,          # guard mode also plays a siren
}
MAX_EVENTS = 80
ARM_DELAY = 10               # seconds to walk away after switching guard mode on
CLIP_SECONDS = 60

# Things that must never leak: (what it is, pattern). Also used by the developer tools.
SECRET_PATTERNS = [
    ("Groq key", r"\bgsk_[A-Za-z0-9]{20,}"),
    ("Anthropic key", r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    ("OpenAI key", r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{32,}"),
    ("Google API key", r"\bAIza[0-9A-Za-z_\-]{35}"),
    ("GitHub token", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    ("AWS key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("Slack token", r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    ("Stripe key", r"\b[sr]k_live_[A-Za-z0-9]{16,}"),
    ("Private key", r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    ("Database password", r"\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^\s:/@]+:[^\s@/]{4,}@"),
]
_SECRETS = [(name, re.compile(p)) for name, p in SECRET_PATTERNS]


def find_secret(text: str) -> tuple[str, str] | None:
    """(kind, the secret) for the first thing in the text that looks like a key or password."""
    for name, rx in _SECRETS:
        m = rx.search(text)
        if m:
            return name, m.group(0)
    return None


def redact(text: str) -> str:
    for name, rx in _SECRETS:
        text = rx.sub(f"[{name} hidden]", text)
    return re.sub(r"(?i)\b([\w\-]*(?:password|passwd|secret|token|api[_\-]?key)[\w\-]*\s*[=:]\s*)(['\"]?)[^\s'\"]{4,}",
                  r"\1\2[hidden]", text)


def _powershell(script: str, timeout: float = 25) -> str:
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                           capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW)
        return r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


# ---- what Windows can tell us ------------------------------------------------------------------------
def input_devices() -> int:
    """How many keyboards / mice / other input devices are plugged in."""
    n = ctypes.c_uint(0)
    size = 16 if ctypes.sizeof(ctypes.c_void_p) == 8 else 8  # sizeof(RAWINPUTDEVICELIST)
    ctypes.windll.user32.GetRawInputDeviceList(None, ctypes.byref(n), size)
    return n.value


def drives() -> int:
    return ctypes.windll.kernel32.GetLogicalDrives()


def networks() -> list[str]:
    """Names of the networks this laptop is on (without Tailscale)."""
    out = _powershell("(Get-NetConnectionProfile | Where-Object { $_.InterfaceAlias -notlike '*Tailscale*' "
                      "-and $_.IPv4Connectivity -ne 'Disconnected' -and $_.IPv4Connectivity -ne 'NoTraffic' }).Name")
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


_CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"


def _subkeys(key) -> list[str]:
    out = []
    try:
        while True:
            out.append(winreg.EnumKey(key, len(out)))
    except OSError:
        return out


def capture_apps() -> dict[str, bool]:
    """{"webcam|app": in use right now} for every app that ever used the camera or microphone."""
    found: dict[str, bool] = {}
    for cap in ("webcam", "microphone"):
        for sub in ("", r"\NonPackaged"):
            path = rf"{_CONSENT}\{cap}{sub}"
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as root:
                    names = _subkeys(root)
            except OSError:
                continue
            for name in names:
                if name == "NonPackaged":
                    continue
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{path}\{name}") as k:
                        start = winreg.QueryValueEx(k, "LastUsedTimeStart")[0]
                        stop = winreg.QueryValueEx(k, "LastUsedTimeStop")[0]
                except OSError:
                    continue
                if not start:
                    continue
                app = re.sub(r"app-[\d.]+", "app", name)  # Discord & co. move to a new folder every update
                key = f"{cap}|{app}"
                found[key] = found.get(key, False) or stop == 0
    return found


def app_name(key: str) -> str:
    app = key.split("|", 1)[1]
    if "#" in app:
        return app.rsplit("#", 1)[1]
    return app.split("_", 1)[0].rsplit(".", 1)[-1]


def startup_programs() -> dict[str, str]:
    """Everything that starts by itself when you sign in: {name: command}."""
    out: dict[str, str] = {}
    run = r"Software\Microsoft\Windows\CurrentVersion\Run"
    for hive, path, tag in ((winreg.HKEY_CURRENT_USER, run, "user"), (winreg.HKEY_LOCAL_MACHINE, run, "all"),
                            (winreg.HKEY_LOCAL_MACHINE, r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run",
                             "all32"),
                            (winreg.HKEY_CURRENT_USER, run + "Once", "once")):
        try:
            with winreg.OpenKey(hive, path) as k:
                i = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    out[f"{tag}:{name}"] = str(value)
                    i += 1
        except OSError:
            continue
    for base in (os.environ.get("APPDATA", ""), os.environ.get("ProgramData", "")):
        folder = Path(base) / "Microsoft/Windows/Start Menu/Programs/Startup"
        try:
            for f in folder.iterdir():
                if f.name.lower() != "desktop.ini":
                    out[f"folder:{f.name}"] = str(f)
        except OSError:
            continue
    return out


# ---- siren --------------------------------------------------------------------------------------------
def _siren_wav() -> bytes:
    rate, frames, phase = 22050, bytearray(), 0.0
    for i in range(rate):  # one second, sweeping up and down
        phase += 2 * math.pi * (900 + 600 * math.sin(2 * math.pi * 2 * i / rate)) / rate
        frames += struct.pack("<h", int(26000 * math.sin(phase)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return buf.getvalue()


class Siren:
    """Loud, even when the laptop is muted. Puts your volume back afterwards."""

    def __init__(self):
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def on(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, seconds: float = 12) -> None:
        if self.on:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(seconds,), name="siren", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self, seconds: float) -> None:
        import winsound
        ep = old = None
        try:
            ep = speakers()
            old = (ep.GetMasterVolumeLevelScalar(), ep.GetMute())
            ep.SetMute(0, None)
            ep.SetMasterVolumeLevelScalar(1.0, None)
        except Exception as exc:
            log.info("Siren: couldn't raise the volume (%s)", exc)
        try:
            data, end = _siren_wav(), time.monotonic() + seconds
            while time.monotonic() < end and not self._stop.is_set():
                winsound.PlaySound(data, winsound.SND_MEMORY)
        except Exception as exc:
            log.warning("Siren failed: %s", exc)
        finally:
            if ep is not None and old is not None:
                try:
                    ep.SetMasterVolumeLevelScalar(old[0], None)
                    ep.SetMute(old[1], None)
                except Exception:
                    pass


def speakers():
    """The main volume control (call from a worker thread)."""
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    comtypes.CoInitialize()
    dev = AudioUtilities.GetSpeakers()
    raw = getattr(dev, "_dev", dev)
    iface = raw.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return ctypes.cast(iface, ctypes.POINTER(IAudioEndpointVolume))


def mute() -> None:
    try:
        speakers().SetMute(1, None)
    except Exception as exc:
        log.info("Couldn't mute: %s", exc)


# ---- the "you're being watched" sign ------------------------------------------------------------------
class WatchedSign:
    def __init__(self):
        self.text = ""
        self._win = None

    def show(self, text: str) -> None:
        if text == self.text:
            return
        self.text = text
        import pet_ui
        pet_ui._ensure()
        pet_ui._q.put(self._draw)

    def _draw(self, root) -> None:
        import tkinter as tk
        if self._win is not None:
            self._win.destroy()
            self._win = None
        if not self.text:
            return
        win = tk.Toplevel(root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        tk.Label(win, text=self.text, bg="#B3261E", fg="#FFFFFF", font=("Segoe UI", 10, "bold"),
                 padx=14, pady=5).pack()
        win.update_idletasks()
        win.geometry(f"+{(win.winfo_screenwidth() - win.winfo_width()) // 2}+0")
        self._win = win


# ---- the guard ----------------------------------------------------------------------------------------
def phone_key(device_id: str) -> str:
    """What we store instead of the phone's secret id."""
    return hashlib.sha256(device_id.encode("utf-8")).hexdigest()[:24]


class Guard:
    def __init__(self):
        self.cfg: dict = {}
        self.save = lambda: None
        self.sessions = lambda: []           # connected phones
        self.alert = None                    # async (dict) -> None: tell the phones
        self.photo = None                    # async (alert dict) -> None: webcam photo, sent to the phone
        self.busy = lambda: False            # BOT itself is using the mouse / keyboard
        self.uses = lambda: (False, False)   # (camera, mic) streaming to a phone
        self.local_ip = lambda: ""
        self.siren = Siren()
        self.sign = WatchedSign()
        self.net: list[str] = []
        self.armed_at = 0.0                  # 0 = off; can be a few seconds in the future
        self._base: dict = {}
        self._was_locked = False
        self._last_trigger = 0.0
        self.last_phone_input = 0.0
        self._in_use: set[str] = set()
        self._photo_until = 0.0

    # -- settings ---------------------------------------------------------------------------------------
    def opt(self, name: str) -> bool:
        return bool(self.cfg.get("security", {}).get(name, DEFAULTS[name]))

    def set_opt(self, name: str, on: bool) -> None:
        self.cfg.setdefault("security", {})[name] = bool(on)
        self.save()

    @property
    def phones(self) -> dict:
        return self.cfg.setdefault("phones", {})

    # -- diary ------------------------------------------------------------------------------------------
    def event(self, title: str, message: str = "", kind: str = "info") -> dict:
        items = self.cfg.setdefault("security_log", [])
        items.append({"at": int(time.time()), "kind": kind, "title": title, "message": message})
        del items[:-MAX_EVENTS]
        self.save()
        log.info("Security: %s %s", title, message)
        return {"kind": "security", "title": title, "message": message, "time": datetime.now().strftime("%H:%M")}

    async def warn(self, title: str, message: str) -> None:
        a = self.event(title, message, "warn")
        if self.alert:
            await self.alert(a)

    # -- who may connect (the PIN was already right) ------------------------------------------------------
    def unknown_wifi(self) -> list[str]:
        known = self.cfg.get("known_wifi", [])
        return [n for n in self.net if n not in known]

    def admit(self, device_id: str, name: str, ip: str, via_tailscale: bool) -> tuple[bool, str, str, bool]:
        """-> (allowed, why not, phone key, is this phone new?)"""
        local = ip in ("127.0.0.1", "::1")
        if self.opt("strict_wifi") and not via_tailscale and not local and self.unknown_wifi():
            return False, "This laptop is on a Wi-Fi it doesn't know. Turn on Tailscale on your phone to connect.", "", False
        if not re.fullmatch(r"[0-9a-f]{32}", device_id or ""):  # BOT app before v1.5
            if self.opt("trusted_only"):
                return False, "Only trusted phones can connect. Update the BOT app first.", "", False
            return True, "", "", False
        key = phone_key(device_id)
        now, p = int(time.time()), self.phones.get(key)
        new = p is None
        if new:
            # the very first phone is yours; later ones have to be trusted by you
            first = not any(q.get("trusted") for q in self.phones.values())
            p = self.phones[key] = {"name": (name or "Phone")[:40], "first": now, "trusted": first, "blocked": False}
            untrusted = sorted((q["last"], k) for k, q in self.phones.items() if not q["trusted"] and "last" in q)
            for _, k in untrusted[:-10]:  # don't let strangers fill the list
                if not self.phones[k]["blocked"]:
                    del self.phones[k]
        p["last"], p["ip"] = now, ip
        self.save()
        if p["blocked"]:
            return False, "This phone is blocked.", key, new
        if self.opt("trusted_only") and not p["trusted"]:
            return False, ("Waiting for approval: trust this phone from your other phone, or on the laptop "
                           "(BOT tray icon → Trust the newest phone). Then connect again."), key, new
        return True, "", key, new

    def trusted(self, key: str) -> bool:
        p = self.phones.get(key)
        return bool(p and p.get("trusted") and not p.get("blocked"))

    def trust_newest(self) -> str:
        """From the laptop's tray icon."""
        waiting = [(p.get("last", 0), k) for k, p in self.phones.items() if not p["trusted"] and not p["blocked"]]
        if not waiting:
            return "No phone is waiting. Connect from the phone first."
        key = max(waiting)[1]
        self.phones[key]["trusted"] = True
        self.event("Phone trusted", f"{self.phones[key]['name']} (on the laptop)")
        return f"{self.phones[key]['name']} is trusted now. Connect again on the phone."

    # -- guard mode --------------------------------------------------------------------------------------
    @property
    def armed(self) -> bool:
        return self.armed_at > 0

    def arm(self) -> None:
        self.armed_at = time.time() + ARM_DELAY
        self._base = {}
        self._was_locked = False
        self.event("Guard mode on")

    def disarm(self, why: str = "") -> None:
        if self.armed:
            self.armed_at = 0.0
            self.siren.stop()
            self.event("Guard mode off", why)

    def note_phone_input(self) -> None:
        """You're using the laptop from your phone: that's not a stranger."""
        self.last_phone_input = time.time()

    def check_guard(self, now: float, idle: float, locked: bool, charging: bool, inputs: int, disks: int) -> str:
        """What just happened to the guarded laptop ("" = nothing)."""
        state = {"charging": charging, "inputs": inputs, "disks": disks}
        old, self._base = self._base, state
        if not old:
            return ""
        if self._was_locked and not locked:
            return "unlocked"
        self._was_locked = self._was_locked or locked
        if old["charging"] and not charging:
            return "The charger was unplugged"
        if inputs > old["inputs"] or disks & ~old["disks"]:
            return "A USB device was plugged in"
        touched = now - idle
        if touched > self.armed_at + 0.5 and touched - self.last_phone_input > 1.5 and touched > self._last_trigger \
                and not self.busy():
            return "Someone touched the keyboard or mouse"
        return ""

    async def _guard_tick(self) -> None:
        now = time.time()
        if now < self.armed_at:
            return
        if not self._base:
            health.lock()
        ps = await asyncio.to_thread(health.snapshot)
        what = self.check_guard(now, health.idle_seconds(), await asyncio.to_thread(health.is_locked),
                                ps["charging"], input_devices(), drives())
        if not what:
            return
        if what == "unlocked":
            self.disarm("The laptop was unlocked with the Windows password")
            await self.warn("Laptop unlocked 🔓", "Someone signed in with your Windows password. Guard mode is off now.")
            return
        if now - self._last_trigger < 20:
            return
        self._last_trigger = now
        health.lock()
        if self.opt("siren"):
            self.siren.start(12)
        a = self.event("Guard alert 🚨", what, "danger")
        if self.photo:
            self._photo_until = now + 15
            try:
                await self.photo(a)
            except Exception:
                log.exception("Guard photo failed")
        if self.alert:
            await self.alert(a)

    # -- background checks ------------------------------------------------------------------------------
    async def run_forever(self) -> None:
        tick, last = 0, time.time()
        ip = None
        clip = {"seq": ctypes.windll.user32.GetClipboardSequenceNumber(), "until": 0.0}
        boot = time.time() - ctypes.c_uint64(ctypes.windll.kernel32.GetTickCount64()).value / 1000
        if time.time() - boot < 300:
            await self.warn("Laptop turned on", f"at {datetime.fromtimestamp(boot):%I:%M %p}")
        while True:
            now = time.time()
            if now - last > 60:
                self.event("Laptop woke up", f"after sleeping {round((now - last) / 60)} min")
            last = now
            try:
                cam, mic = self.uses()
                self.sign.show("" if not (cam or mic) else
                               "●  A phone is using this laptop's " +
                               ("camera and microphone" if cam and mic else "camera" if cam else "microphone"))
                if self.armed:
                    await self._guard_tick()
                if self.opt("clip_guard"):
                    await asyncio.to_thread(self._clip_tick, clip)
                if tick % 4 == 1 and self.opt("spy_alert"):
                    await self._spy_tick(cam, mic)
                if tick % 60 == 5 and self.opt("startup_alert"):
                    await self._startup_tick()
                if tick % 15 == 2:
                    cur = self.local_ip()
                    if cur != ip:
                        ip = cur
                        await self._net_tick()
            except Exception:
                log.exception("security check failed")
            tick += 1
            await asyncio.sleep(1)

    async def _spy_tick(self, cam: bool, mic: bool) -> None:
        apps = await asyncio.to_thread(capture_apps)
        known = self.cfg.get("capture_known")
        if known is None:  # first run: everything you've used so far is fine
            self.cfg["capture_known"] = sorted(apps)
            self.save()
            known = self.cfg["capture_known"]
        using = {k for k, on in apps.items() if on}
        for key in sorted(using - self._in_use):
            what = "camera" if key.startswith("webcam|") else "microphone"
            if app_name(key).lower() in ("python.exe", "pythonw.exe"):
                mine = (cam or time.time() < self._photo_until) if what == "camera" else mic
                if mine or key in known:
                    continue
            if key not in known:
                known.append(key)
                await self.warn(f"New app using your {what} 👀",
                                f"{app_name(key)} just used the {what} for the first time.")
        self._in_use = using

    async def _startup_tick(self) -> None:
        now = await asyncio.to_thread(startup_programs)
        known = self.cfg.get("startup_known")
        if known is None:
            self.cfg["startup_known"] = sorted(now)
            self.save()
            return
        for key in sorted(set(now) - set(known)):
            known.append(key)
            await self.warn("New program starts with Windows", f"{key.split(':', 1)[1]}: {now[key][:120]}")

    async def _net_tick(self) -> None:
        self.net = await asyncio.to_thread(networks)
        if self.cfg.get("known_wifi") is None:
            if self.net:
                self.cfg["known_wifi"] = list(self.net)
                self.save()
            return
        new = self.unknown_wifi()
        if new:
            await self.warn("New network 📶", f"Your laptop joined “{', '.join(new)}”.")

    def _clip_tick(self, st: dict) -> None:
        import pyperclip
        seq = ctypes.windll.user32.GetClipboardSequenceNumber()
        if seq != st["seq"]:
            st["seq"], st["until"] = seq, 0.0
            try:
                hit = find_secret(pyperclip.paste() or "")
            except Exception:
                return
            if hit:
                st["until"] = time.time() + CLIP_SECONDS
                self.event("Secret copied", f"{hit[0]}: I'll clear the clipboard in a minute")
        elif st["until"] and time.time() > st["until"]:
            st["until"] = 0.0
            pyperclip.copy("")
            st["seq"] = ctypes.windll.user32.GetClipboardSequenceNumber()
            log.info("Clipboard guard: cleared a copied secret")

    # -- check-up ---------------------------------------------------------------------------------------
    def checkup(self, safety_word: bool) -> list[dict]:
        raw = _powershell(
            "$d = Get-MpComputerStatus -ErrorAction SilentlyContinue; "
            "$f = @(Get-NetFirewallProfile | Where-Object { $_.Enabled -ne 'True' }).Count; "
            "@{rt=$d.RealTimeProtectionEnabled; age=$d.AntivirusSignatureAge; mode=$d.AMRunningMode; fwoff=$f} "
            "| ConvertTo-Json -Compress", 40)
        try:
            d = json.loads(raw)
        except ValueError:
            d = {}
        out = []

        def add(ok, title: str, fix: str) -> None:
            out.append({"ok": ok, "title": title, "fix": "" if ok else fix})

        if d.get("rt") is None:
            add(None, "Antivirus", "Couldn't read Windows Defender's status.")
        else:
            add(bool(d["rt"]), "Real-time antivirus", "Turn on Windows Security → Virus & threat protection.")
            add((d.get("age") or 0) <= 7, "Antivirus up to date", "Open Windows Security and check for updates.")
        if d:
            add(d.get("fwoff") == 0, "Windows firewall", "Turn it on in Windows Security → Firewall.")
        add(safety_word, "Safety word set", "Set it in the app: ⋮ menu → Set safety word.")
        add(self.opt("trusted_only"), "Trusted phones only", "Switch it on so the PIN alone isn't enough to get in.")
        add(not self.unknown_wifi() or self.opt("strict_wifi"), "Known Wi-Fi",
            "You're on a new network. Trust it, or switch on “Tailscale only on new Wi-Fi”.")
        return out

    # -- phone page -------------------------------------------------------------------------------------
    def state(self, sess) -> dict:
        me = self.trusted(sess.phone)
        online = {s.phone for s in self.sessions()}
        phones = [{"key": k, "name": p["name"], "trusted": p["trusted"], "blocked": p["blocked"],
                   "last": p.get("last", 0), "ip": p.get("ip", ""), "online": k in online, "me": k == sess.phone}
                  for k, p in sorted(self.phones.items(), key=lambda kv: -kv[1].get("last", 0))]
        return {"trusted": me, "guard": self.armed, "arm_in": max(0, round(self.armed_at - time.time())) if self.armed else 0,
                "siren_on": self.siren.on, "options": {k: self.opt(k) for k in DEFAULTS},
                "phones": phones if me else [p for p in phones if p["me"]],
                "wifi": self.net, "new_wifi": self.unknown_wifi(),
                "log": list(reversed(self.cfg.get("security_log", []))) if me else []}

    def new_pin(self) -> str:
        self.cfg["pin"] = f"{secrets.randbelow(10 ** 6):06d}"
        self.event("PIN changed")
        return self.cfg["pin"]


GUARD = Guard()
