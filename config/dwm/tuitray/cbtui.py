#!/usr/bin/env python3
"""
cbtui.py - a pretty clipboard manager for the terminal (and the system tray).

A TUI on top of xclip / xsel / wl-clipboard, standard library only (curses),
Python 3.8+. Keeps a searchable history of everything you copy, with icons for
links / e-mails / paths / colours / code, pinning, quick-pick numbers, a preview
pane and a tray menu. Select an entry and it goes back on the clipboard.

Usage
    cbtui.py [--demo] [--stay] [--no-icons]          the TUI (records while open)
    cbtui.py --daemon                                 record in the background, no UI
    cbtui.py --tray [--tray-icon NAME] [--no-popups]  tray icon + recording + menu
    cbtui.py --list | --get N | --copy N | --clear    scripting helpers (see below)

    --demo        fake clipboard and history, to preview the interface
    --stay        keep the TUI open after copying an entry (default: copy and quit,
                  which is what you want from a scratchpad / popup terminal)
    --no-icons    plain text instead of Nerd Font icons
    --daemon      headless recorder. Something has to be running to *record*; the TUI
                  records only while it is open, so start --daemon or --tray at login.
    --tray        tray icon (records too) with a drop-down menu: recent and pinned
                  entries (click = copy), pin / delete submenus, record on/off, clear
                  history. X11 only; needs PyGObject + GTK3 (python-gobject, gtk3).
    --list        print the history, one entry per line: N<TAB>age<TAB>preview
    --get N       print the full text of entry N to stdout (N as in --list)
    --copy N      put entry N on the clipboard
    --clear       delete the history (pinned entries stay) and exit
    --history F   history file (default ~/.local/share/cbtui/history.json, mode 0600)
    --max N       keep at most N unpinned entries (default 200)
    --ignore RE   never record text matching this regex (repeatable), handy for secrets
    --interval S  clipboard poll interval in seconds (default 0.6)

Keys
    j k / arrows    move                Enter   copy entry back to the clipboard
    1-9             copy the Nth entry  /       search (live filter, Esc clears)
    p               pin / unpin         x  d    delete entry
    D               clear history       z       pause / resume recording
    r               refresh             q       quit      g G  top / bottom

Scripting, e.g. with dmenu / rofi:
    cbtui.py --list | rofi -dmenu | cut -f1 | xargs -r cbtui.py --copy

Tray on polybar + bspwm (polybar draws an XEmbed tray; only one bar can own it):
    ; polybar config, then add "tray" to modules-right
    [module/tray]
    type = internal/tray

    # ~/.config/bspwm/bspwmrc  (after polybar starts)
    pgrep -f "cbtui.py --tray" >/dev/null || python3 ~/.config/bspwm/cbtui.py --tray &

    The built-in icon is blue while recording, grey with a red slash when paused; an amber
    dot flashes when something new is captured. --tray-icon auto uses the theme's icon.

Needs one of: xclip, xsel (X11) or wl-clipboard (Wayland: wl-paste / wl-copy; on GNOME
it only works through XWayland tools). Text only: images and files on the clipboard
are ignored. As a dwm scratchpad:
    static const char *scratchpad7cmd[] = { "st", "-t", scratchpad7name,
        "-c", scratchpad7name, "-g", "90x28",
        "-e", "python3", "/home/YOU/.config/dwm/cbtui.py", NULL };

Privacy: the history is a plain JSON file readable only by you. Use --ignore and the
pause key (z) for passwords, or clear it with D / --clear.
"""

import argparse
import curses
import fcntl
import json
import locale
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
import uuid

# ---------------------------------------------------------------------------
#  SETTINGS - tweak these
# ---------------------------------------------------------------------------

USE_ICONS = True
POLL_SECONDS = 0.6          # how often the clipboard is checked
MAX_ENTRIES = 200           # unpinned entries kept in the history
MAX_BYTES = 200_000         # bigger clips are not recorded
QUIT_ON_COPY = True         # TUI: close after copying an entry (--stay turns it off)
MENU_ITEMS = 12             # tray: recent entries shown in the menu
MENU_MANAGE = 20            # tray: entries listed in the Pin / Delete submenus
HISTORY_FILE = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
                            "cbtui", "history.json")
IGNORE_PATTERNS = []        # regexes that are never recorded, e.g. [r"^[A-Za-z0-9+/]{40,}$"]

# Nerd Font code points are written as escapes so they survive copy & paste.
ICONS = {
    "clip": "\uf0ea", "pin": "\uf08d", "url": "\uf0c1", "mail": "\uf0e0",
    "path": "\uf07b", "color": "\uf1fc", "code": "\uf121", "lines": "\uf0f6",
    "text": "\uf031", "number": "\uf292",
}
KIND_LABEL = {
    "url": "Link", "mail": "E-mail address", "path": "File path", "color": "Colour",
    "code": "Code / snippet", "lines": "Multi-line text", "text": "Text", "number": "Number",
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


CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def preview(text):
    """First non-empty line, whitespace collapsed: what a list row shows."""
    for line in text.splitlines():
        s = " ".join(CTRL.sub("?", line).split())
        if s:
            return s
    return ""


def age(ts):
    d = int(time.time() - ts)
    if d < 5:
        return "now"
    if d < 60:
        return "%ds" % d
    if d < 3600:
        return "%dm" % (d // 60)
    if d < 86400:
        return "%dh" % (d // 3600)
    return "%dd" % (d // 86400)


def human(n):
    if n < 1000:
        return "%d B" % n
    if n < 1_000_000:
        return "%.1f kB" % (n / 1000.0)
    return "%.1f MB" % (n / 1_000_000.0)


URL_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|www\.)\S+$", re.I)
MAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$")
PATH_RE = re.compile(r"^(?:~|\.{1,2})?/\S[^\n]*$")
COLOR_RE = re.compile(r"^#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$", re.I)
NUM_RE = re.compile(r"^[-+]?\d[\d.,_ ]*$")
CODE_RE = re.compile(r"[{};]\s*$|^\s{2,}\S|\bdef \w+\(|\bfunction\b|=>|#include|"
                     r"^\s*(?:import|from|class|return|const|let|fn)\b", re.M)


def kind_of(text):
    t = text.strip()
    if "\n" in t:
        return "code" if CODE_RE.search(t) else "lines"
    if URL_RE.match(t):
        return "url"
    if MAIL_RE.match(t):
        return "mail"
    if COLOR_RE.match(t):
        return "color"
    if NUM_RE.match(t):
        return "number"
    if PATH_RE.match(t):
        return "path"
    return "text"


# ---------------------------------------------------------------------------
#  data model: entries + a small shared JSON store
# ---------------------------------------------------------------------------

class Entry:
    __slots__ = ("id", "text", "ts", "pinned", "uses", "_kind")

    def __init__(self, text, ts=None, pinned=False, uses=1, id=None):
        self.id = id or uuid.uuid4().hex[:10]
        self.text = text
        self.ts = time.time() if ts is None else ts
        self.pinned = pinned
        self.uses = uses
        self._kind = None

    def kind(self):
        if self._kind is None:
            self._kind = kind_of(self.text)
        return self._kind

    def nlines(self):
        return len(self.text.strip().splitlines()) or 1

    def to_dict(self):
        return {"id": self.id, "text": self.text, "ts": self.ts,
                "pinned": self.pinned, "uses": self.uses}

    @classmethod
    def from_dict(cls, d):
        try:
            return cls(str(d["text"]), float(d.get("ts", 0)), bool(d.get("pinned")),
                       int(d.get("uses", 1)), str(d.get("id") or "") or None)
        except (KeyError, TypeError, ValueError):
            return None


class Store:
    """History kept in a JSON file. Safe to share between the TUI, --daemon and --tray:
    every change is a locked read-modify-write, and readers reload when the file changes.
    With path=None it lives in memory only (demo mode)."""

    def __init__(self, path=None, limit=MAX_ENTRIES, max_bytes=MAX_BYTES):
        self.path, self.limit, self.max_bytes = path, limit, max_bytes
        self.lock = threading.RLock()
        self._items, self._sig = [], None
        if path:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            self._items = self._read()
            self._sig = self._stat()

    # ---- file plumbing ----------------------------------------------------
    def _stat(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _read(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            raw = data["items"] if isinstance(data, dict) else data
            return [e for e in (Entry.from_dict(d) for d in raw if isinstance(d, dict)) if e]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            try:                                            # keep a damaged file instead of eating it
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                pass
            return []

    def _write(self):
        tmp = "%s.%d.tmp" % (self.path, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "items": [e.to_dict() for e in self._items]},
                      f, ensure_ascii=False)
        os.replace(tmp, self.path)
        self._sig = self._stat()

    def _refresh(self):
        if self.path and self._stat() != self._sig:
            self._items = self._read()
            self._sig = self._stat()

    def _trim(self):
        unpinned = sorted((e for e in self._items if not e.pinned), key=lambda e: e.ts, reverse=True)
        drop = {id(e) for e in unpinned[self.limit:]}
        if drop:
            self._items = [e for e in self._items if id(e) not in drop]

    def _mutate(self, fn):
        """fn(items) edits the list in place and returns a truthy value if it changed anything."""
        with self.lock:
            if not self.path:
                r = fn(self._items)
                if r:
                    self._trim()
                return r
            with open(self.path + ".lock", "a") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                self._items = self._read()
                r = fn(self._items)
                if r:
                    self._trim()
                    self._write()
                return r

    # ---- reading ------------------------------------------------------------
    def items(self):
        """Pinned first, then newest first."""
        with self.lock:
            self._refresh()
            return sorted(self._items, key=lambda e: (not e.pinned, -e.ts))

    # ---- changing -----------------------------------------------------------
    def add(self, text):
        def fn(items):
            now = time.time()
            for e in items:
                if e.text == text:
                    # the TUI and the tray may both see the same copy: count it once
                    if e.ts >= max(x.ts for x in items) and now - e.ts < 3:
                        return False
                    e.ts, e.uses = now, e.uses + 1
                    return True
            items.append(Entry(text))
            return True
        return self._mutate(fn)

    def set_pinned(self, eid, on=None):
        """Pin / unpin (on=None toggles). Returns the new state, or None if the entry is gone."""
        out = []

        def fn(items):
            for e in items:
                if e.id == eid:
                    e.pinned = (not e.pinned) if on is None else bool(on)
                    out.append(e.pinned)
                    return True
            return False
        self._mutate(fn)
        return out[0] if out else None

    def delete(self, eid):
        def fn(items):
            n = len(items)
            items[:] = [e for e in items if e.id != eid]
            return len(items) != n
        return self._mutate(fn)

    def clear(self, keep_pinned=True):
        out = [0]

        def fn(items):
            n = len(items)
            items[:] = [e for e in items if keep_pinned and e.pinned]
            out[0] = n - len(items)
            return out[0] > 0
        self._mutate(fn)
        return out[0]


# ---------------------------------------------------------------------------
#  clipboard backends
# ---------------------------------------------------------------------------

class BackendError(Exception):
    pass


class Clipboard:
    """Talks to the real clipboard through wl-clipboard, xclip or xsel."""

    GET = {
        "wl": [["wl-paste", "--no-newline", "--type", "text"]],
        "xclip": [["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"],
                  ["xclip", "-selection", "clipboard", "-o", "-t", "STRING"]],
        "xsel": [["xsel", "--clipboard", "--output"]],
    }
    SET = {
        "wl": ["wl-copy"],
        "xclip": ["xclip", "-selection", "clipboard", "-i"],
        "xsel": ["xsel", "--clipboard", "--input"],
    }

    def __init__(self):
        env = os.environ
        if env.get("WAYLAND_DISPLAY") and shutil.which("wl-paste") and shutil.which("wl-copy"):
            self.kind = "wl"
        elif env.get("DISPLAY") and shutil.which("xclip"):
            self.kind = "xclip"
        elif env.get("DISPLAY") and shutil.which("xsel"):
            self.kind = "xsel"
        else:
            raise BackendError("no clipboard tool found. Install xclip or xsel (X11) or wl-clipboard "
                               "(Wayland), and run inside a graphical session, or try --demo.")
        self.name = {"wl": "wl-clipboard", "xclip": "xclip", "xsel": "xsel"}[self.kind]

    def get(self):
        """Current clipboard text, or None if it is empty / not text."""
        for cmd in self.GET[self.kind]:
            try:
                p = subprocess.run(cmd, capture_output=True, timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                continue
            if p.returncode == 0:
                return p.stdout.decode("utf-8", "replace").replace("\x00", "")
        return None

    def set(self, text):
        try:
            p = subprocess.Popen(self.SET[self.kind], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            p.stdin.write(text.encode("utf-8"))
            p.stdin.close()
        except OSError:
            return False
        try:
            p.wait(timeout=3)                               # these tools fork and keep serving the selection
        except subprocess.TimeoutExpired:
            pass
        return True


DEMO_CLIPS = [
    ("https://docs.python.org/3/library/curses.html", 40, True),
    ("ssh -p 2222 deploy@staging.example.com", 600, True),
    ("def fit(s, width):\n    if width <= 0:\n        return \"\"\n"
     "    return s if swidth(s) <= width else clip(s, width - 1) + \"…\"", 95, False),
    ("maria.santos@example.com", 310, False),
    ("~/.config/bspwm/bspwmrc", 1500, False),
    ("#0082fc", 2200, False),
    ("Meeting moved to Thursday 15:30, room B. Bring the Q3 numbers and the draft roadmap, "
     "we will walk through both before the review.", 4000, False),
    ("4111 1111 1111 1111", 9000, False),
    ("grocery list:\n- oat milk\n- coffee beans\n- lemons\n- rice", 20000, False),
    ("https://github.com/anthropics", 90000, False),
]
DEMO_LIVE = ["The quick brown fox jumps over the lazy dog", "git rebase -i HEAD~4",
             "/var/log/pacman.log", "https://news.ycombinator.com", "TODO: refactor the poller",
             "{\n  \"status\": \"ok\",\n  \"items\": 3\n}"]


class DemoClipboard:
    """Fake clipboard that 'copies' something new every few seconds, for previewing the UI."""
    name = "demo"

    def __init__(self):
        self.text, self.lock = DEMO_CLIPS[0][0], threading.Lock()
        threading.Thread(target=self._copier, daemon=True).start()

    def _copier(self):
        while True:
            time.sleep(random.uniform(7, 12))
            with self.lock:
                self.text = random.choice(DEMO_LIVE)

    def get(self):
        with self.lock:
            return self.text

    def set(self, text):
        time.sleep(0.05)
        with self.lock:
            self.text = text
        return True


def demo_store():
    s = Store(None)
    now = time.time()
    s._items = [Entry(t, now - a, p, random.randint(1, 4)) for t, a, p in DEMO_CLIPS]
    return s


# ---------------------------------------------------------------------------
#  the recorder: shared by the TUI, --daemon and --tray
# ---------------------------------------------------------------------------

class Watcher:
    def __init__(self, clip, store, ignore=(), interval=POLL_SECONDS):
        self.clip, self.store, self.interval = clip, store, interval
        self.ignore = [re.compile(p) for p in list(IGNORE_PATTERNS) + list(ignore)]
        self.paused, self.last, self.last_capture = False, None, 0.0
        self.stop = threading.Event()

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while not self.stop.is_set():
            try:
                self.poll()
            except Exception:                               # never let the recorder die
                pass
            self.stop.wait(self.interval)

    def accepts(self, text):
        if not text.strip() or len(text.encode("utf-8", "replace")) > self.store.max_bytes:
            return False
        return not any(rx.search(text) for rx in self.ignore)

    def poll(self):
        text = self.clip.get()
        if text is None:                                    # empty, or an image / file
            self.last = None
            return
        if text == self.last:
            return
        self.last = text
        if self.paused or not self.accepts(text):
            return
        if self.store.add(text):
            self.last_capture = time.time()


# ---------------------------------------------------------------------------
#  the UI
# ---------------------------------------------------------------------------

class UI:
    def __init__(self, scr, clip, store, watcher):
        self.scr, self.clip, self.store, self.watcher = scr, clip, store, watcher
        self.sel = None              # id of the selected entry
        self.sel_idx = 0
        self.top = 0
        self.filter = ""
        self.asking = ""             # question waiting for y/n, shown above everything
        self.pstate = None           # (label, text, cursor column) while a prompt is open
        self.msg = ("", "dim")
        self.msg_time = 0
        self.done = False
        self.styles = {}
        self.frame = 0
        self.init_colors()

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

    def say(self, text, kind="dim"):
        self.msg = (text, kind)
        self.msg_time = time.time()

    # ----- model for drawing -----------------------------------------------------

    def visible(self):
        items = self.store.items()
        if self.filter:
            f = self.filter.lower()
            items = [e for e in items if f in e.text.lower()]
        return items

    def current(self):
        flat = self.visible()
        if not flat:
            return None
        for i, e in enumerate(flat):
            if e.id == self.sel:
                self.sel_idx = i
                return e
        self.sel_idx = max(0, min(self.sel_idx, len(flat) - 1))
        self.sel = flat[self.sel_idx].id
        return flat[self.sel_idx]

    def move(self, delta):
        flat = self.visible()
        if not flat:
            return
        self.current()
        i = max(0, min(self.sel_idx + delta, len(flat) - 1))
        self.sel = flat[i].id
        self.sel_idx = i

    # ----- drawing ---------------------------------------------------------------

    def clip_row(self, e, num, width, selected):
        suf = "+" if selected else ""
        segs = [("▌" if selected else " ", ("blue" + suf) if selected else "none")]
        segs.append((" %s " % (num if num else " "), "faint" + suf))
        icon = ICONS.get(e.kind(), ICONS["text"]) if USE_ICONS else "•"
        segs.append((" %s  " % icon, ("pink" if e.pinned else "blue") + suf))
        right = []
        n = e.nlines()
        if n > 1:
            right += [("⏎%d" % n, "dim"), ("  ", "none")]
        if e.pinned:
            right.append(("★ ", "pink"))
        if width >= 60:
            right += [("%8s" % human(len(e.text.encode("utf-8", "replace"))), "faint"), ("  ", "none")]
        right += [("%4s" % age(e.ts), "dim"), (" ", "none")]
        rw = sum(swidth(t) for t, _ in right)
        left_w = sum(swidth(t) for t, _ in segs)
        name = fit(preview(e.text) or "(whitespace)", max(width - left_w - rw - 2, 6))
        segs.append((name, ("bold" if selected else "text") + suf))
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
        x0 = 2
        inner = w - 2 * x0
        spin = SPINNER[self.frame % len(SPINNER)]
        items = self.store.items()

        # ---- header ---------------------------------------------------
        title = (ICONS["clip"] + "  " if USE_ICONS else "") + "Clipboard"
        self.put(1, x0, title, "title")
        pill, st = (" PAUSED ", "pill_scan") if self.watcher.paused else (" REC ", "pill_on")
        x = w - x0 - swidth(pill)
        self.put(1, x, pill, st)
        if time.time() - self.watcher.last_capture < 1.5:
            new = " %s NEW " % spin
            self.put(1, x - swidth(new) - 1, new, "pill_busy")
        pinned_n = sum(1 for e in items if e.pinned)
        sub = "%s  ·  %d item%s  ·  %d pinned" % (self.clip.name, len(items),
                                                 "" if len(items) == 1 else "s", pinned_n)
        x = self.put(2, x0, sub, "dim", maxx=w - x0)
        if self.filter:
            self.put(2, x + 2, "/ " + self.filter, "amber", maxx=w - x0)
        self.put(3, x0, "─" * inner, "rule")

        # ---- layout ------------------------------------------------------
        detail_h = 9 if h >= 28 else 0
        list_top = 4
        list_h = h - list_top - 2 - detail_h
        self.draw_list(x0, list_top, inner, list_h)
        if detail_h:
            self.draw_details(x0, h - 2 - detail_h, inner, detail_h)

        # ---- toast + footer -------------------------------------------------
        text, kind = self.msg
        if self.asking:
            self.put(h - 2, x0, "? " + self.asking, "amber", maxx=w - x0)
        elif text and time.time() - self.msg_time < 8:
            self.put(h - 2, x0, text, kind, maxx=w - x0)
        try:
            self.scr.addstr(h - 1, 0, " " * (w - 1), self.styles["foot"])
        except curses.error:
            pass
        x = 1
        for key, label in (("Enter", "copy"), ("1-9", "quick"), ("/", "search"), ("p", "pin"),
                           ("x", "delete"), ("z", "pause"), ("D", "clear"), ("q", "quit")):
            if x + len(key) + len(label) + 4 > w - 1:
                break
            x = self.put(h - 1, x, " %s " % key, "foot_k")
            x = self.put(h - 1, x, label + " ", "foot")
        if self.pstate:                                     # search prompt replaces the footer
            label, text, curpos = self.pstate
            try:
                self.scr.addstr(h - 1, 0, " " * (w - 1), 0)
            except curses.error:
                pass
            x = self.put(h - 1, 0, " %s " % label[:w // 2], "prompt")
            self.put(h - 1, x + 1, text, "none")
            try:
                self.scr.move(h - 1, min(x + 1 + curpos, w - 1))
            except curses.error:
                pass
        self.scr.refresh()

    def draw_list(self, x0, top, inner, height):
        flat = self.visible()
        cur = self.current()
        if not flat:
            if self.filter:
                self.put(top + 1, x0, "No entries match “%s”. Esc clears the search." % self.filter, "dim")
            else:
                self.put(top + 1, x0, "Nothing copied yet. Copy some text and it shows up here.", "dim")
                self.put(top + 2, x0, "Recording only happens while cbtui is open, "
                                      "or if you run it with --daemon / --tray.", "faint")
            return
        num = {e.id: i + 1 for i, e in enumerate(flat[:9])}
        pinned = [e for e in flat if e.pinned]
        recent = [e for e in flat if not e.pinned]
        lines = []   # ("hdr", title, count, style) | ("clip", e) | ("gap",)
        for title, group, style in (("PINNED", pinned, "sect_n"), ("RECENT", recent, "sect_p")):
            if not group:
                continue
            if lines:
                lines.append(("gap",))
            lines.append(("hdr", title, len(group), style))
            lines += [("clip", e) for e in group]
        sel_line = next((i for i, l in enumerate(lines)
                         if l[0] == "clip" and cur and l[1].id == cur.id), 0)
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
                x = self.put(y, x0, "★ " if l[3] == "sect_n" else "○ ", l[3])
                x = self.put(y, x, l[1], l[3])
                self.put(y, x + 1, " %d " % l[2], "dim")
            elif l[0] == "clip":
                selected = bool(cur and l[1].id == cur.id)
                x = x0
                if selected:
                    self.put(y, x0, " " * inner, "none+")
                for text, style in self.clip_row(l[1], num.get(l[1].id), inner, selected):
                    x = self.put(y, x, text, style, maxx=x0 + inner)

    def draw_details(self, x0, top, inner, height):
        self.put(top, x0, "─" * inner, "rule")
        e = self.current()
        if not e:
            return
        icon = ICONS.get(e.kind(), ICONS["text"]) + "  " if USE_ICONS else ""
        self.put(top + 1, x0, icon + KIND_LABEL[e.kind()], "bold", maxx=x0 + inner)
        meta = "%d chars · %d line%s" % (len(e.text), e.nlines(), "" if e.nlines() == 1 else "s")
        self.put(top + 1, x0 + max(inner - swidth(meta), 20), meta, "dim", maxx=x0 + inner)
        row = [("copied ", "dim"), ("just now" if age(e.ts) == "now" else age(e.ts) + " ago", "text"), ("    seen ", "dim"),
               ("%d×" % e.uses, "text"), ("    pinned ", "dim"),
               ("yes", "pink") if e.pinned else ("no", "faint")]
        x = x0
        for t, s in row:
            x = self.put(top + 2, x, t, s, maxx=x0 + inner)
        body = [CTRL.sub("?", l.expandtabs(4)) for l in e.text.splitlines()]
        while body and not body[0].strip():
            body.pop(0)
        room = height - 3
        for i, l in enumerate(body[:room]):
            if i == room - 1 and len(body) > room:
                self.put(top + 3 + i, x0, "… %d more line%s" % (len(body) - room + 1,
                                                                "" if len(body) - room + 1 == 1 else "s"), "faint")
            else:
                self.put(top + 3 + i, x0, fit(l, inner), "text")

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
                self.draw()

    def confirm(self, question):
        self.asking = question + " [y/N]"
        self.draw()
        k = self.getkey()
        self.asking = ""
        return k in ("y", "Y")

    def prompt(self, label, initial="", live=None):
        buf, pos = list(initial), len(initial)
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                self.pstate = (label, "".join(buf), swidth("".join(buf[:pos])))
                self.draw()
                k = self.getkey()
                changed = False
                if k in ("\n", "\r") or k == curses.KEY_ENTER:
                    return "".join(buf)
                if k in ("\x1b", "\x03"):
                    return None
                if k in ("\x7f", "\b") or k == curses.KEY_BACKSPACE:
                    if pos:
                        del buf[pos - 1]
                        pos -= 1
                        changed = True
                elif k == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif k == curses.KEY_RIGHT:
                    pos = min(len(buf), pos + 1)
                elif k == "\x15":
                    buf, pos, changed = [], 0, True
                elif isinstance(k, str) and k.isprintable():
                    buf.insert(pos, k)
                    pos += 1
                    changed = True
                if changed and live:
                    live("".join(buf))
        finally:
            self.pstate = None
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    # ----- actions ---------------------------------------------------------------

    def do_copy(self, e):
        if not self.clip.set(e.text):
            self.say("could not set the clipboard", "red")
            return
        self.watcher.last = e.text                          # don't treat our own copy as news
        self.store.add(e.text)                              # bump it to the top right now
        self.say("copied: " + fit(preview(e.text), 60), "green")
        if QUIT_ON_COPY:
            self.done = True

    def do_search(self):
        old = self.filter

        def live(text):
            self.filter = text
        res = self.prompt("search", self.filter, live)
        self.filter = old if res is None else res
        self.top = 0

    def do_delete(self, e):
        if e.pinned and not self.confirm("Delete pinned entry “%s”?" % fit(preview(e.text), 30)):
            return
        self.move(1 if self.sel_idx < len(self.visible()) - 1 else -1)
        self.store.delete(e.id)
        self.say("deleted", "dim")

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(120)
        while not self.done:
            self.draw()
            k = self.getkey(wait=False)
            if k is None:
                continue
            e = self.current()
            if k in ("q", "Q", "\x03"):
                return
            elif k == "\x1b":
                if self.filter:
                    self.filter = ""
                else:
                    return
            elif k in ("j", curses.KEY_DOWN):
                self.move(1)
            elif k in ("k", curses.KEY_UP):
                self.move(-1)
            elif k == curses.KEY_NPAGE:
                self.move(10)
            elif k == curses.KEY_PPAGE:
                self.move(-10)
            elif k in ("g", curses.KEY_HOME):
                self.move(-9999)
            elif k in ("G", curses.KEY_END):
                self.move(9999)
            elif k in ("\n", "\r", curses.KEY_ENTER, "l", curses.KEY_RIGHT) and e:
                self.do_copy(e)
            elif isinstance(k, str) and k in "123456789" and k:
                flat = self.visible()
                n = int(k) - 1
                if n < len(flat):
                    self.do_copy(flat[n])
            elif k == "p" and e:
                on = self.store.set_pinned(e.id)
                self.say("pinned" if on else "unpinned", "amber" if on else "dim")
            elif k in ("x", "d", curses.KEY_DC) and e:
                self.do_delete(e)
            elif k == "D":
                if self.confirm("Clear the history? Pinned entries stay."):
                    n = self.store.clear()
                    self.say("cleared %d entr%s" % (n, "y" if n == 1 else "ies"), "green")
            elif k == "/":
                self.do_search()
            elif k == "z":
                self.watcher.paused = not self.watcher.paused
                self.say("recording paused" if self.watcher.paused else "recording resumed",
                         "amber" if self.watcher.paused else "green")
            elif k == "r":
                self.say("refreshed")

    def shutdown(self):
        self.watcher.stop.set()


# ---------------------------------------------------------------------------
#  system tray - clipboard applet for polybar / any XEmbed tray (bspwm etc.)
# ---------------------------------------------------------------------------
#  Optional: needs PyGObject + GTK3 (python-gobject / python3-gi + gir1.2-gtk-3.0). The TUI does not.
#  Records with the same Watcher and shares the same history file as the TUI.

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
                subprocess.run(["notify-send", "-a", "cbtui", "-i", "edit-paste", "--",
                                re.sub(r"[\x00-\x1f]", " ", title)[:100], re.sub(r"[\x00-\x1f]", " ", body)[:300]],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return ((px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2) ** 0.5


def _in_rrect(px, py, cx, cy, hw, hh, r):
    qx, qy = abs(px - cx) - hw + r, abs(py - cy) - hh + r
    return (max(qx, 0) ** 2 + max(qy, 0) ** 2) ** 0.5 + min(max(qx, qy), 0) - r <= 0


# the clipboard glyph in a -1..1 box (y down): board, clip on top, three text lines
_LINES = [(-0.24, -0.08, 0.24, -0.08), (-0.24, 0.14, 0.24, 0.14), (-0.24, 0.36, 0.06, 0.36)]
_SLASH = (-0.66, -0.66, 0.66, 0.66)


def draw_clip(n, body, glyph, badge=None, slash=None, ss=3):
    """RGBA bytes of an n x n round clipboard icon. Pure python (supersampled), so no SVG loader is needed.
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
                        if _in_rrect(px, py, 0, 0.10, 0.42, 0.50, 0.10):
                            col = glyph
                            if any(_seg_dist(px, py, *s) <= 0.05 for s in _LINES):
                                col = body
                        if _in_rrect(px, py, 0, -0.42, 0.22, 0.15, 0.07):
                            col = glyph
                            if _in_rrect(px, py, 0, -0.46, 0.09, 0.045, 0.04):
                                col = body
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
    BLUE, OFF = (0, 130, 252), (74, 79, 85)
    AMBER, RED = (255, 170, 0), (229, 72, 77)
    KIND_ICONS = {"url": ("insert-link-symbolic", "text-html-symbolic"),
                  "mail": ("mail-unread-symbolic", "emblem-mail-symbolic"),
                  "path": ("folder-symbolic",),
                  "color": ("color-select-symbolic", "applications-graphics-symbolic"),
                  "code": ("text-x-script-symbolic", "utilities-terminal-symbolic"),
                  "lines": ("text-x-generic-symbolic",),
                  "number": ("accessories-calculator-symbolic", "text-x-generic-symbolic"),
                  "text": ("edit-paste-symbolic", "text-x-generic-symbolic")}
    PIN_ICONS = ("view-pin-symbolic", "starred-symbolic", "emblem-favorite-symbolic")

    def __init__(self, clip, store, watcher, icon="builtin"):
        self.clip, self.store, self.watcher, self.icon_pref = clip, store, watcher, icon
        self.theme = Gtk.IconTheme.get_default()
        self.msg, self.msg_time = "", 0.0
        self.stop = threading.Event()
        self.size, self.mode, self.cache, self.menu = 24, None, {}, None
        self.status = Gtk.StatusIcon()
        self.status.set_title("cbtui")
        self.status.set_name("cbtui")
        self.status.connect("size-changed", self.on_size)
        self.status.connect("activate", lambda i: self.popup(1, Gtk.get_current_event_time()))
        self.status.connect("popup-menu", lambda i, b, t: self.popup(b, t))
        self.watcher.start()
        self.status.set_visible(True)

    def say(self, text, notify=False):
        self.msg, self.msg_time = text, time.time()
        if notify:
            desktop_notify("Clipboard", text)

    # -- icon
    def theme_icon(self):
        n = self.icon_pref
        if n == "auto":
            return next((i for i in ("clipboard", "edit-paste", "edit-paste-symbolic")
                         if self.theme.has_icon(i)), None)
        return n if n != "builtin" and self.theme.has_icon(n) else None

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
            body, glyph, slash = {"rec": (self.BLUE, (255, 255, 255), None),
                                  "off": (self.OFF, (170, 176, 182), self.RED)}[mode]
            raw = draw_clip(64, body, glyph, self.AMBER if badge else None, slash)
            pb = GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(raw), GdkPixbuf.Colorspace.RGB, True, 8, 64, 64, 256)
            pb = pb.scale_simple(n, n, GdkPixbuf.InterpType.HYPER)
        self.cache[key] = pb
        return pb

    def on_size(self, icon, size):
        self.size = max(16, size)
        self.status.set_from_pixbuf(self.pixbuf(*self.mode_key()))
        return True

    def mode_key(self):
        flash = time.time() - self.watcher.last_capture < 1.2
        return ("off" if self.watcher.paused else "rec"), flash

    def tick(self):
        if self.stop.is_set():
            if Gtk.main_level() > 0:
                Gtk.main_quit()
            return False
        key = self.mode_key()
        if key != self.mode:
            self.mode = key
            self.status.set_from_pixbuf(self.pixbuf(*key))
        items = self.store.items()
        tip = ["Recording paused" if self.watcher.paused else "%d item%s" % (len(items), "" if len(items) == 1 else "s")]
        if items:
            newest = max(items, key=lambda e: e.ts)
            tip.append("latest: " + fit(preview(newest.text), 40))
        self.status.set_tooltip_text("Clipboard\n" + "\n".join(tip))
        return True

    # -- menu building
    def icon_for(self, *names):
        return next((n for n in names if n and self.theme.has_icon(n)), None)

    def item(self, label, icon=None, cb=None, sensitive=True, secondary=None, bold=False, dim=False):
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
        lab.set_max_width_chars(44)
        box.pack_start(lab, True, True, 0)
        if secondary:
            sec = Gtk.Label(label=secondary)
            sec.get_style_context().add_class("dim-label")
            box.pack_end(sec, False, False, 12)
        it.add(box)
        it.set_sensitive(sensitive)
        if cb:
            it.connect("activate", lambda *_: cb())
        return it

    def toggle(self, label, active, cb, ellipsize=False):
        it = Gtk.CheckMenuItem(label=label)
        it.set_active(active)                               # before connecting: no spurious "toggled"
        if ellipsize and it.get_child():
            it.get_child().set_ellipsize(Pango.EllipsizeMode.END)
            it.get_child().set_max_width_chars(44)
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

    @staticmethod
    def label(e):
        return preview(e.text) + ("  ⏎" if e.nlines() > 1 else "") or "(whitespace)"

    def clip_item(self, e):
        icons = self.PIN_ICONS if e.pinned else self.KIND_ICONS.get(e.kind(), self.KIND_ICONS["text"])
        return self.item(self.label(e), icons, lambda: self.copy(e), secondary=age(e.ts))

    def build_menu(self):
        items = self.store.items()
        pinned = [e for e in items if e.pinned]
        recent = [e for e in items if not e.pinned][:MENU_ITEMS]
        m = Gtk.Menu()
        m.append(self.item("Clipboard", sensitive=False, bold=True, secondary="%d items" % len(items)))
        m.append(Gtk.SeparatorMenuItem())
        m.append(self.toggle("Record clipboard", not self.watcher.paused, self.set_recording))
        if pinned:
            self.section(m, "Pinned")
            for e in pinned:
                m.append(self.clip_item(e))
        if recent:
            self.section(m, "Recent")
            for e in recent:
                m.append(self.clip_item(e))
        if not items:
            m.append(self.item("Nothing copied yet", sensitive=False))
        else:
            manage = pinned + [e for e in items if not e.pinned][:MENU_MANAGE]
            m.append(Gtk.SeparatorMenuItem())
            m.append(self.submenu(self.item("Pin entries", self.PIN_ICONS),
                                  [self.toggle(self.label(e), e.pinned, lambda on, e=e: self.store.set_pinned(e.id, on),
                                               ellipsize=True) for e in manage]))
            m.append(self.submenu(self.item("Delete entries", ("edit-delete-symbolic", "list-remove-symbolic")),
                                  [self.item(self.label(e), cb=lambda e=e: self.delete(e), secondary=age(e.ts))
                                   for e in manage]))
            m.append(self.item("Clear history…", ("edit-clear-all-symbolic", "edit-clear-symbolic"),
                               self.clear_history))
        if self.msg and time.time() - self.msg_time < 20:
            m.append(Gtk.SeparatorMenuItem())
            m.append(self.item(self.msg, sensitive=False))
        m.append(Gtk.SeparatorMenuItem())
        m.append(self.item("Quit", "application-exit-symbolic", self.quit))
        return m

    # -- actions
    def copy(self, e):
        if self.clip.set(e.text):
            self.watcher.last = e.text
            self.store.add(e.text)
            self.watcher.last_capture = time.time()         # flash the badge
        else:
            self.say("could not set the clipboard", True)

    def set_recording(self, on):
        self.watcher.paused = not on
        self.say("recording resumed" if on else "recording paused")

    def delete(self, e):
        if e.pinned and not self.confirm("Delete pinned entry?", fit(preview(e.text), 80), "Delete"):
            return
        self.store.delete(e.id)

    def clear_history(self):
        if self.confirm("Clear the clipboard history?", "Pinned entries are kept.", "Clear"):
            n = self.store.clear()
            self.say("cleared %d entr%s" % (n, "y" if n == 1 else "ies"), True)

    # -- dialogs (GTK main thread only)
    def confirm(self, title, text, yes_label="Confirm", no_label="Cancel"):
        dlg = Gtk.MessageDialog(message_type=Gtk.MessageType.QUESTION, text=title, secondary_text=text)
        dlg.add_button(no_label, Gtk.ResponseType.NO)
        dlg.add_button(yes_label, Gtk.ResponseType.YES).get_style_context().add_class("suggested-action")
        dlg.set_default_response(Gtk.ResponseType.NO)
        dlg.set_keep_above(True)
        dlg.set_position(Gtk.WindowPosition.CENTER)
        dlg.show_all()
        dlg.present()
        ok = dlg.run() == Gtk.ResponseType.YES
        dlg.destroy()
        return ok

    # -- tray plumbing
    def popup(self, button, t):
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
        self.watcher.stop.set()
        if Gtk.main_level() > 0:
            Gtk.main_quit()
        return False

    def run(self):
        GLib.timeout_add(500, self.tick)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.quit)
        Gtk.main()


def run_tray(args, clip, store, watcher):
    global POPUPS
    POPUPS = not args.no_popups
    if not os.environ.get("DISPLAY"):
        sys.exit("--tray needs an X11 session (DISPLAY is not set)")
    _load_gtk()
    tray = Tray(clip, store, watcher, args.tray_icon)
    try:
        tray.run()
    finally:
        tray.quit()


def run_daemon(watcher):
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    watcher.start()
    while not stop.wait(1.0):
        pass
    watcher.stop.set()


# ---------------------------------------------------------------------------
#  command line helpers
# ---------------------------------------------------------------------------

def nth(store, n):
    items = store.items()
    if 1 <= n <= len(items):
        return items[n - 1]
    print("no entry %d (the history has %d)" % (n, len(items)), file=sys.stderr)
    return None


def main():
    global USE_ICONS, QUIT_ON_COPY
    ap = argparse.ArgumentParser(description="pretty clipboard manager (TUI + tray)")
    ap.add_argument("--demo", action="store_true", help="fake clipboard and history")
    ap.add_argument("--stay", action="store_true", help="keep the TUI open after copying an entry")
    ap.add_argument("--no-icons", action="store_true", help="no Nerd Font icons")
    ap.add_argument("--daemon", action="store_true", help="record the clipboard in the background, no UI")
    ap.add_argument("--tray", action="store_true",
                    help="system tray icon with a clipboard menu (polybar / any XEmbed tray; needs PyGObject + GTK3)")
    ap.add_argument("--tray-icon", default="builtin", metavar="NAME",
                    help="tray icon: builtin (default), auto (theme's clipboard icon) or an icon name")
    ap.add_argument("--no-popups", action="store_true", help="no desktop notifications in --tray mode")
    ap.add_argument("--list", action="store_true", help="print the history and exit")
    ap.add_argument("--get", type=int, metavar="N", help="print entry N and exit")
    ap.add_argument("--copy", type=int, metavar="N", help="put entry N on the clipboard and exit")
    ap.add_argument("--clear", action="store_true", help="delete the history (pinned stay) and exit")
    ap.add_argument("--history", default=HISTORY_FILE, metavar="FILE", help="history file")
    ap.add_argument("--max", type=int, default=MAX_ENTRIES, metavar="N", help="unpinned entries to keep")
    ap.add_argument("--ignore", action="append", default=[], metavar="REGEX", help="never record matching text")
    ap.add_argument("--interval", type=float, default=POLL_SECONDS, metavar="S", help="poll interval, seconds")
    args = ap.parse_args()
    if args.no_icons:
        USE_ICONS = False
    if args.stay:
        QUIT_ON_COPY = False
    for rx in args.ignore:
        try:
            re.compile(rx)
        except re.error as e:
            sys.exit("bad --ignore regex %r: %s" % (rx, e))

    store = demo_store() if args.demo else Store(args.history, limit=max(1, args.max))

    # ---- commands that only need the history
    if args.list:
        try:
            for i, e in enumerate(store.items(), 1):
                print("%d\t%s\t%s%s" % (i, age(e.ts), "★ " if e.pinned else "", preview(e.text)))
            sys.stdout.flush()
        except BrokenPipeError:                             # e.g. `cbtui.py --list | head`
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    if args.get is not None:
        e = nth(store, args.get)
        if not e:
            return 1
        sys.stdout.write(e.text)
        return 0
    if args.clear:
        n = store.clear()
        print("removed %d entr%s (pinned entries kept)" % (n, "y" if n == 1 else "ies"))
        return 0

    # ---- everything below needs a clipboard
    try:
        clip = DemoClipboard() if args.demo else Clipboard()
    except BackendError as e:
        sys.exit(str(e))
    if args.copy is not None:
        e = nth(store, args.copy)
        if not e:
            return 1
        if not clip.set(e.text):
            print("could not set the clipboard", file=sys.stderr)
            return 1
        store.add(e.text)
        return 0

    watcher = Watcher(clip, store, args.ignore, args.interval)
    if args.daemon:
        return run_daemon(watcher)
    if args.tray:
        return run_tray(args, clip, store, watcher)

    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    watcher.start()
    holder = {}

    def run(scr):
        ui = UI(scr, clip, store, watcher)
        holder["ui"] = ui
        ui.run()
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass
    finally:
        watcher.stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
