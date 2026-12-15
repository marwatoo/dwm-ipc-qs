#!/usr/bin/env python3
"""
btui.py - a pretty Bluetooth manager for the terminal.

A TUI on top of `bluetoothctl` (BlueZ), standard library only (curses),
Python 3.8+. Shows connected, paired and nearby devices with icons, battery
and signal strength; connect, disconnect, pair (PIN / passkey prompts
included), trust, forget, scan and switch the adapter on or off.

Usage
    btui.py [--demo] [--list] [--connected] [--no-icons]
    btui.py --tray [--tray-icon NAME] [--no-popups] [--demo]

    --demo        fake adapter and devices, to preview the interface
    --list        print all known devices and exit
    --connected   print only connected device names and exit (status bars!)
    --no-icons    plain text instead of Nerd Font icons
    --tray        tray icon with a drop-down Bluetooth menu: power and scan switches, devices
                  grouped Connected / Paired / Nearby, each with connect / disconnect / pair /
                  trust / forget. PIN and passkey prompts open as dialogs, results as desktop
                  notifications. X11 only; needs PyGObject + GTK3 (python-gobject, gtk3); the
                  menu uses your GTK theme (adw-gtk3 etc). No terminal needed.

Keys
    j k / arrows    move                Enter   connect / disconnect (pairs first if needed)
    c   d           connect / disconnect          p  pair      t  trust on/off
    x               forget (remove)               s  scan on/off
    P               adapter power on/off          a  show / hide unnamed devices
    r               refresh now                   q  quit

Tray on polybar + bspwm (polybar draws an XEmbed tray; only one bar can own it):
    ; polybar config, then add "tray" to modules-right
    [module/tray]
    type = internal/tray
    tray-size = 60%
    tray-spacing = 8px
    ; (polybar < 3.7: tray-position = right in the bar section instead)

    # ~/.config/bspwm/bspwmrc  (after polybar starts)
    pgrep -f "btui.py --tray" >/dev/null || python3 ~/.config/bspwm/btui.py --tray &

    The built-in icon is blue with a device connected, slate when on and idle, grey with a red
    slash when off; an amber dot means scanning or busy. --tray-icon bluetooth uses the theme's.

Needs `bluetoothctl` (package bluez-utils / bluez) and the bluetooth service
running. As a dwm scratchpad:
    static const char *scratchpad6cmd[] = { "st", "-t", scratchpad6name,
        "-c", scratchpad6name, "-g", "90x28",
        "-e", "python3", "/home/YOU/.config/dwm/btui.py", NULL };
"""

import argparse
import curses
import locale
import os
import queue
import random
import re
import select
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

# ---------------------------------------------------------------------------
#  SETTINGS - tweak these
# ---------------------------------------------------------------------------

USE_ICONS = True
POLL_SECONDS = 3.0          # how often device state is refreshed
SCAN_SECONDS = 60           # one scan session lasts this long, press s again to extend
CONNECT_TIMEOUT = 25
PAIR_TIMEOUT = 60
SHOW_UNNAMED = False        # hide nearby devices that only have a MAC address

ICONS = {
    "headphones": "", "speaker": "", "keyboard": "",
    "mouse": "", "gamepad": "", "phone": "",
    "computer": "", "watch": "", "printer": "",
    "camera": "", "tv": "", "mic": "",
    "generic": "", "bluetooth": "",
}
KIND_LABEL = {
    "headphones": "Headphones", "speaker": "Speaker", "keyboard": "Keyboard",
    "mouse": "Mouse / pointer", "gamepad": "Game controller", "phone": "Phone",
    "computer": "Computer", "watch": "Wearable", "printer": "Printer",
    "camera": "Camera", "tv": "Display", "mic": "Microphone",
    "generic": "Bluetooth device",
}
ICON_TO_KIND = {
    "audio-headset": "headphones", "audio-headphones": "headphones",
    "audio-card": "speaker", "audio-speakers": "speaker",
    "input-keyboard": "keyboard", "input-mouse": "mouse",
    "input-tablet": "mouse", "input-gaming": "gamepad", "phone": "phone",
    "computer": "computer", "printer": "printer", "camera-photo": "camera",
    "camera-video": "camera", "video-display": "tv", "modem": "phone",
}
NAME_HINTS = [
    ("airpods", "headphones"), ("buds", "headphones"), ("headset", "headphones"),
    ("headphone", "headphones"), ("wh-", "headphones"), ("wf-", "headphones"),
    ("keyboard", "keyboard"), ("keychron", "keyboard"), ("mouse", "mouse"),
    ("mx master", "mouse"), ("trackpad", "mouse"), ("speaker", "speaker"),
    ("soundbar", "speaker"), ("jbl", "speaker"), ("boom", "speaker"),
    ("watch", "watch"), ("band", "watch"), ("controller", "gamepad"),
    ("gamepad", "gamepad"), ("dualsense", "gamepad"), ("xbox", "gamepad"),
    ("pixel", "phone"), ("iphone", "phone"), ("galaxy", "phone"),
    ("tv", "tv"), ("printer", "printer"),
]
UUID_SHORT = {
    "Audio Sink": "A2DP", "Audio Source": "A2DP", "Advanced Audio Distribu": "A2DP",
    "Handsfree": "HFP", "Headset": "HSP", "Human Interface Device": "HID",
    "A/V Remote Control": "AVRCP", "Handsfree Audio Gateway": "HFP",
}

# name -> (fg256, bg256, bold, fg8, bg8)
STYLES = {
    "none":    (-1, -1, False, -1, -1),
    "title":   (75, -1, True, 4, -1),
    "dim":     (244, -1, False, 7, -1),
    "faint":   (240, -1, False, 7, -1),
    "text":    (252, -1, False, 7, -1),
    "bold":    (255, -1, True, 7, -1),
    "green":   (114, -1, True, 2, -1),
    "blue":    (75, -1, True, 4, -1),
    "amber":   (221, -1, True, 3, -1),
    "red":     (203, -1, True, 1, -1),
    "pink":    (175, -1, False, 5, -1),
    "pill_on": (16, 114, True, 0, 2),
    "pill_off": (16, 203, True, 0, 1),
    "pill_scan": (16, 221, True, 0, 3),
    "pill_busy": (16, 75, True, 0, 4),
    "sect_c":  (114, -1, True, 2, -1),
    "sect_p":  (110, -1, True, 4, -1),
    "sect_n":  (221, -1, True, 3, -1),
    "rule":    (238, -1, False, 7, -1),
    "foot":    (244, 236, False, 7, 0),
    "foot_k":  (75, 236, True, 4, 0),
    "prompt":  (16, 221, True, 0, 3),
}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


# ---------------------------------------------------------------------------
#  text helpers
# ---------------------------------------------------------------------------

def cwidth(ch):
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def swidth(s):
    return sum(cwidth(c) for c in s)


def clip(s, width):
    out, w = [], 0
    for c in s:
        cw = cwidth(c)
        if w + cw > width:
            break
        out.append(c)
        w += cw
    return "".join(out)


def fit(s, width):
    if width <= 0:
        return ""
    return s if swidth(s) <= width else clip(s, width - 1) + "…"


ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|[\x01\x02\r]")


def strip_ansi(s):
    return ANSI.sub("", s)


# ---------------------------------------------------------------------------
#  data model + parsers
# ---------------------------------------------------------------------------

class Device:
    def __init__(self, mac):
        self.mac = mac
        self.name = mac
        self.has_name = False
        self.icon = ""
        self.cls = None
        self.paired = False
        self.trusted = False
        self.connected = False
        self.blocked = False
        self.rssi = None
        self.battery = None
        self.uuids = []

    def kind(self):
        k = ICON_TO_KIND.get(self.icon)
        if k:
            return k
        low = self.name.lower()
        for needle, kind in NAME_HINTS:
            if needle in low:
                return kind
        if self.cls is not None:
            major = (self.cls >> 8) & 0x1F
            if major == 1:
                return "computer"
            if major == 2:
                return "phone"
            if major == 4:
                return "headphones"
            if major == 5:
                minor = (self.cls >> 6) & 3
                return "keyboard" if minor == 1 else "mouse" if minor == 2 else "gamepad"
            if major == 6:
                return "printer"
            if major == 7:
                return "watch"
        return "generic"

    def profiles(self):
        seen = []
        for u in self.uuids:
            for key, short in UUID_SHORT.items():
                if u.startswith(key) and short not in seen:
                    seen.append(short)
        return seen


def parse_devices(text):
    return re.findall(r"^Device\s+([0-9A-Fa-f:]{17})\s*(.*)$", strip_ansi(text), re.M)


def parse_info(mac, text, fallback_name=""):
    d = Device(mac.upper())
    name = ""
    alias = ""
    for raw in strip_ansi(text).splitlines():
        line = raw.strip()
        if line.startswith("Device ") and ":" in line and "(" in line:
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if k == "UUID":
            d.uuids.append(re.sub(r"\s*\([0-9a-fA-F-]{36}\)\s*$", "", v).strip())
        elif k == "Name":
            name = v
        elif k == "Alias":
            alias = v
        elif k == "Icon":
            d.icon = v
        elif k == "Class":
            try:
                d.cls = int(v, 16)
            except ValueError:
                pass
        elif k == "Paired":
            d.paired = v.lower() == "yes"
        elif k == "Trusted":
            d.trusted = v.lower() == "yes"
        elif k == "Connected":
            d.connected = v.lower() == "yes"
        elif k == "Blocked":
            d.blocked = v.lower() == "yes"
        elif k == "RSSI":
            m = re.search(r"\((-?\d+)\)", v) or re.search(r"(-?\d+)", v)
            if m:
                d.rssi = int(m.group(1))
        elif k == "Battery Percentage":
            m = re.search(r"\((\d+)\)", v) or re.search(r"(\d+)", v)
            if m:
                d.battery = int(m.group(1))
    shown = alias or name or fallback_name
    mac_dashes = mac.replace(":", "-").upper()
    d.has_name = bool(shown) and shown.upper() != mac_dashes and shown.upper() != mac.upper()
    d.name = shown if d.has_name else mac.upper()
    return d


def parse_show(text):
    a = {"powered": False, "discovering": False, "discoverable": False,
         "pairable": False, "name": "", "address": ""}
    for raw in strip_ansi(text).splitlines():
        line = raw.strip()
        m = re.match(r"^Controller\s+([0-9A-Fa-f:]{17})", line)
        if m:
            a["address"] = m.group(1).upper()
            continue
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if k == "Alias" or (k == "Name" and not a["name"]):
            a["name"] = v
        elif k in ("Powered", "Discovering", "Discoverable", "Pairable"):
            a[k.lower()] = v.lower() == "yes"
    return a


# ---------------------------------------------------------------------------
#  backends
# ---------------------------------------------------------------------------

class BackendError(Exception):
    pass


class BlueZ:
    """Talks to the real adapter through bluetoothctl."""

    def __init__(self):
        if not shutil.which("bluetoothctl"):
            raise BackendError("bluetoothctl not found. Install bluez-utils (Arch) or bluez, "
                               "or try --demo to preview the interface.")
        self.scan_proc = None

    def ctl(self, *args, timeout=15):
        try:
            p = subprocess.run(["bluetoothctl", *args], capture_output=True, text=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "timed out"
        except OSError as e:
            return 127, str(e)
        return p.returncode, strip_ansi(p.stdout + p.stderr)

    @staticmethod
    def failure(out, default):
        for line in out.splitlines():
            if "Failed" in line or "not available" in line or "Error" in line:
                text = line.strip().split("]# ")[-1]
                return re.sub(r"^Failed to \w+:\s*", "", text)[:90]
        return default

    # ---- reading ----------------------------------------------------------

    def adapter(self):
        rc, out = self.ctl("show", timeout=6)
        if "No default controller" in out or "Controller" not in out:
            return None
        return parse_show(out)

    def devices(self):
        rc, out = self.ctl("devices", timeout=8)
        pairs = parse_devices(out)
        if not pairs:
            return []

        def one(p):
            mac, name = p
            _, info = self.ctl("info", mac, timeout=6)
            return parse_info(mac, info, name)
        with ThreadPoolExecutor(max_workers=6) as ex:
            return list(ex.map(one, pairs))

    # ---- actions ----------------------------------------------------------

    def connect(self, mac, say=None):
        rc, out = self.ctl("connect", mac, timeout=CONNECT_TIMEOUT)
        if "Connection successful" in out:
            return True, "connected"
        return False, self.failure(out, "could not connect (is the device on and in range?)")

    def disconnect(self, mac, say=None):
        rc, out = self.ctl("disconnect", mac, timeout=10)
        if "Successful" in out or "successful" in out:
            return True, "disconnected"
        return False, self.failure(out, "could not disconnect")

    def trust(self, mac, on):
        rc, out = self.ctl("trust" if on else "untrust", mac, timeout=8)
        return ("succeeded" in out), ("trusted" if on else "untrusted") \
            if "succeeded" in out else self.failure(out, "trust change failed")

    def remove(self, mac):
        rc, out = self.ctl("remove", mac, timeout=10)
        if "has been removed" in out:
            return True, "removed"
        return False, self.failure(out, "could not remove")

    def power(self, on):
        rc, out = self.ctl("power", "on" if on else "off", timeout=10)
        return ("succeeded" in out), ("powered on" if on else "powered off") \
            if "succeeded" in out else self.failure(out, "power change failed")

    def scan(self, on):
        if on:
            self.stop_scan_proc()
            self.scan_proc = subprocess.Popen(
                ["bluetoothctl", "--timeout", str(SCAN_SECONDS), "scan", "on"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            return True, "scanning for devices"
        self.stop_scan_proc()
        self.ctl("scan", "off", timeout=6)
        return True, "scan stopped"

    def stop_scan_proc(self):
        if self.scan_proc and self.scan_proc.poll() is None:
            self.scan_proc.terminate()
            try:
                self.scan_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.scan_proc.kill()
        self.scan_proc = None

    def pair(self, mac, ask, say):
        """Interactive pairing through a bluetoothctl session on a pty."""
        import pty
        master, slave = pty.openpty()
        proc = subprocess.Popen(["bluetoothctl"], stdin=slave, stdout=slave, stderr=slave,
                                close_fds=True, start_new_session=True)
        os.close(slave)

        def send(line):
            os.write(master, (line + "\n").encode())
        buf, result = "", None
        try:
            send("agent KeyboardDisplay")
            send("default-agent")
            time.sleep(0.4)
            send("pair " + mac)
            deadline = time.time() + PAIR_TIMEOUT
            while time.time() < deadline and result is None:
                r, _, _ = select.select([master], [], [], 0.25)
                if r:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    buf += strip_ansi(chunk.decode("utf-8", "replace"))
                m = re.search(r"Confirm passkey (\d+)", buf)
                if m:
                    ok = ask("confirm", "Does %s show the passkey %s ?" % (mac, m.group(1)))
                    send("yes" if ok else "no")
                    buf = ""
                    continue
                if "Enter PIN code" in buf:
                    pin = ask("text", "Enter the PIN for the device (often 0000)")
                    send(pin if pin else "0000")
                    buf = ""
                    continue
                if "Enter passkey" in buf:
                    key = ask("text", "Enter the passkey shown on the device")
                    send(key if key else "0")
                    buf = ""
                    continue
                m = re.search(r"(?:Passkey|PIN code):\s*(\d{4,6})", buf)
                if m:
                    say("type %s on the device, then press Enter on it" % m.group(1))
                    buf = buf[m.end():]
                if "Authorize service" in buf or "Request authorization" in buf:
                    send("yes")
                    buf = ""
                    continue
                if "Pairing successful" in buf or "AlreadyExists" in buf:
                    result = (True, "paired")
                elif "Failed to pair" in buf or "AuthenticationFailed" in buf \
                        or "not available" in buf:
                    result = (False, self.failure(buf, "pairing failed"))
            if result is None:
                result = (False, "pairing timed out")
        finally:
            try:
                send("quit")
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            os.close(master)
        return result


class Demo:
    """Fake adapter with a handful of devices, for previewing the UI."""

    def __init__(self):
        self.lock = threading.Lock()
        self.powered = True
        self.discovering = False
        self.scan_until = 0
        self.devs = {}

        def add(mac, name, icon="", paired=False, trusted=False, connected=False,
                rssi=None, battery=None, uuids=()):
            d = Device(mac)
            d.name, d.has_name, d.icon = name, name.replace("-", ":") != mac, icon
            d.paired, d.trusted, d.connected = paired, trusted, connected
            d.rssi, d.battery, d.uuids = rssi, battery, list(uuids)
            self.devs[mac] = d
        add("AC:80:0A:11:22:33", "WH-1000XM4", "audio-headset", True, True, True, None, 82,
            ["Audio Sink", "Handsfree", "A/V Remote Control"])
        add("DC:2C:26:44:55:66", "MX Master 3", "input-mouse", True, True, True, None, 54,
            ["Human Interface Device"])
        add("F4:0F:24:77:88:99", "Pixel 7", "phone", True, True, False)
        add("38:18:4C:AA:BB:CC", "JBL Flip 5", "audio-speakers", True, False, False,
            None, None, ["Audio Sink"])
        add("E8:11:32:12:34:56", "Keychron K2", "input-keyboard", False, False, False, -58)
        add("CC:F9:57:0A:0B:0C", "Galaxy Watch4", "", False, False, False, -71)
        add("7C:2E:BD:DE:AD:01", "7C-2E-BD-DE-AD-01", "", False, False, False, -83)

    def adapter(self):
        with self.lock:
            if self.discovering and time.time() > self.scan_until:
                self.discovering = False
            return {"powered": self.powered, "discovering": self.discovering,
                    "discoverable": False, "pairable": True,
                    "name": "demo-laptop", "address": "00:1A:7D:DA:71:13"}

    def devices(self):
        with self.lock:
            for d in self.devs.values():
                if d.rssi is not None and not d.paired:
                    d.rssi = max(-95, min(-40, d.rssi + random.choice((-2, -1, 0, 1, 2))))
            out = []
            for d in self.devs.values():
                c = Device(d.mac)
                c.__dict__.update(d.__dict__)
                out.append(c)
            return out

    def connect(self, mac, say=None):
        time.sleep(1.4)
        with self.lock:
            d = self.devs[mac]
            if not d.paired:
                return False, "org.bluez.Error.Failed: device is not paired"
            if d.name == "Pixel 7":
                return False, "org.bluez.Error.Failed: page timeout"
            d.connected = True
            d.battery = d.battery or random.randint(30, 95)
        return True, "connected"

    def disconnect(self, mac, say=None):
        time.sleep(0.6)
        with self.lock:
            self.devs[mac].connected = False
        return True, "disconnected"

    def trust(self, mac, on):
        with self.lock:
            self.devs[mac].trusted = on
        return True, "trusted" if on else "untrusted"

    def remove(self, mac):
        with self.lock:
            self.devs.pop(mac, None)
        return True, "removed"

    def power(self, on):
        time.sleep(0.4)
        with self.lock:
            self.powered = on
            if not on:
                self.discovering = False
                for d in self.devs.values():
                    d.connected = False
        return True, "powered on" if on else "powered off"

    def scan(self, on):
        with self.lock:
            self.discovering = on
            self.scan_until = time.time() + SCAN_SECONDS
            if on and not any(d.name == "Xbox Controller" for d in self.devs.values()):
                d = Device("98:7A:14:AB:CD:EF")
                d.name, d.has_name, d.icon, d.rssi = "Xbox Controller", True, "input-gaming", -62
                self.devs[d.mac] = d
        return True, "scanning for devices" if on else "scan stopped"

    def stop_scan_proc(self):
        pass

    def pair(self, mac, ask, say):
        say("requesting pairing...")
        time.sleep(1.0)
        ok = ask("confirm", "Does %s show the passkey 482913 ?" % mac)
        if not ok:
            return False, "pairing rejected"
        time.sleep(0.8)
        with self.lock:
            d = self.devs[mac]
            d.paired, d.rssi = True, None
        return True, "paired"


# ---------------------------------------------------------------------------
#  the UI
# ---------------------------------------------------------------------------

class UI:
    def __init__(self, scr, backend, demo):
        self.scr = scr
        self.be = backend
        self.demo = demo
        self.lock = threading.Lock()
        self.adapter = None
        self.devices = []
        self.error = ""
        self.loaded = False
        self.sel = None              # MAC of selected device
        self.sel_idx = 0
        self.top = 0
        self.show_unnamed = SHOW_UNNAMED
        self.busy = ""
        self.asking = ""             # question waiting for y/n, shown above everything
        self.msg = ("", "dim")
        self.msg_time = 0
        self.req = queue.Queue()
        self.stop = threading.Event()
        self.kick = threading.Event()
        self.styles = {}
        self.frame = 0
        self.init_colors()
        threading.Thread(target=self.poller, daemon=True).start()

    # ----- colours ----------------------------------------------------------

    def init_colors(self):
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        rich = curses.COLORS >= 256
        n = 1
        for name, st in STYLES.items():
            fg, bg = (st[0], st[1]) if rich else (st[3], st[4])
            for variant in ("", "+"):
                use_bg = bg
                extra = 0
                if variant:
                    if rich:
                        use_bg = 238 if bg == -1 else bg
                    else:
                        extra = curses.A_REVERSE
                try:
                    curses.init_pair(n, fg, use_bg)
                except curses.error:
                    curses.init_pair(n, -1, -1)
                attr = curses.color_pair(n) | extra
                if st[2]:
                    attr |= curses.A_BOLD
                self.styles[name + variant] = attr
                n += 1

    def put(self, y, x, text, style="none", maxx=None):
        h, w = self.scr.getmaxyx()
        limit = min(maxx if maxx is not None else w, w)
        if y < 0 or y >= h or x >= limit:
            return x
        text = clip(text, limit - x)
        try:
            self.scr.addstr(y, x, text, self.styles.get(style, 0))
        except curses.error:
            pass
        return x + swidth(text)

    # ----- background work ------------------------------------------------------

    def poller(self):
        while not self.stop.is_set():
            try:
                adapter = self.be.adapter()
                devices = self.be.devices() if adapter else []
                with self.lock:
                    self.adapter, self.devices = adapter, devices
                    self.error = "" if adapter else \
                        "No Bluetooth adapter found (is the bluetooth service running?)"
                    self.loaded = True
            except Exception as e:                      # keep the UI alive
                with self.lock:
                    self.error = "bluetoothctl error: %s" % e
                    self.loaded = True
            self.kick.wait(POLL_SECONDS)
            self.kick.clear()

    def say(self, text, kind="dim"):
        self.msg = (text, kind)
        self.msg_time = time.time()

    def ask(self, kind, text):
        """Called from worker threads: blocks until the UI thread has an answer."""
        box = queue.Queue()
        self.req.put((kind, text, box))
        try:
            return box.get(timeout=PAIR_TIMEOUT)
        except queue.Empty:
            return None

    def act(self, label, fn, done=None):
        if self.busy:
            self.say("busy: " + self.busy, "amber")
            return
        self.busy = label

        def work():
            try:
                ok, text = fn()
            except Exception as e:
                ok, text = False, str(e)
            self.busy = ""
            self.say(("%s: %s" % (label, text)) if ok else
                     ("%s failed: %s" % (label, text)), "green" if ok else "red")
            if ok and done:
                try:
                    done()
                except Exception:
                    pass
            self.kick.set()
        threading.Thread(target=work, daemon=True).start()

    # ----- model for drawing -----------------------------------------------------

    def groups(self):
        with self.lock:
            devs = list(self.devices)
        hidden = 0
        conn, paired, near = [], [], []
        for d in devs:
            if d.connected:
                conn.append(d)
            elif d.paired:
                paired.append(d)
            elif d.has_name or self.show_unnamed:
                near.append(d)
            else:
                hidden += 1
        conn.sort(key=lambda d: d.name.lower())
        paired.sort(key=lambda d: d.name.lower())
        near.sort(key=lambda d: (d.rssi is None, -(d.rssi or -999), d.name.lower()))
        return conn, paired, near, hidden

    def flat(self):
        conn, paired, near, hidden = self.groups()
        return conn + paired + near

    def current(self):
        flat = self.flat()
        if not flat:
            return None
        for i, d in enumerate(flat):
            if d.mac == self.sel:
                self.sel_idx = i
                return d
        self.sel_idx = max(0, min(self.sel_idx, len(flat) - 1))
        self.sel = flat[self.sel_idx].mac
        return flat[self.sel_idx]

    def move(self, delta):
        flat = self.flat()
        if not flat:
            return
        self.current()
        i = max(0, min(self.sel_idx + delta, len(flat) - 1))
        self.sel = flat[i].mac
        self.sel_idx = i

    # ----- drawing ---------------------------------------------------------------

    def battery_bar(self, pct):
        filled = max(0, min(5, int(round(pct / 20.0))))
        style = "green" if pct > 50 else "amber" if pct > 20 else "red"
        return [("▰" * filled, style), ("▱" * (5 - filled), "faint"),
                (" %3d%%" % pct, "text")]

    def signal_bars(self, rssi):
        if rssi is None:
            return [("····", "faint")]
        n = 4 if rssi > -55 else 3 if rssi > -65 else 2 if rssi > -75 else 1 if rssi > -85 else 0
        style = "green" if n >= 3 else "amber" if n == 2 else "red"
        chars = "▂▃▅▇"
        return [(chars[i], style if i < n else "faint") for i in range(4)]

    def device_row(self, d, width, selected):
        suf = "+" if selected else ""
        segs = []
        segs.append(("▌" if selected else " ", ("blue" + suf) if selected else "none"))
        icon = ICONS[d.kind()] if USE_ICONS else "•"
        name_style = "bold" if d.connected else "text"
        segs.append((" %s  " % icon, ("green" if d.connected else "blue") + suf))
        right = []
        if width >= 64 and d.profiles():
            right.append((" · ".join(d.profiles()[:3]), "dim"))
            right.append(("   ", "none"))
        if d.trusted:
            right.append(("★ ", "pink"))
        if d.battery is not None:
            right += self.battery_bar(d.battery)
            right.append(("  ", "none"))
        if d.rssi is not None and not d.connected:
            right += self.signal_bars(d.rssi)
            right.append((" ", "none"))
        rw = sum(swidth(t) for t, _ in right)
        left_w = sum(swidth(t) for t, _ in segs)
        name_w = max(width - left_w - rw - 2, 6)
        name = fit(d.name, name_w)
        segs.append((name, name_style + suf))
        pad = width - left_w - swidth(name) - rw - 1
        segs.append((" " * max(pad, 1), "none" + suf))
        segs += [(t, s + suf) for t, s in right]
        return segs

    def draw(self):
        h, w = self.scr.getmaxyx()
        self.frame += 1
        self.scr.erase()
        if h < 12 or w < 44:
            self.put(0, 0, "terminal too small (min 44x12)")
            self.scr.refresh()
            return
        with self.lock:
            adapter, error, loaded = self.adapter, self.error, self.loaded
        x0 = 2
        inner = w - 2 * x0
        spin = SPINNER[self.frame % len(SPINNER)]

        # ---- header ---------------------------------------------------
        title = (ICONS["bluetooth"] + "  " if USE_ICONS else "") + "Bluetooth"
        self.put(1, x0, title, "title")
        conn_n = sum(1 for d in self.flat() if d.connected)
        if adapter:
            pill, st = (" ON ", "pill_on") if adapter["powered"] else (" OFF ", "pill_off")
            x = w - x0 - swidth(pill)
            if adapter["discovering"]:
                scan = " %s SCANNING " % spin
                x -= swidth(scan) + 1
                self.put(1, x, scan, "pill_scan")
                x += swidth(scan) + 1
            self.put(1, w - x0 - swidth(pill), pill, st)
            sub = "%s  ·  %s  ·  %d connected" % (adapter["name"] or "adapter",
                                                  adapter["address"], conn_n)
            self.put(2, x0, sub, "dim", maxx=w - x0)
        else:
            self.put(2, x0, "adapter not available" if loaded else "looking for adapter…", "dim")
        self.put(3, x0, "─" * inner, "rule")

        # ---- layout ------------------------------------------------------
        detail_h = 7 if h >= 26 else 0
        list_top = 4
        list_h = h - list_top - 2 - detail_h
        if error and loaded:
            self.put(list_top + 1, x0, error, "red", maxx=w - x0)
            self.put(list_top + 3, x0, "Try:  sudo systemctl start bluetooth   or   rfkill unblock bluetooth",
                     "dim", maxx=w - x0)
        elif not loaded:
            self.put(list_top + 1, x0, "%s scanning for known devices…" % spin, "dim")
        elif adapter and not adapter["powered"]:
            self.put(list_top + 1, x0, "The adapter is off. Press P to switch it on.", "amber")
        else:
            self.draw_list(x0, list_top, inner, list_h)

        # ---- details -----------------------------------------------------
        if detail_h:
            self.draw_details(x0, h - 2 - detail_h, inner, detail_h)

        # ---- toast + footer -------------------------------------------------
        text, kind = self.msg
        if self.asking:
            self.put(h - 2, x0, "? " + self.asking, "amber", maxx=w - x0)
        elif self.busy:
            self.put(h - 2, x0, "%s %s…" % (spin, self.busy), "blue")
        elif text and time.time() - self.msg_time < 12:
            self.put(h - 2, x0, text, kind, maxx=w - x0)
        try:
            self.scr.addstr(h - 1, 0, " " * (w - 1), self.styles["foot"])
        except curses.error:
            pass
        x = 1
        for key, label in (("Enter", "connect"), ("p", "pair"), ("t", "trust"),
                           ("x", "forget"), ("s", "scan"), ("P", "power"), ("q", "quit")):
            if x + len(key) + len(label) + 4 > w - 1:
                break
            x = self.put(h - 1, x, " %s " % key, "foot_k")
            x = self.put(h - 1, x, label + " ", "foot")
        self.scr.refresh()

    def draw_list(self, x0, top, inner, height):
        conn, paired, near, hidden = self.groups()
        cur = self.current()
        lines = []   # ("hdr", title, count, style) | ("dev", d) | ("gap",)
        for title, items, style in (("CONNECTED", conn, "sect_c"),
                                    ("PAIRED", paired, "sect_p"),
                                    ("NEARBY", near, "sect_n")):
            if not items and title != "NEARBY":
                continue
            if lines:
                lines.append(("gap",))
            lines.append(("hdr", title, len(items), style))
            if items:
                lines += [("dev", d) for d in items]
            elif title == "NEARBY":
                lines.append(("note", "press s to scan for devices"))
        if not conn and not paired and not near:
            self.put(top + 1, x0, "No devices yet. Press s to scan.", "dim")
            return
        if hidden and not self.show_unnamed:
            lines.append(("note", "%d unnamed device%s hidden (a to show)" %
                          (hidden, "" if hidden == 1 else "s")))
        sel_line = next((i for i, l in enumerate(lines)
                         if l[0] == "dev" and cur and l[1].mac == cur.mac), 0)
        if sel_line < self.top:
            self.top = max(0, sel_line - 1)
        if sel_line >= self.top + height:
            self.top = sel_line - height + 1
        self.top = max(0, min(self.top, max(len(lines) - height, 0)))
        for row in range(height):
            i = self.top + row
            if i >= len(lines):
                break
            l = lines[i]
            y = top + row
            if l[0] == "hdr":
                x = self.put(y, x0, "● " if l[3] == "sect_c" else "○ ", l[3])
                x = self.put(y, x, l[1], l[3])
                self.put(y, x + 1, " %d " % l[2], "dim")
            elif l[0] == "note":
                self.put(y, x0 + 2, l[1], "faint")
            elif l[0] == "dev":
                selected = bool(cur and l[1].mac == cur.mac)
                x = x0
                if selected:
                    self.put(y, x0, " " * inner, "none+")
                for text, style in self.device_row(l[1], inner, selected):
                    x = self.put(y, x, text, style, maxx=x0 + inner)

    def draw_details(self, x0, top, inner, height):
        self.put(top, x0, "─" * inner, "rule")
        d = self.current()
        if not d:
            return
        icon = ICONS[d.kind()] + "  " if USE_ICONS else ""
        self.put(top + 1, x0, icon + d.name, "bold", maxx=x0 + inner)
        self.put(top + 1, x0 + inner - 20, KIND_LABEL[d.kind()], "dim", maxx=x0 + inner)

        def flag(label, val, good="green"):
            return [(label + " ", "dim"), ("yes" if val else "no", good if val else "faint"),
                    ("    ", "none")]
        row = [("address ", "dim"), (d.mac, "text"), ("    ", "none")]
        x = x0
        for t, s in row:
            x = self.put(top + 2, x, t, s, maxx=x0 + inner)
        row = flag("paired", d.paired) + flag("trusted", d.trusted, "pink") + \
            flag("connected", d.connected)
        x = x0
        for t, s in row:
            x = self.put(top + 3, x, t, s, maxx=x0 + inner)
        bits = []
        if d.rssi is not None:
            bits.append(("signal ", "dim"))
            bits += self.signal_bars(d.rssi)
            bits.append((" %d dBm    " % d.rssi, "text"))
        if d.battery is not None:
            bits.append(("battery ", "dim"))
            bits += self.battery_bar(d.battery)
        x = x0
        for t, s in bits:
            x = self.put(top + 4, x, t, s, maxx=x0 + inner)
        if d.uuids:
            names = [UUID_SHORT.get(u, u) for u in d.uuids]
            uniq = []
            for n in names:
                if n not in uniq:
                    uniq.append(n)
            self.put(top + 5, x0, "services ", "dim")
            self.put(top + 5, x0 + 9, ", ".join(uniq), "text", maxx=x0 + inner)

    # ----- input ------------------------------------------------------------------

    def getkey(self, wait=True):
        while True:
            try:
                return self.scr.get_wch()
            except KeyboardInterrupt:
                return "\x03"
            except curses.error:
                if not wait:
                    return None
                self.service_requests()
                self.draw()

    def service_requests(self):
        try:
            kind, text, box = self.req.get_nowait()
        except queue.Empty:
            return
        if kind == "confirm":
            box.put(self.confirm(text, yes_default=True))
        else:
            box.put(self.prompt(text))

    def confirm(self, question, yes_default=False):
        self.asking = question + (" [Y/n]" if yes_default else " [y/N]")
        self.draw()
        k = self.getkey()
        self.asking = ""
        if k in ("\n", "\r"):
            return yes_default
        return k in ("y", "Y")

    def prompt(self, label, initial=""):
        buf, pos = list(initial), len(initial)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                self.draw()
                h, w = self.scr.getmaxyx()
                try:
                    self.scr.addstr(h - 1, 0, " " * (w - 1), 0)
                except curses.error:
                    pass
                x = self.put(h - 1, 0, " %s " % label[:w // 2], "prompt")
                self.put(h - 1, x + 1, "".join(buf), "none")
                try:
                    self.scr.move(h - 1, min(x + 1 + swidth("".join(buf[:pos])), w - 1))
                except curses.error:
                    pass
                k = self.getkey()
                if k in ("\n", "\r") or k == curses.KEY_ENTER:
                    return "".join(buf)
                if k in ("\x1b", "\x03"):
                    return None
                if k in ("\x7f", "\b") or k == curses.KEY_BACKSPACE:
                    if pos:
                        del buf[pos - 1]
                        pos -= 1
                elif k == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif k == curses.KEY_RIGHT:
                    pos = min(len(buf), pos + 1)
                elif k == "\x15":
                    buf, pos = [], 0
                elif isinstance(k, str) and k.isprintable():
                    buf.insert(pos, k)
                    pos += 1
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    # ----- actions ---------------------------------------------------------------

    def do_connect(self, d):
        self.act("connecting to %s" % d.name, lambda: self.be.connect(d.mac))

    def do_disconnect(self, d):
        self.act("disconnecting %s" % d.name, lambda: self.be.disconnect(d.mac))

    def do_pair(self, d, then_connect=False):
        def work():
            ok, text = self.be.pair(d.mac, self.ask, lambda m: self.say(m, "amber"))
            if not ok:
                return False, text
            self.be.trust(d.mac, True)
            if then_connect:
                self.busy = "connecting to %s" % d.name
                ok2, text2 = self.be.connect(d.mac)
                return ok2, "paired and " + text2 if ok2 else "paired, but " + text2
            return True, text
        self.act("pairing with %s" % d.name, work)

    def smart_enter(self, d):
        if d.connected:
            self.do_disconnect(d)
        elif d.paired:
            self.do_connect(d)
        else:
            self.do_pair(d, then_connect=True)

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(120)
        while True:
            self.service_requests()
            self.draw()
            k = self.getkey(wait=False)
            if k is None:
                continue
            d = self.current()
            if k in ("q", "Q", "\x03", "\x1b"):
                return
            elif k in ("j", curses.KEY_DOWN):
                self.move(1)
            elif k in ("k", curses.KEY_UP):
                self.move(-1)
            elif k in ("g", curses.KEY_HOME):
                self.move(-999)
            elif k in ("G", curses.KEY_END):
                self.move(999)
            elif k in ("\n", "\r", curses.KEY_ENTER, "l", curses.KEY_RIGHT) and d:
                self.smart_enter(d)
            elif k == "c" and d:
                self.do_connect(d)
            elif k == "d" and d:
                self.do_disconnect(d)
            elif k == "p" and d:
                if d.paired:
                    self.say("%s is already paired" % d.name, "amber")
                else:
                    self.do_pair(d)
            elif k == "t" and d:
                on = not d.trusted
                self.act("%s %s" % ("trusting" if on else "untrusting", d.name),
                         lambda: self.be.trust(d.mac, on))
            elif k == "x" and d:
                if self.confirm("Forget %s?" % d.name):
                    self.act("removing %s" % d.name, lambda: self.be.remove(d.mac))
            elif k == "s":
                with self.lock:
                    on = not (self.adapter and self.adapter["discovering"])
                self.act("starting scan" if on else "stopping scan", lambda: self.be.scan(on))
            elif k == "P":
                with self.lock:
                    on = not (self.adapter and self.adapter["powered"])
                self.act("powering %s" % ("on" if on else "off"), lambda: self.be.power(on))
            elif k == "a":
                self.show_unnamed = not self.show_unnamed
            elif k == "r":
                self.kick.set()
                self.say("refreshing…")

    def shutdown(self):
        self.stop.set()
        self.kick.set()
        try:
            self.be.stop_scan_proc()
        except Exception:
            pass


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
#  system tray - Bluetooth applet for polybar / any XEmbed tray (bspwm etc.)
# ---------------------------------------------------------------------------
#  Optional: needs PyGObject + GTK3 (python-gobject / python3-gi + gir1.2-gtk-3.0). The TUI does not.
#  Uses the same backends as the TUI (BlueZ / Demo), so every action behaves the same way.

POPUPS = True       # --no-popups turns the desktop notifications off
Gtk = GLib = GdkPixbuf = Pango = None


def _load_gtk():
    global Gtk, GLib, GdkPixbuf, Pango
    import warnings
    warnings.filterwarnings("ignore")                       # Gtk.StatusIcon is "deprecated" but is the XEmbed tray
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk as _Gtk, GLib as _GLib, GdkPixbuf as _Pb, Pango as _Pango
    except (ImportError, ValueError) as e:
        raise SystemExit("--tray needs PyGObject and GTK3 (%s)\n"
                         "  Arch:   pacman -S python-gobject gtk3\n"
                         "  Debian: apt install python3-gi gir1.2-gtk-3.0" % e)
    Gtk, GLib, GdkPixbuf, Pango = _Gtk, _GLib, _Pb, _Pango


def desktop_notify(title, body):
    if not POPUPS:
        return

    def run():
        try:
            if shutil.which("notify-send"):
                subprocess.run(["notify-send", "-a", "btui", "-i", "bluetooth", "--",
                                re.sub(r"[\x00-\x1f]", " ", title)[:100], re.sub(r"[\x00-\x1f]", " ", body)[:300]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5


# the Bluetooth rune as one polyline, in a -1..1 box (y down)
_RUNE = [(-0.30, -0.28), (0.32, 0.28), (0.0, 0.60), (0.0, -0.60), (0.32, -0.28), (-0.30, 0.28)]
_RUNE_SEGS = [(a[0] * 1.12, a[1] * 1.12, b[0] * 1.12, b[1] * 1.12) for a, b in zip(_RUNE, _RUNE[1:])]
_SLASH = (-0.66, -0.66, 0.66, 0.66)


def draw_bt(n, body, glyph, badge=None, slash=None, ss=3):
    """RGBA bytes of an n x n round Bluetooth icon. Pure python (supersampled), so no SVG loader is needed.
    body / glyph / badge / slash are (r, g, b) tuples or None."""
    import math
    out = bytearray(n * n * 4)
    for y in range(n):
        for x in range(n):
            acc, cover = [0, 0, 0], 0
            for sy in range(ss):
                for sx in range(ss):
                    px = ((x + (sx + 0.5) / ss) / n) * 2 - 1
                    py = ((y + (sy + 0.5) / ss) / n) * 2 - 1
                    col = None
                    if badge:
                        d = math.hypot(px - 0.62, py - 0.62)
                        col = badge if d < 0.26 else (255, 255, 255) if d < 0.34 else None
                    if col is None and math.hypot(px, py) < 0.97:
                        col = body
                        if any(_seg_dist(px, py, *s) <= 0.085 for s in _RUNE_SEGS):
                            col = glyph
                        if slash and _seg_dist(px, py, *_SLASH) <= 0.075:
                            col = slash
                    if col:
                        cover += 1
                        acc[0] += col[0]; acc[1] += col[1]; acc[2] += col[2]
            if cover:
                i = (y * n + x) * 4
                out[i:i + 4] = bytes((acc[0] // cover, acc[1] // cover, acc[2] // cover, 255 * cover // (ss * ss)))
    return bytes(out)


class Tray:
    BLUE, IDLE, OFF = (0, 130, 252), (82, 102, 128), (74, 79, 85)
    AMBER, RED = (255, 170, 0), (229, 72, 77)
    KIND_ICONS = {"headphones": ("audio-headphones-symbolic", "audio-headset-symbolic"),
                  "speaker": ("audio-speakers-symbolic",), "keyboard": ("input-keyboard-symbolic",),
                  "mouse": ("input-mouse-symbolic",), "gamepad": ("input-gaming-symbolic",),
                  "phone": ("phone-symbolic", "smartphone-symbolic"), "computer": ("computer-symbolic",),
                  "watch": ("emblem-system-symbolic",), "printer": ("printer-symbolic",),
                  "camera": ("camera-photo-symbolic",), "tv": ("tv-symbolic", "video-display-symbolic"),
                  "mic": ("audio-input-microphone-symbolic",), "generic": ("bluetooth-symbolic",)}

    def __init__(self, backend, icon="builtin"):
        self.be, self.icon_pref = backend, icon
        self.theme = Gtk.IconTheme.get_default()
        self.lock = threading.Lock()
        self.adapter, self.devices, self.error, self.loaded = None, [], "", False
        self.busy, self.msg, self.msg_time = "", "", 0.0
        self.show_unnamed = SHOW_UNNAMED
        self.stop, self.kick = threading.Event(), threading.Event()
        self.size, self.mode, self.cache, self.menu = 24, None, {}, None
        self.status = Gtk.StatusIcon()
        self.status.set_title("btui")
        self.status.set_name("btui")
        self.status.connect("size-changed", self.on_size)
        self.status.connect("activate", lambda i: self.popup(1, Gtk.get_current_event_time()))
        self.status.connect("popup-menu", lambda i, b, t: self.popup(b, t))
        threading.Thread(target=self.poller, daemon=True).start()
        self.status.set_visible(True)

    # -- background state (same polling as the TUI)
    def poller(self):
        while not self.stop.is_set():
            try:
                adapter = self.be.adapter()
                devices = self.be.devices() if adapter else []
                with self.lock:
                    self.adapter, self.devices, self.loaded = adapter, devices, True
                    self.error = "" if adapter else "No Bluetooth adapter (is the bluetooth service running?)"
            except Exception as e:
                with self.lock:
                    self.error, self.loaded = "bluetoothctl error: %s" % e, True
            self.kick.wait(POLL_SECONDS)
            self.kick.clear()

    def say(self, text, kind="dim", notify=False):
        self.msg, self.msg_time = text, time.time()
        if notify:
            desktop_notify("Bluetooth", text)

    def act(self, label, fn):
        if self.busy:
            return self.say("busy: " + self.busy, "amber", True)
        self.busy = label

        def work():
            try:
                ok, text = fn()
            except Exception as e:
                ok, text = False, str(e)
            self.busy = ""
            self.say(("%s: %s" % (label, text)) if ok else ("%s failed: %s" % (label, text)),
                     "green" if ok else "red", True)
            self.kick.set()
        threading.Thread(target=work, daemon=True).start()

    def snapshot(self):
        with self.lock:
            return self.adapter, list(self.devices), self.error

    def groups(self):
        _, devs, _ = self.snapshot()
        conn, paired, near, hidden = [], [], [], 0
        for d in devs:
            if d.connected:
                conn.append(d)
            elif d.paired:
                paired.append(d)
            elif d.has_name or self.show_unnamed:
                near.append(d)
            else:
                hidden += 1
        conn.sort(key=lambda d: d.name.lower())
        paired.sort(key=lambda d: d.name.lower())
        near.sort(key=lambda d: (d.rssi is None, -(d.rssi or -999), d.name.lower()))
        return conn, paired, near, hidden

    # -- icon
    def theme_icon(self):
        n = self.icon_pref
        return n if n not in ("builtin", "auto") and self.theme.has_icon(n) else (
            "bluetooth" if n == "auto" and self.theme.has_icon("bluetooth") else None)

    def pixbuf(self, mode, badge):
        key = (mode, badge, self.size)
        if key in self.cache:
            return self.cache[key]
        name, n = self.theme_icon(), self.size
        if name:
            pb = self.theme.load_icon(name, n, Gtk.IconLookupFlags.FORCE_SIZE)
            if mode == "off":
                grey = pb.copy()
                pb.saturate_and_pixelate(grey, 0.0, False)
                pb = grey
        else:
            body, glyph, slash = {"conn": (self.BLUE, (255, 255, 255), None),
                                  "idle": (self.IDLE, (255, 255, 255), None),
                                  "off": (self.OFF, (170, 176, 182), self.RED)}[mode]
            raw = draw_bt(64, body, glyph, self.AMBER if badge else None, slash)
            pb = GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(raw), GdkPixbuf.Colorspace.RGB, True, 8, 64, 64, 256)
            pb = pb.scale_simple(n, n, GdkPixbuf.InterpType.HYPER)
        self.cache[key] = pb
        return pb

    def on_size(self, icon, size):
        self.size = max(16, size)
        self.status.set_from_pixbuf(self.pixbuf(*self.mode_key()))
        return True

    def mode_key(self):
        adapter, devs, _ = self.snapshot()
        if not adapter or not adapter["powered"]:
            return "off", False
        conn = any(d.connected for d in devs)
        return ("conn" if conn else "idle"), bool(adapter["discovering"] or self.busy)

    def tick(self):
        if self.stop.is_set():
            if Gtk.main_level() > 0:
                Gtk.main_quit()
            return False
        mode, badge = self.mode_key()
        if (mode, badge) != self.mode:
            self.mode = (mode, badge)
            self.status.set_from_pixbuf(self.pixbuf(mode, badge))
        adapter, devs, err = self.snapshot()
        tip = []
        if not adapter:
            tip.append(err or "Starting...")
        elif not adapter["powered"]:
            tip.append("Bluetooth is off")
        else:
            for d in sorted((d for d in devs if d.connected), key=lambda d: d.name.lower()):
                tip.append("%s%s" % (d.name, " - %d%%" % d.battery if d.battery is not None else ""))
            if not tip:
                tip.append("No device connected")
            if adapter["discovering"]:
                tip.append("Scanning for devices...")
        if self.busy:
            tip.append(self.busy + "...")
        self.status.set_tooltip_text("Bluetooth\n" + "\n".join(tip))
        return True

    # -- menu building
    def icon_for(self, *names):
        return next((n for n in names if n and self.theme.has_icon(n)), None)

    def item(self, label, icon=None, cb=None, sensitive=True, secondary=None, tip=None, bold=False, dim=False):
        it = Gtk.MenuItem()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        name = self.icon_for(*(icon if isinstance(icon, tuple) else (icon,)))
        img = Gtk.Image.new_from_icon_name(name, Gtk.IconSize.MENU) if name else Gtk.Image()
        img.set_size_request(16, 16)
        box.pack_start(img, False, False, 0)
        lab = Gtk.Label(xalign=0)
        if bold:
            lab.set_markup("<b>%s</b>" % GLib.markup_escape_text(label))
        else:
            lab.set_text(label)
        if dim:
            lab.get_style_context().add_class("dim-label")
        lab.set_ellipsize(Pango.EllipsizeMode.END)
        lab.set_max_width_chars(42)
        box.pack_start(lab, True, True, 0)
        if secondary:
            sec = Gtk.Label(label=secondary)
            sec.get_style_context().add_class("dim-label")
            box.pack_end(sec, False, False, 12)
        it.add(box)
        it.set_sensitive(sensitive)
        if tip:
            it.set_tooltip_text(tip)
        if cb:
            it.connect("activate", lambda *_: cb())
        return it

    def toggle(self, label, active, cb, sensitive=True, tip=None):
        it = Gtk.CheckMenuItem(label=label)
        it.set_active(active)                               # before connecting: no spurious "toggled"
        it.set_sensitive(sensitive)
        if tip:
            it.set_tooltip_text(tip)
        it.connect("toggled", lambda w: cb(w.get_active()))
        return it

    def submenu(self, parent, entries):
        m = Gtk.Menu()
        for e in entries:
            m.append(e)
        parent.set_submenu(m)
        return parent

    def section(self, m, title):
        m.append(Gtk.SeparatorMenuItem())
        m.append(self.item(title, sensitive=False, dim=True))

    def build_menu(self):
        adapter, devs, err = self.snapshot()
        m = Gtk.Menu()
        m.append(self.item("Bluetooth", cb=None, sensitive=False, bold=True,
                           secondary=(adapter or {}).get("name", "")))
        m.append(Gtk.SeparatorMenuItem())
        powered = bool(adapter and adapter["powered"])
        m.append(self.toggle("Bluetooth on", powered,
                             lambda on: self.act("powering %s" % ("on" if on else "off"), lambda: self.be.power(on)),
                             sensitive=bool(adapter), tip=None if adapter else err))
        m.append(self.toggle("Scan for devices", bool(adapter and adapter["discovering"]),
                             lambda on: self.act("starting scan" if on else "stopping scan", lambda: self.be.scan(on)),
                             sensitive=powered))
        if not adapter:
            m.append(self.item(err or "Starting...", sensitive=False))
        elif not powered:
            m.append(self.item("Turn Bluetooth on to see devices", sensitive=False))
        else:
            conn, paired, near, hidden = self.groups()
            if conn:
                self.section(m, "Connected")
                for d in conn:
                    m.append(self.device_item(d))
            if paired:
                self.section(m, "Paired")
                for d in paired:
                    m.append(self.device_item(d))
            if near:
                self.section(m, "Nearby")
                for d in near:
                    m.append(self.device_item(d))
            if not (conn or paired or near):
                m.append(self.item("No devices - turn on scanning", sensitive=False))
            if hidden or self.show_unnamed:
                m.append(Gtk.SeparatorMenuItem())
                m.append(self.toggle("Show unnamed devices%s" % (" (%d hidden)" % hidden if hidden else ""),
                                     self.show_unnamed, self.set_unnamed))
        if self.busy:
            m.append(Gtk.SeparatorMenuItem())
            m.append(self.item(self.busy + "...", "content-loading-symbolic", sensitive=False))
        elif self.msg and time.time() - self.msg_time < 20:
            m.append(Gtk.SeparatorMenuItem())
            m.append(self.item(self.msg, sensitive=False))
        m.append(Gtk.SeparatorMenuItem())
        m.append(self.item("Refresh", "view-refresh-symbolic", self.kick.set))
        m.append(self.item("Quit", "application-exit-symbolic", self.quit))
        return m

    def device_item(self, d):
        sec = ""
        if d.battery is not None and d.connected:
            sec = "%d%%" % d.battery
        elif not d.paired and d.rssi is not None:
            sec = "%d dBm" % d.rssi
        row = self.item(d.name, self.KIND_ICONS.get(d.kind(), self.KIND_ICONS["generic"]), secondary=sec)
        state = "Connected" if d.connected else "Paired, not connected" if d.paired else "Not paired"
        if d.battery is not None and d.connected:
            state += ", battery %d%%" % d.battery
        info = " \u00b7 ".join([KIND_LABEL.get(d.kind(), "Bluetooth device")] + d.profiles() + [d.mac])
        e = [self.item(state, sensitive=False), self.item(info, sensitive=False, dim=True),
             Gtk.SeparatorMenuItem()]
        if d.connected:
            e.append(self.item("Disconnect", "network-offline-symbolic", lambda: self.do_disconnect(d)))
        elif d.paired:
            e.append(self.item("Connect", "network-transmit-receive-symbolic", lambda: self.do_connect(d)))
        else:
            e += [self.item("Pair and connect", "list-add-symbolic", lambda: self.do_pair(d, True)),
                  self.item("Pair only", None, lambda: self.do_pair(d, False))]
        if d.paired:
            e += [Gtk.SeparatorMenuItem(),
                  self.toggle("Trusted (auto-connect)", d.trusted,
                              lambda on: self.act("trusting %s" % d.name if on else "untrusting %s" % d.name,
                                                  lambda: self.be.trust(d.mac, on))),
                  self.item("Forget device", ("edit-delete-symbolic", "list-remove-symbolic"), lambda: self.forget(d))]
        return self.submenu(row, e)

    # -- actions (same flows as the TUI)
    def set_unnamed(self, on):
        self.show_unnamed = on

    def do_connect(self, d):
        self.act("connecting to %s" % d.name, lambda: self.be.connect(d.mac))

    def do_disconnect(self, d):
        self.act("disconnecting %s" % d.name, lambda: self.be.disconnect(d.mac))

    def do_pair(self, d, then_connect=False):
        def work():
            ok, text = self.be.pair(d.mac, self.ask, lambda m: self.say(m, "amber", True))
            if not ok:
                return False, text
            self.be.trust(d.mac, True)
            if then_connect:
                self.busy = "connecting to %s" % d.name
                ok2, text2 = self.be.connect(d.mac)
                return ok2, "paired and " + text2 if ok2 else "paired, but " + text2
            return True, text
        self.act("pairing with %s" % d.name, work)

    def forget(self, d):
        if self.confirm("Forget %s?" % d.name, "It will be unpaired and removed from the list.", "Forget"):
            self.act("removing %s" % d.name, lambda: self.be.remove(d.mac))

    # -- dialogs (GTK main thread only)
    def dialog(self, dlg):
        dlg.set_keep_above(True)
        dlg.set_position(Gtk.WindowPosition.CENTER)
        dlg.show_all()
        dlg.present()
        return dlg.run()

    def confirm(self, title, text, yes_label="Confirm", no_label="Cancel"):
        dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION, text=title, secondary_text=text)
        dlg.add_button(no_label, Gtk.ResponseType.NO)
        dlg.add_button(yes_label, Gtk.ResponseType.YES).get_style_context().add_class("suggested-action")
        dlg.set_default_response(Gtk.ResponseType.YES)
        ok = self.dialog(dlg) == Gtk.ResponseType.YES
        dlg.destroy()
        return ok

    def entry(self, title, heading, ok_label="OK"):
        dlg = Gtk.Dialog(title=title)
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.add_button(ok_label, Gtk.ResponseType.OK).get_style_context().add_class("suggested-action")
        dlg.set_default_response(Gtk.ResponseType.OK)
        area = dlg.get_content_area()
        area.set_spacing(8)
        area.set_border_width(14)
        area.pack_start(Gtk.Label(label=heading, xalign=0), False, False, 0)
        ent = Gtk.Entry()
        ent.set_activates_default(True)
        ent.set_width_chars(30)
        area.pack_start(ent, False, False, 0)
        ok = self.dialog(dlg) == Gtk.ResponseType.OK
        text = ent.get_text().strip() if ok else ""         # read before destroy()
        dlg.destroy()
        return text

    def ask(self, kind, text):
        """Called by BlueZ.pair() from a worker thread: shows the question on the GTK thread, waits for the answer."""
        box = queue.Queue()

        def on_main():
            try:
                box.put(self.confirm("Bluetooth pairing", text, "Confirm", "Reject") if kind == "confirm"
                        else self.entry("Bluetooth pairing", text, "Pair"))
            except Exception:
                box.put(None)
            return False
        GLib.idle_add(on_main)
        try:
            return box.get(timeout=PAIR_TIMEOUT)
        except queue.Empty:
            return None

    # -- tray plumbing
    def popup(self, button, t):
        self.kick.set()                                     # fresher data for the next time it opens
        if self.menu:
            self.menu.destroy()
        self.menu = self.build_menu()
        self.menu.show_all()
        try:
            self.menu.popup(None, None, Gtk.StatusIcon.position_menu, self.status, button, t)
        except Exception:
            self.menu.popup_at_pointer(None)

    def quit(self, *_):
        self.stop.set()
        self.kick.set()
        try:
            self.be.stop_scan_proc()
        except Exception:
            pass
        if Gtk.main_level() > 0:
            Gtk.main_quit()
        return False

    def run(self):
        import signal
        GLib.timeout_add(1000, self.tick)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.quit)
        Gtk.main()


def run_tray(args, backend):
    global POPUPS
    POPUPS = not args.no_popups
    if not os.environ.get("DISPLAY"):
        sys.exit("--tray needs an X11 session (DISPLAY is not set)")
    _load_gtk()
    tray = Tray(backend, args.tray_icon)
    try:
        tray.run()
    finally:
        tray.quit()


def print_devices(backend, only_connected):
    adapter = backend.adapter()
    if not adapter:
        print("no bluetooth adapter", file=sys.stderr)
        return 1
    for d in backend.devices():
        if only_connected:
            if d.connected:
                print(d.name)
        else:
            state = "connected" if d.connected else "paired" if d.paired else "nearby"
            print("%-10s %s  %s" % (state, d.mac, d.name))
    return 0


def main():
    global USE_ICONS
    ap = argparse.ArgumentParser(description="pretty Bluetooth manager (TUI)")
    ap.add_argument("--demo", action="store_true", help="fake adapter and devices")
    ap.add_argument("--list", action="store_true", help="print devices and exit")
    ap.add_argument("--connected", action="store_true", help="print connected names and exit")
    ap.add_argument("--no-icons", action="store_true", help="no Nerd Font icons")
    ap.add_argument("--tray", action="store_true",
                    help="system tray icon with a Bluetooth menu (polybar / any XEmbed tray; needs PyGObject + GTK3)")
    ap.add_argument("--tray-icon", default="builtin", metavar="NAME",
                    help="tray icon: builtin (default), auto (theme's 'bluetooth' icon) or an icon name")
    ap.add_argument("--no-popups", action="store_true", help="no desktop notifications in --tray mode")
    args = ap.parse_args()
    if args.no_icons:
        USE_ICONS = False
    try:
        backend = Demo() if args.demo else BlueZ()
    except BackendError as e:
        sys.exit(str(e))
    if args.list or args.connected:
        sys.exit(print_devices(backend, args.connected))
    if args.tray:
        return run_tray(args, backend)
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    holder = {}

    def run(scr):
        ui = UI(scr, backend, args.demo)
        holder["ui"] = ui
        ui.run()
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass
    finally:
        if "ui" in holder:
            holder["ui"].shutdown()


if __name__ == "__main__":
    main()
