"""
Security + developer tools, tested over a real connection (own port, throwaway settings):
    python test_security_dev.py            (everything)
    python test_security_dev.py dev        (one part: phones, panic, guard, wifi, secrets, dev, preview)
Locking, muting, siren and photos are faked, so nothing happens to this laptop.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

import websockets

import bot_agent as bot
import dev_tools
import guard
import health
from dev_tools import DEV
from guard import GUARD

PORT = 18765
A, B = "a" * 32, "b" * 32
calls: list = []


def fake_everything() -> None:
    bot.CFG.clear()
    bot.CFG.update(pin="123456", port=PORT)
    bot.save_config = lambda: None
    GUARD.cfg, GUARD.save, GUARD.sessions = bot.CFG, lambda: None, lambda: bot.SESSIONS
    GUARD.alert = bot.push_alert
    DEV.tell, DEV.alert = bot.tell_trusted, bot.push_alert
    health.lock = lambda: calls.append("lock")
    guard.mute = lambda: calls.append("mute")
    GUARD.siren.start = lambda s: calls.append("siren")


class Phone:
    def __init__(self, ident=A, pin="123456", name="Phone"):
        self.hello = {"type": "hello", "pin": pin, "device_id": ident, "name": name}

    async def __aenter__(self):
        self.ws = await websockets.connect(f"ws://127.0.0.1:{PORT}", max_size=None)
        await self.ws.send(json.dumps(self.hello))
        self.first = json.loads(await asyncio.wait_for(self.ws.recv(), 5))
        return self

    async def __aexit__(self, *_):
        await self.ws.close()
        await asyncio.sleep(0.05)

    async def ask(self, want, timeout=20, **msg):
        if msg:
            await self.ws.send(json.dumps(msg))
        end = time.monotonic() + timeout
        while True:
            m = await asyncio.wait_for(self.ws.recv(), max(0.1, end - time.monotonic()))
            m = json.loads(m)
            if m["type"] == want:
                return m


async def test_phones():
    async with Phone(A) as a:
        assert a.first["type"] == "welcome" and "security" in a.first["features"]
        st = await a.ask("security", type="sec_get")
        assert st["trusted"] and len(st["phones"]) == 1 and st["phones"][0]["me"]
        assert A not in json.dumps(bot.CFG), "the phone's secret id must not be stored"
        async with Phone(B, name="Stranger") as b:  # right PIN, unknown phone
            assert b.first["type"] == "welcome"
            assert "Stranger" in (await a.ask("alert"))["message"]
            st = await b.ask("security", type="sec_get")
            assert not st["trusted"] and st["log"] == [] and len(st["phones"]) == 1
            me = st["phones"][0]["key"]
            st = await b.ask("security", type="sec_phone", key=me, action="trust")
            assert not st["trusted"], "a phone must not be able to trust itself"
            st = await b.ask("security", type="sec_option", name="trusted_only", on=False)
            assert not st["ok"]
            assert (await b.ask("dev_note", type="dev_projects"))["untrusted"]
            await a.ask("security", type="sec_option", name="trusted_only", on=True)
            assert (await b.ask("error"))["fatal"]
        async with Phone(B) as b:
            assert b.first["type"] == "error" and "approval" in b.first["message"]
        async with Phone("") as old:
            assert old.first["type"] == "error"
        await a.ask("security", type="sec_phone", key=me, action="trust")
        async with Phone(B) as b:
            assert b.first["type"] == "welcome"
            await a.ask("security", type="sec_phone", key=me, action="block")
            assert (await b.ask("error"))["fatal"]
        async with Phone(B) as b:
            assert "blocked" in b.first["message"]
        pin = (await a.ask("new_pin", type="sec_new_pin"))["pin"]
        assert bot.CFG["pin"] == pin and len(GUARD.phones) == 1
    bot.CFG["pin"] = "123456"
    GUARD.set_opt("trusted_only", False)


async def test_panic_and_pins():
    async with Phone(A) as a, Phone(B) as b:
        calls.clear()
        st = await a.ask("security", type="sec_panic")
        assert calls == ["lock", "mute"] and "Locked" in st["message"]
        assert "panic" in (await b.ask("error"))["message"]
    async with Phone(A) as a:
        for _ in range(5):
            async with Phone(B, pin="000000") as x:
                assert x.first["message"].startswith("Wrong PIN")
        assert "5 times" in (await a.ask("alert"))["title"]
        async with Phone(A) as x:
            assert "Too many" in x.first["message"]
    bot._bad_pins.clear()


def test_guard_mode():
    g = guard.Guard()
    g.cfg = {}
    t = 1000.0
    g.armed_at = t
    ok = dict(locked=True, charging=True, inputs=5, disks=0b100)
    assert g.check_guard(t + 1, 60, **ok) == ""
    assert g.check_guard(t + 2, 60, **ok) == ""
    assert "touched" in g.check_guard(t + 10, 1, **ok)
    g.last_phone_input = t + 20
    assert g.check_guard(t + 21, 1, **ok) == "", "using it from your phone is fine"
    assert "touched" in g.check_guard(t + 30, 1, **ok)
    assert "USB" in g.check_guard(t + 90, 80, **{**ok, "disks": 0b1100})
    assert "USB" in g.check_guard(t + 91, 80, **{**ok, "disks": 0b1100, "inputs": 6})
    assert "charger" in g.check_guard(t + 92, 80, **{**ok, "disks": 0b1100, "inputs": 6, "charging": False})
    assert g.check_guard(t + 93, 80, locked=False, charging=False, inputs=6, disks=0b1100) == "unlocked"


def test_wifi():
    g = guard.Guard()
    g.cfg = {"known_wifi": ["Home"], "security": {"strict_wifi": True}}
    g.net = ["Home"]
    assert g.admit(A, "x", "192.168.1.5", False)[0]
    g.net = ["Cafe"]
    assert not g.admit(A, "x", "192.168.1.5", False)[0]
    assert g.admit(A, "x", "100.64.0.5", True)[0]
    assert not g.admit(A, "x", "100.64.0.5", False)[0], "a 100.x address alone doesn't prove it's Tailscale"


def test_secrets(tmp: Path):
    key = "gsk_" + "Ab1" * 12
    assert guard.find_secret(f"x = '{key}'")[0] == "Groq key"
    assert key not in guard.redact(f"GROQ_API_KEY={key} password=hunter22")
    assert "hunter22" not in guard.redact("password=hunter22")
    assert guard.find_secret("https://github.com/a/b sk-learn task-force") is None
    (tmp / "app.py").write_text(f"a = 1\nKEY = '{key}'\n")
    (tmp / ".gitignore").write_text(".env\n")
    (tmp / ".env").write_text(f"K={key}")
    subprocess.run(["git", "-C", str(tmp), "add", "app.py", ".gitignore"], check=True, capture_output=True)
    r = dev_tools.scan_secrets(str(tmp))
    assert [(h["file"], h["line"], h["tracked"]) for h in r["hits"]] == [("app.py", 2, True)], r
    assert key not in json.dumps(r)


async def test_dev(tmp: Path):
    py = sys.executable
    (tmp / "ok.py").write_text("print('one')\nprint('\\x1b[31mtwo\\x1b[0m')\n")
    (tmp / "bad.py").write_text("raise ValueError('boom')\n")
    (tmp / "loop.py").write_text("import time\nwhile True:\n    print('tick'); time.sleep(.2)\n")
    (tmp / ".bot-commands.json").write_text(json.dumps(
        {"ok": f'"{py}" ok.py', "bad": f'"{py}" bad.py', "loop": f'"{py}" loop.py', "deploy": f'"{py}" ok.py'}))
    (tmp / "package.json").write_text('{"scripts": {"build": "x", "publish": "y"}}')
    names = {c["name"]: c["risky"] for c in dev_tools.commands(str(tmp))}
    assert names["ok"] is False and names["deploy"] and names["publish"] and names["git push"] and not names["build"]
    DEV.projects = [str(tmp)]
    async with Phone(A) as a:
        got = await a.ask("dev_projects", type="dev_projects")
        assert [p["path"] for p in got["items"]] == [str(tmp)]
        st = (await a.ask("dev_status"))["item"]
        assert st["ok"] and st["changed"] >= 5
        assert not (await a.ask("dev_note", type="dev_run", path="C:\\Windows", name="ok"))["ok"]
        assert not (await a.ask("dev_note", type="dev_run", path=str(tmp), name="del *"))["ok"]

        async def run(name):
            j = (await a.ask("dev_started", type="dev_run", path=str(tmp), name=name))["job"]
            while True:
                d = (await a.ask("dev_job"))["job"]
                if d["id"] == j["id"]:
                    return d, (await a.ask("dev_log", type="dev_log", id=j["id"]))["lines"]
        d, lines = await run("ok")
        assert d["code"] == 0 and lines == ["one", "two"], lines
        d, lines = await run("bad")
        assert d["code"] == 1 and "boom" in lines[-1]
        # risky: no safety word set -> refused; and the connection keeps working while it asks
        assert "Cancelled" in (await a.ask("dev_note", type="dev_run", path=str(tmp), name="deploy"))["message"]
        bot.security.set_word(bot.CFG, "mango")
        c = await a.ask("confirm", type="dev_run", path=str(tmp), name="deploy")
        await a.ask("dev_started", type="confirm_reply", id=c["id"], yes=True, keyword="mango")
        await a.ask("dev_job")
        j = (await a.ask("dev_started", type="dev_run", path=str(tmp), name="loop"))["job"]
        await a.ask("dev_output")
        d = (await a.ask("dev_job", type="dev_stop", id=j["id"]))["job"]
        assert d["stopped"] and not d["running"]


async def test_preview(tmp: Path):
    (tmp / "index.html").write_text("hello phone")
    srv = subprocess.Popen([sys.executable, "-m", "http.server", "18080", "--bind", "127.0.0.1"], cwd=tmp,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        await asyncio.sleep(1.5)
        async with Phone(A) as a:
            ports = (await a.ask("dev_ports", type="dev_ports"))["items"]
            mine = next(p for p in ports if p["port"] == 18080)
            pv = await a.ask("dev_preview", type="dev_preview", port=18080)
            url = f"http://127.0.0.1:{pv['public']}/"
            get = lambda: urllib.request.urlopen(url, timeout=5).read()  # noqa: E731
            assert await asyncio.to_thread(get) == b"hello phone"
            DEV.previews[18080].phone_ip = "10.9.9.9"  # any other device is refused
            try:
                await asyncio.to_thread(get)
                raise AssertionError("another device got in")
            except OSError:
                pass
            assert (await a.ask("dev_preview", type="dev_preview", port=1))["public"] == 0
            n = await a.ask("dev_note", type="dev_free_port", port=18080, pid=mine["pid"] + 1)
            assert not n["ok"]
            n = await a.ask("dev_note", type="dev_free_port", port=18080, pid=mine["pid"])
            assert n["ok"], n
    finally:
        srv.kill()
        DEV.close()


TESTS = {"phones": test_phones, "panic": test_panic_and_pins, "guard": test_guard_mode, "wifi": test_wifi,
         "secrets": test_secrets, "dev": test_dev, "preview": test_preview}


async def main(names):
    global PORT
    if len(names) == 1:  # parts can run side by side
        PORT += 1 + list(TESTS).index(names[0])
    server = await websockets.serve(bot.make_handler(bot.CFG), "127.0.0.1", PORT, max_size=1024 * 1024)
    for name in names:
        fake_everything()
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            args = [Path(d)] if name in ("secrets", "dev", "preview") else []
            started = time.monotonic()
            r = TESTS[name](*args)
            if asyncio.iscoroutine(r):
                await asyncio.wait_for(r, 45)
            print(f"ok {name} ({time.monotonic() - started:.1f}s)", flush=True)
    server.close()


if __name__ == "__main__":
    import traceback
    sys.stdout.reconfigure(encoding="utf-8")
    code = 1
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(main(sys.argv[1:] or list(TESTS)))
        code = 0
    except BaseException:
        traceback.print_exc()
    DEV.close()
    sys.stdout.flush()
    os._exit(code)
