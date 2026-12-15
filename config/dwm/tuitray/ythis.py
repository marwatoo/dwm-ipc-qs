#!/usr/bin/env python3
"""
yt_tui.py - a pretty terminal browser for your recent YouTube links.

Looks like hotkeys_tui.py (same palette, keycaps, header and footer bar).
Collects YouTube links from your clipboard and browser history, shows them
in a scrollable, searchable list with a thumbnail preview, and lets you play
them with celluloid, copy them, or open them in your browser.

Browsers are found the way browsers.py finds them (.desktop files from system,
user, Flatpak and Snap, plus known binaries on PATH, de-duplicated), and the
history of every detected browser and profile is read. `--detect` shows what
was found.

Thumbnails (no chafa needed) are drawn with the best thing your terminal can do:
kitty graphics or sixel for real pixels, otherwise 24-bit quadrant block art
that works anywhere, plain st included. `--thumbs` forces one.

Python 3.8+. Standard library only for the list; thumbnails want Pillow
(`sudo apt install python3-pil`), or ffmpeg / ImageMagick as a fallback decoder.
Optional: `celluloid` to play, xclip / xsel / wl-clipboard for the clipboard.

Usage
    yt_tui.py [--print] [--plain] [--width N] [--icons | --no-icons]
              [--thumbs auto|kitty|sixel|blocks|halves|off] [--detect]
              [--quit-after-play] [--last]

    (no flag)   interactive TUI
    --last      no UI: play the clipboard link, else the newest from history
                (same behaviour as the old yt.sh)
    --print     render the list once to stdout (ANSI colours), `| less -R`
    --plain     with --print: no colours at all
    --detect    list the detected browsers and their history databases, then exit
    --thumbs    thumbnail backend (default auto; or set YT_TUI_THUMBS)

Keys inside the TUI
    j / k  or  down / up      move              g / G   top / bottom
    PgDn / PgUp or space / b  page
    Enter  or  p              play with celluloid
    c                         copy link         o       open in browser
    Tab / ]   and  S-Tab / [  next / previous source (All, Clipboard, Firefox...)
    /                         search (Enter = keep, Esc = clear)
    r                         rescan            q or Esc   quit

Use it as a dwm scratchpad, for example:
    static const char *scratchpad8cmd[] = { "st", "-t", scratchpad8name,
        "-g", "110x38", "-e", "python3", "/home/YOU/.config/dwm/yt_tui.py", NULL };
"""

import argparse
import base64
import curses
import fcntl
import json
import locale
import os
import re
import select
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unicodedata
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

# ---------------------------------------------------------------------------
#  SETTINGS - tweak these
# ---------------------------------------------------------------------------

TITLE = "YOUTUBE"
USE_ICONS = True            # Nerd Font icons (override with --icons / --no-icons)
QUIT_AFTER_PLAY = False     # close the TUI once celluloid has been launched
PER_DB_LIMIT = 50           # newest links read per browser profile
HOME = Path.home()
CACHE_DIR = HOME / ".cache" / "yt-tui"

SOURCE_ICONS = {
    "Clipboard": "",
    "Firefox": "", "Zen": "", "LibreWolf": "", "Floorp": "",
    "Chrome": "", "Chromium": "", "Brave": "", "Vivaldi": "",
    "Edge": "", "Opera": "",
}
ICON_TITLE = " "      # youtube-play
ICON_BROWSER = "\uf0ac"      # globe, for browsers without an icon of their own
SOURCE_ICONS.update({"Waterfox": SOURCE_ICONS["Firefox"], "Thorium": SOURCE_ICONS["Chromium"]})

# ---------------------------------------------------------------------------
#  DATA: clipboard + browser history
# ---------------------------------------------------------------------------

ID_RE = re.compile(r"(?:youtube\.com/watch\?(?:[^\s\"'<>]*&)?v=|youtu\.be/)([A-Za-z0-9_-]{11})")
URL_RE = re.compile(
    r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com/watch\?[^\s\"'<>]*|youtu\.be/[^\s\"'<>]*)")


class Entry:
    __slots__ = ("video_id", "url", "source", "ts", "title")

    def __init__(self, video_id, url, source, ts, title=""):
        self.video_id, self.url, self.source = video_id, url, source
        self.ts, self.title = ts, title


def canonical(url):
    m = ID_RE.search(url or "")
    if not m:
        return None
    return m.group(1), "https://www.youtube.com/watch?v=" + m.group(1)


def clean_title(t):
    t = (t or "").strip()
    return t[:-len(" - YouTube")] if t.endswith(" - YouTube") else t


def clipboard_read():
    cmds = [["xclip", "-selection", "clipboard", "-o"],
            ["xsel", "--clipboard", "--output"], ["wl-paste"]]
    if os.environ.get("WAYLAND_DISPLAY"):
        cmds.insert(0, cmds.pop())
    for cmd in cmds:
        if shutil.which(cmd[0]):
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
                if r.returncode == 0:
                    return r.stdout
            except (subprocess.SubprocessError, OSError):
                pass
    return ""


def clipboard_write(text):
    cmds = [["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    if not os.environ.get("WAYLAND_DISPLAY"):
        cmds.append(cmds.pop(0))
    for cmd in cmds:
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=3, check=True)
                return True
            except (subprocess.SubprocessError, OSError):
                pass
    # last resort: ask the terminal (OSC 52)
    try:
        sys.stdout.write("\x1b]52;c;%s\x07" % base64.b64encode(text.encode()).decode())
        sys.stdout.flush()
        return True
    except OSError:
        return False


def query_db_copy(db, sql, params=()):
    """Copy a (possibly locked) sqlite DB + WAL to a temp dir and query it."""
    tmp = Path(tempfile.mkdtemp(prefix="yt-tui-"))
    try:
        for suffix in ("", "-wal", "-shm", "-journal"):
            src = db.with_name(db.name + suffix)
            if src.exists():
                shutil.copy2(src, tmp / src.name)
        con = sqlite3.connect(str(tmp / db.name))
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --- browser detection: the same scan browsers.py does -----------------------
# Installed browsers come from .desktop files (system, user, Flatpak, Snap,
# honouring XDG_DATA_DIRS) plus well-known binaries on PATH, de-duplicated by
# desktop id, launcher name and real binary path.  Each detected browser is then
# mapped to the folders where it keeps its profiles, and every history database
# found there is read.  Nothing is hard-coded to one install method any more.

SKIP_IDS = set()                  # desktop ids to ignore, e.g. {"org.gnome.Epiphany.desktop"}
KNOWN_BINARIES = [
    "firefox", "firefox-esr", "librewolf", "floorp", "zen-browser", "zen",
    "chromium", "chromium-browser", "google-chrome-stable", "google-chrome",
    "brave", "brave-browser", "brave-origin", "vivaldi", "vivaldi-stable",
    "opera", "microsoft-edge-stable", "microsoft-edge", "ungoogled-chromium",
    "qutebrowser", "epiphany", "falkon", "midori", "luakit", "nyxt", "surf",
    "badwolf", "netsurf", "min",
    "lynx", "links", "elinks", "w3m", "browsh",
]
TERMINAL_BROWSERS = {"lynx", "links", "elinks", "w3m", "browsh"}   # no history to read

# (regex on "<desktop id> <name> <exec>", label, profile folders under $HOME).
# First match wins.  Flatpak (~/.var/app/<app id>) and Snap (~/snap/<name>)
# folders are added automatically, and so are folders named after the launcher,
# so a browser that is not listed here is still searched.
BROWSER_DATA = [
    (r"librewolf", "LibreWolf", [".librewolf", ".config/librewolf"]),
    (r"floorp", "Floorp", [".floorp"]),
    (r"waterfox", "Waterfox", [".waterfox"]),
    (r"(^|[^a-z])zen([^a-z]|$)", "Zen", [".zen", ".config/zen"]),
    (r"thorium", "Thorium", [".config/thorium"]),
    (r"chromium", "Chromium", [".config/chromium"]),
    (r"google-chrome|google chrome|com\.google\.chrome|(^|[^a-z])chrome([^a-z]|$)", "Chrome",
     [".config/google-chrome", ".config/google-chrome-beta", ".config/google-chrome-unstable"]),
    (r"brave", "Brave", [".config/BraveSoftware"]),
    (r"vivaldi", "Vivaldi", [".config/vivaldi", ".config/vivaldi-snapshot", ".config/vivaldi-stable",
                            ".var/app/com.vivaldi.Vivaldi/config/vivaldi", "snap/vivaldi/common/.config/vivaldi"]),
    (r"msedge|(^|[^a-z])edge([^a-z]|$)", "Edge",
     [".config/microsoft-edge", ".config/microsoft-edge-beta", ".config/microsoft-edge-dev"]),
    (r"opera", "Opera", [".config/opera", ".config/opera-beta", ".config/opera-developer"]),
    (r"firefox|iceweasel", "Firefox",
     [".mozilla/firefox", ".config/mozilla/firefox", "snap/firefox/common/.mozilla/firefox"]),
]
NOT_A_FOLDER = {"flatpak", "env", "snap", "sh", "bash", "python3", "python", "xdg-open",
                "systemd-run", "sudo", "gtk-launch", "browser", "web-browser"}
CACHE_DIRS = {"cache", ".cache", "cache2", "code cache", "gpucache", "shadercache",
              "grshadercache", "dawncache", "service worker", "storage", "extensions",
              "node_modules", "crashpad", "crash reports", "blob_storage", "safe browsing",
              "sessionstore-backups", "component_crx_cache", "optimization_guide_model_store"}


class Browser:
    def __init__(self, bid, name, exec_, terminal=False, source="desktop", path=""):
        self.id, self.name, self.exec = bid, name, exec_
        self.terminal, self.source, self.path = terminal, source, path

    def _toks(self):
        try:
            return shlex.split(self.exec)
        except ValueError:
            return self.exec.split()

    def launcher(self):
        for t in self._toks():
            if t == "env" or "=" in t.split("/")[-1] and not t.startswith("-"):
                continue
            return os.path.basename(t)
        return ""

    def is_terminal(self):
        return self.terminal or self.launcher() in TERMINAL_BROWSERS


def parse_desktop(path):
    """Minimal .desktop parser -> main-section keys."""
    main, cur = {}, None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    cur = main if line.strip("[]") == "Desktop Entry" else None
                    continue
                if cur is None or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if "[" in k:            # localised key, e.g. Name[de]
                    continue
                cur.setdefault(k, v.strip())
    except OSError:
        return {}
    return main


def app_dirs():
    home = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    dirs = [home]
    dirs += (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
    dirs += ["/var/lib/flatpak/exports/share",
             os.path.expanduser("~/.local/share/flatpak/exports/share"),
             "/var/lib/snapd/desktop"]
    seen, out = set(), []
    for d in dirs:
        p = os.path.join(d, "applications")
        if d and p not in seen and os.path.isdir(p):
            seen.add(p)
            out.append(p)
    return out


def looks_like_browser(main):
    if main.get("Type", "Application") != "Application":
        return False
    if main.get("NoDisplay", "").lower() == "true" or main.get("Hidden", "").lower() == "true":
        return False
    return ("WebBrowser" in main.get("Categories", "").split(";")
            or "x-scheme-handler/http" in main.get("MimeType", "").split(";"))


def scan_desktop():
    found, seen_ids = [], set()
    for base in app_dirs():
        for root, _, files in os.walk(base):
            for fn in sorted(files):
                if not fn.endswith(".desktop"):
                    continue
                path = os.path.join(root, fn)
                bid = os.path.relpath(path, base).replace(os.sep, "-")
                if bid in seen_ids or bid in SKIP_IDS:
                    continue
                seen_ids.add(bid)           # earlier dirs take precedence
                main = parse_desktop(path)
                if not main or not looks_like_browser(main) or not main.get("Exec"):
                    continue
                found.append(Browser(bid, main.get("Name", fn[:-8]), main["Exec"],
                                     main.get("Terminal", "").lower() == "true",
                                     "desktop", path))
    return found


def scan_path(covered, covered_real=()):
    found, seen_real = [], set(covered_real)
    for name in KNOWN_BINARIES:
        exe = shutil.which(name)
        if not exe or name in covered:
            continue
        real = os.path.realpath(exe)
        if real in seen_real:               # same binary under another name
            continue
        seen_real.add(real)
        found.append(Browser("bin:" + name, name.replace("-", " ").title(), name,
                             name in TERMINAL_BROWSERS, "path", exe))
    return found


def scan_browsers():
    browsers = scan_desktop()
    covered = {b.launcher() for b in browsers}
    covered_real = set()
    for b in browsers:
        exe = shutil.which(b.launcher()) if b.launcher() else None
        if exe:
            covered_real.add(os.path.realpath(exe))
    browsers += scan_path(covered, covered_real)
    return browsers


# --- from a detected browser to its history databases ------------------------

def browser_label(b):
    probe = " ".join((b.id, b.name, b.exec)).lower()
    for rx, label, dirs in BROWSER_DATA:
        if re.search(rx, probe):
            return label, dirs
    name = re.sub(r"\s*\b(web\s+)?browser\b", "", b.name, flags=re.I).strip()
    return name or b.name, []


def flatpak_id(b):
    if "flatpak" not in b.exec and "/flatpak/" not in b.path:
        return ""
    rx = re.compile(r"[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+){2,}")
    for t in b._toks():
        if rx.fullmatch(t) and not t.startswith("-"):
            return t
    stem = b.id[:-8] if b.id.endswith(".desktop") else b.id
    return stem if rx.fullmatch(stem) else ""


def data_roots(b, listed):
    roots, seen = [], set()

    def add(p):
        p = Path(p)
        try:
            real = p.resolve()
        except OSError:
            return
        if p.is_dir() and real not in seen:
            seen.add(real)
            roots.append(p)

    for d in listed:
        add(HOME / d)
    fid = flatpak_id(b)
    if fid:
        add(HOME / ".var/app" / fid)
    stem = b.id[:-8] if b.id.endswith(".desktop") else b.id
    if "/snapd/" in b.path or "/snap/" in b.exec:
        add(HOME / "snap" / stem.split("_")[0])
    names = {stem.lower(), stem.lower().split(".")[-1], b.launcher().lower()}
    for t in names - NOT_A_FOLDER:
        if len(t) >= 3 and not t.startswith("bin:"):
            for pat in (".config/%s", ".%s", ".local/share/%s"):
                add(HOME / (pat % t))
    return roots


def _is_chromium_history(path):
    """Fallback for profiles without a Preferences file: a sqlite file with a 'urls' table."""
    try:
        with open(path, "rb") as f:
            if f.read(16) != b"SQLite format 3\x00":
                return False
        return bool(query_db_copy(path, "SELECT 1 FROM sqlite_master WHERE name='urls'"))
    except OSError:
        return False


def find_dbs(root, max_depth=5):
    """History databases below one profile folder: [(path, 'firefox' | 'chromium')]."""
    out, base = [], len(Path(root).parts)
    for dp, dn, fn in os.walk(root):
        if len(Path(dp).parts) - base >= max_depth:
            dn[:] = []
        else:
            dn[:] = [d for d in dn if d.lower() not in CACHE_DIRS]
        if "places.sqlite" in fn:
            out.append((Path(dp) / "places.sqlite", "firefox"))
        if "History" in fn and ("Preferences" in fn or _is_chromium_history(Path(dp) / "History")):
            out.append((Path(dp) / "History", "chromium"))   # a Chromium profile folder
    return out


def detect_history_dbs(browsers=None):
    """One (label, db path, kind, browser) per history database, no duplicates."""
    out, seen = [], set()
    for b in (scan_browsers() if browsers is None else browsers):
        if b.is_terminal():
            continue
        label, listed = browser_label(b)
        for root in data_roots(b, listed):
            for db, kind in find_dbs(root):
                real = os.path.realpath(db)
                if real not in seen:
                    seen.add(real)
                    out.append((label, db, kind, b))
    # Fallback: well-known profile folders that exist on disk are read even when
    # the browser itself was not detected (no .desktop file, binary not on PATH,
    # tarball install in /opt, ...).
    for rx, label, dirs in BROWSER_DATA:
        for d in dirs:
            root = HOME / d
            if not root.is_dir():
                continue
            for db, kind in find_dbs(root):
                real = os.path.realpath(db)
                if real not in seen:
                    seen.add(real)
                    out.append((label, db, kind, Browser("dir:" + d, label, "", False, "folder", str(root))))
    return out


def print_detected():
    browsers = scan_browsers()
    dbs = detect_history_dbs(browsers)
    if not browsers:
        print("no web browsers found")
    for b in browsers:
        label, _ = browser_label(b)
        mine = [d for d in dbs if d[3] is b]
        print("%-26s %-8s %s" % (b.name, b.source, "terminal browser, no history" if b.is_terminal()
                                  else "-> %s" % label))
        print("    %s" % b.exec)
        for _, db, kind, _ in mine:
            n = len(query_db_copy(db, FIREFOX_SQL if kind == "firefox" else CHROMIUM_SQL, (PER_DB_LIMIT,)))
            print("    history: %s  (%d youtube links)" % (db, n))
        if not mine and not b.is_terminal():
            twin = next((d[3].name for d in dbs if d[0] == label), None)
            print("    history: " + ("same databases as %s" % twin if twin else "none found"))
    for label, db, kind, b in dbs:
        if b.source == "folder":
            n = len(query_db_copy(db, FIREFOX_SQL if kind == "firefox" else CHROMIUM_SQL, (PER_DB_LIMIT,)))
            print("%-26s %-8s -> %s (browser not detected, profile folder found)" % (label, "folder", label))
            print("    history: %s  (%d youtube links)" % (db, n))

FIREFOX_SQL = """SELECT CAST(last_visit_date / 1000000 AS INTEGER), url, title FROM moz_places
    WHERE (url LIKE '%youtube.com/watch%' OR url LIKE '%youtu.be/%') AND last_visit_date IS NOT NULL
    ORDER BY last_visit_date DESC LIMIT ?"""
# Chromium time = microseconds since 1601-01-01 -> subtract 11,644,473,600 s
CHROMIUM_SQL = """SELECT CAST(last_visit_time / 1000000 - 11644473600 AS INTEGER), url, title FROM urls
    WHERE (url LIKE '%youtube.com/watch%' OR url LIKE '%youtu.be/%') AND last_visit_time IS NOT NULL
    ORDER BY last_visit_time DESC LIMIT ?"""


def _entries(rows, source):
    out = []
    for ts, url, title in rows:
        c = canonical(url)
        if c and isinstance(ts, int):
            out.append(Entry(c[0], c[1], source, ts, clean_title(title)))
    return out


def collect_history():
    found = []
    for label, db, kind, _ in detect_history_dbs():
        sql = FIREFOX_SQL if kind == "firefox" else CHROMIUM_SQL
        found += _entries(query_db_copy(db, sql, (PER_DB_LIMIT,)), label)
    return found


def collect_all():
    """Clipboard first, then history. Newest first, one row per (source, video)."""
    found = []
    for m in URL_RE.finditer(clipboard_read() or ""):
        c = canonical(m.group(0))
        if c:
            found.append(Entry(c[0], c[1], "Clipboard", int(time.time())))
            break
    found += collect_history()
    found.sort(key=lambda e: e.ts, reverse=True)
    seen, out = set(), []
    for e in found:
        k = (e.source, e.video_id)
        if k not in seen:
            seen.add(k)
            out.append(e)
    return out


def _spawn(cmd):
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as e:
        return str(e)
    return None


def play(url):
    if not shutil.which("celluloid"):
        return "celluloid not found in PATH"
    return _spawn(["celluloid", url])


def open_in_browser(url):
    opener = shutil.which("xdg-open")
    if opener:
        return _spawn([opener, url])
    import webbrowser
    return None if webbrowser.open(url) else "no browser opener available"


def _http_get(url, timeout=6):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "yt-tui/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        return None


def fetch_thumbnail(video_id, hires=False):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if hires:                                   # 1280x720 when the video has one
        big = CACHE_DIR / (video_id + ".hi.jpg")
        if big.exists() and big.stat().st_size > 0:
            return big
        data = _http_get("https://i.ytimg.com/vi/%s/maxresdefault.jpg" % video_id)
        if data and len(data) > 4000:
            big.write_bytes(data)
            return big
    path = CACHE_DIR / (video_id + ".jpg")
    if path.exists() and path.stat().st_size > 0:
        return path
    for name in ("mqdefault", "hqdefault"):
        data = _http_get("https://i.ytimg.com/vi/%s/%s.jpg" % (video_id, name))
        if data:
            path.write_bytes(data)
            return path
    return None


def fetch_oembed(url):
    q = urllib.parse.urlencode({"url": url, "format": "json"})
    data = _http_get("https://www.youtube.com/oembed?" + q)
    try:
        return json.loads(data) if data else {}
    except ValueError:
        return {}


def ago(ts):
    d = int(time.time()) - ts
    if d < 60:
        return "now"
    if d < 3600:
        return "%dm ago" % (d // 60)
    if d < 86400:
        return "%dh ago" % (d // 3600)
    if d < 86400 * 30:
        return "%dd ago" % (d // 86400)
    return time.strftime("%Y-%m-%d", time.localtime(ts))


# ---------------------------------------------------------------------------
#  THUMBNAILS: decode -> real pixels (kitty / sixel) or truecolor block art
# ---------------------------------------------------------------------------
# No chafa.  The thumbnail is decoded and resized here (Pillow, else ffmpeg,
# else ImageMagick), then drawn by the best backend the terminal supports:
#   kitty   kitty graphics protocol: real pixels (kitty, WezTerm, Ghostty, ...)
#   sixel   sixel graphics: real pixels (foot, xterm, mlterm, WezTerm, st-sixel, ...)
#   blocks  quadrant characters, 2x2 pixels per cell, 24-bit colour, two colours
#           per cell chosen per cell by least error. Works in any terminal,
#           plain st included, and is noticeably sharper than half blocks.
#   halves  classic half blocks (1x2 pixels per cell), if your font lacks quadrants
# The picture is written straight to the terminal after curses has painted the
# frame, inside the area the layout keeps free for it.

try:
    from PIL import Image
except ImportError:
    Image = None

THUMB_MODES = ("auto", "kitty", "sixel", "blocks", "halves", "off")
THUMB_NOTE = ""                  # why thumbnails are off, shown in the preview pane
KITTY_ID = 4242
CELL_FALLBACK = (9, 18)          # cell size in pixels when the terminal won't say
_CELL_REPORTED = None


def rgb256(r, g, b):
    if r == g == b:
        if r < 8:
            return 16
        if r > 248:
            return 231
        return round((r - 8) / 247 * 24) + 232
    return 16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5)


# --- terminal I/O ------------------------------------------------------------

def tty_write(data):
    fd = sys.stdout.fileno()
    view = memoryview(data)
    while len(view):
        try:
            n = os.write(fd, view)
        except BlockingIOError:
            time.sleep(0.002)
            continue
        except OSError:
            return
        view = view[n:]


def cell_size():
    """Pixel size of one character cell: (width, height)."""
    try:
        rows, cols, xp, yp = struct.unpack(
            "HHHH", fcntl.ioctl(sys.stdout.fileno(), termios.TIOCGWINSZ, b"\0" * 8))
        if rows and cols and xp and yp:
            return max(xp // cols, 1), max(yp // rows, 1)
    except (OSError, ValueError):
        pass
    return _CELL_REPORTED or CELL_FALLBACK


def query_terminal(timeout=0.35):
    """Ask the terminal what it can draw (before curses starts).
    -> {"kitty": bool, "sixel": bool, "cell": (w, h) or None}"""
    caps = {"kitty": False, "sixel": False, "cell": None}
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return caps
    fd = sys.stdin.fileno()
    try:
        old = termios.tcgetattr(fd)
    except termios.error:
        return caps
    buf = b""
    try:
        tty.setcbreak(fd)
        # kitty graphics probe, cell size, then primary device attributes last:
        # terminals answer in order, so the device-attributes reply means "done".
        tty_write(b"\x1b_Gi=31,s=1,v=1,a=q,t=d,f=24;AAAA\x1b\\\x1b[16t\x1b[c")
        end = time.time() + timeout
        while time.time() < end:
            ready, _, _ = select.select([fd], [], [], max(end - time.time(), 0))
            if not ready:
                break
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            buf += chunk
            if re.search(rb"\x1b\[\?[0-9;]*c", buf):
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    caps["kitty"] = b"\x1b_Gi=31;OK" in buf
    m = re.search(rb"\x1b\[\?([0-9;]*)c", buf)
    if m:
        caps["sixel"] = 4 in [int(x) for x in m.group(1).split(b";") if x.isdigit()]
    m = re.search(rb"\x1b\[6;(\d+);(\d+)t", buf)        # reply order is height;width
    if m:
        caps["cell"] = (int(m.group(2)), int(m.group(1)))
    return caps


def have_decoder():
    return bool(Image or shutil.which("ffmpeg") or shutil.which("magick") or shutil.which("convert"))


def has_truecolor():
    forced = os.environ.get("YT_TUI_TRUECOLOR")
    if forced in ("0", "1"):
        return forced == "1"
    if os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit"):
        return True
    term = os.environ.get("TERM", "")
    return bool(re.match(r"(st|foot|alacritty|kitty|xterm-kitty|wezterm|ghostty|konsole)(-|$)", term)
                or "direct" in term or "truecolor" in term)


def pick_mode(want="auto"):
    """Choose the thumbnail backend. Must run before curses starts."""
    global THUMB_NOTE, _CELL_REPORTED
    if want == "off":
        return "off"
    if not have_decoder():
        THUMB_NOTE = "pip install pillow   (thumbnails)"
        return "off"
    if want in ("blocks", "halves"):
        return want
    caps = {"kitty": False, "sixel": False, "cell": None}
    if want == "auto" or not os.environ.get("YT_TUI_NOQUERY"):
        caps = query_terminal()
    if caps["cell"]:
        _CELL_REPORTED = caps["cell"]
    if want == "kitty" or (want == "auto" and caps["kitty"]):
        return "kitty"
    if want == "sixel" or (want == "auto" and caps["sixel"]):
        if Image:
            return "sixel"
        THUMB_NOTE = "sixel needs pillow, using blocks"
    return "blocks"


# --- decoding ------------------------------------------------------------------

def image_size(path):
    try:
        with open(path, "rb") as f:
            data = f.read(1 << 16)
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF or data[i + 1] == 0xFF:
                    i += 1
                    continue
                mk = data[i + 1]
                if mk in (0xD8, 0x01) or 0xD0 <= mk <= 0xD7:
                    i += 2
                    continue
                if 0xC0 <= mk <= 0xCF and mk not in (0xC4, 0xC8, 0xCC):
                    return (int.from_bytes(data[i + 7:i + 9], "big"),
                            int.from_bytes(data[i + 5:i + 7], "big"))
                i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    except OSError:
        pass
    if Image:
        try:
            with Image.open(path) as im:
                return im.size
        except Exception:
            pass
    return 320, 180


def decode_rgb(path, w, h):
    """The image resized to exactly w x h as raw RGB bytes, or None."""
    w, h = max(int(w), 1), max(int(h), 1)
    if Image:
        try:
            resample = getattr(Image, "Resampling", Image).LANCZOS
            with Image.open(path) as im:
                im.draft("RGB", (w * 2, h * 2))          # cheap JPEG downscale
                return im.convert("RGB").resize((w, h), resample).tobytes()
        except Exception:
            pass
    cmds = []
    if shutil.which("ffmpeg"):
        cmds.append(["ffmpeg", "-v", "error", "-i", str(path), "-vf",
                     "scale=%d:%d:flags=lanczos" % (w, h), "-frames:v", "1",
                     "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
    im_bin = shutil.which("magick") or shutil.which("convert")
    if im_bin:
        cmds.append([im_bin, str(path), "-resize", "%dx%d!" % (w, h), "-depth", "8", "rgb:-"])
    for cmd in cmds:
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=10)
        except (subprocess.SubprocessError, OSError):
            continue
        if r.returncode == 0 and len(r.stdout) == w * h * 3:
            return r.stdout
    return None


# --- block art -----------------------------------------------------------------

QUAD_GLYPHS = " ▘▝▀▖▌▞▛▗▚▐▜▄▙▟█"       # index = bits: 1 TL, 2 TR, 4 BL, 8 BR


def _mean(ps):
    n = len(ps)
    return (((sum(p[0] for p in ps) + n // 2) // n),
            ((sum(p[1] for p in ps) + n // 2) // n),
            ((sum(p[2] for p in ps) + n // 2) // n))


def _err(ps, m):
    return sum((p[0] - m[0]) ** 2 + (p[1] - m[1]) ** 2 + (p[2] - m[2]) ** 2 for p in ps)


def _sgr(c, tc, bg):
    if tc:
        return "%d;2;%d;%d;%d" % (48 if bg else 38, c[0], c[1], c[2])
    return "%d;5;%d" % (48 if bg else 38, rgb256(*c))


def render_quads(rgb, cols, rows, tc):
    """rgb is (cols*2) x (rows*2). -> one ANSI string per terminal row."""
    W = cols * 2
    lines = []
    for cy in range(rows):
        out, cur_fg, cur_bg = [], None, None
        for cx in range(cols):
            px = []
            for dy in (0, 1):
                o = ((cy * 2 + dy) * W + cx * 2) * 3
                px.append((rgb[o], rgb[o + 1], rgb[o + 2]))
                px.append((rgb[o + 3], rgb[o + 4], rgb[o + 5]))
            whole = _mean(px)
            # a split has to beat the flat cell clearly, which keeps smooth areas calm
            best = (_err(px, whole) - 96, 0, whole, whole)
            for m in (1, 2, 3, 4, 5, 6, 7):          # 8..14 are the same splits, colours swapped
                fg = [px[i] for i in range(4) if m >> i & 1]
                bg = [px[i] for i in range(4) if not m >> i & 1]
                fm, bm = _mean(fg), _mean(bg)
                e = _err(fg, fm) + _err(bg, bm)
                if e < best[0]:
                    best = (e, m, fm, bm)
            _, m, fg, bg = best
            params = []
            if m:
                s = _sgr(fg, tc, False)
                if s != cur_fg:
                    params.append(s)
                    cur_fg = s
            s = _sgr(bg, tc, True)
            if s != cur_bg:
                params.append(s)
                cur_bg = s
            if params:
                out.append("\x1b[" + ";".join(params) + "m")
            out.append(QUAD_GLYPHS[m])
        out.append("\x1b[0m")
        lines.append("".join(out))
    return lines


def render_halves(rgb, cols, rows, tc):
    """rgb is cols x (rows*2)."""
    lines = []
    for cy in range(rows):
        out, cur_fg, cur_bg = [], None, None
        for cx in range(cols):
            t = ((cy * 2) * cols + cx) * 3
            b = ((cy * 2 + 1) * cols + cx) * 3
            top = _sgr((rgb[t], rgb[t + 1], rgb[t + 2]), tc, False)
            bot = _sgr((rgb[b], rgb[b + 1], rgb[b + 2]), tc, True)
            params = []
            if top != cur_fg:
                params.append(top)
                cur_fg = top
            if bot != cur_bg:
                params.append(bot)
                cur_bg = bot
            if params:
                out.append("\x1b[" + ";".join(params) + "m")
            out.append("▀")
        out.append("\x1b[0m")
        lines.append("".join(out))
    return lines


# --- real pixels ---------------------------------------------------------------

def sixel_encode(rgb, w, h, colors=160):
    """DEC sixel for an RGB image (needs Pillow for the colour quantiser)."""
    img = Image.frombytes("RGB", (w, h), rgb)
    q = getattr(Image, "Quantize", Image)
    d = getattr(Image, "Dither", Image)
    img = img.quantize(colors=colors, method=q.MEDIANCUT, dither=d.FLOYDSTEINBERG)
    pal = img.getpalette() or []
    idx = img.tobytes()
    out = [b"\x1bPq", b'"1;1;%d;%d' % (w, h)]
    for c in sorted(set(idx)):
        r, g, b = pal[3 * c:3 * c + 3]
        out.append(b"#%d;2;%d;%d;%d" % (c, r * 100 // 255, g * 100 // 255, b * 100 // 255))
    shift = bytes((v + 63) & 0xFF for v in range(256))
    for y0 in range(0, h, 6):
        band = {}
        for k in range(min(6, h - y0)):
            bit = 1 << k
            row = idx[(y0 + k) * w:(y0 + k + 1) * w]
            for x, c in enumerate(row):
                a = band.get(c)
                if a is None:
                    a = band[c] = bytearray(w)
                a[x] |= bit
        if y0:
            out.append(b"-")
        n = len(band)
        for i, (c, a) in enumerate(band.items()):
            data = bytes(a).translate(shift).rstrip(b"?")
            data = re.sub(rb"(.)\1{3,}", lambda m: b"!%d%s" % (len(m.group(0)), m.group(1)),
                          data, flags=re.S)
            out.append(b"#%d%s%s" % (c, data, b"$" if i < n - 1 else b""))
    out.append(b"\x1b\\")
    return b"".join(out)


def kitty_encode(rgb, w, h):
    """Kitty graphics protocol: transmit and show at the cursor, zlib-compressed RGB."""
    data = base64.b64encode(zlib.compress(rgb, 3))
    chunks = [data[i:i + 4096] for i in range(0, len(data), 4096)] or [b""]
    out = []
    for i, chunk in enumerate(chunks):
        more = 1 if i < len(chunks) - 1 else 0
        ctrl = ("a=T,f=24,s=%d,v=%d,o=z,i=%d,q=2,C=1,m=%d" % (w, h, KITTY_ID, more)
                if i == 0 else "m=%d" % more)
        out.append(b"\x1b_G" + ctrl.encode() + b";" + chunk + b"\x1b\\")
    return b"".join(out)


# --- one finished thumbnail + the thing that paints it ---------------------------

class Thumb:
    __slots__ = ("cols", "rows", "data")

    def __init__(self, cols, rows, data):
        self.cols, self.rows, self.data = cols, rows, data


def fit_cells(iw, ih, bcols, brows, cw, ch):
    """Largest cols x rows (in cells) that holds an iw x ih picture inside the box."""
    s = min(bcols * cw / iw, brows * ch / ih)
    return (max(1, min(bcols, round(iw * s / cw))),
            max(1, min(brows, round(ih * s / ch))))


def build_thumb(path, mode, bcols, brows, cw, ch, tc):
    iw, ih = image_size(path)
    if mode in ("kitty", "sixel"):
        s = min(bcols * cw / iw, brows * ch / ih)
        pw, ph = max(int(iw * s), 1), max(int(ih * s), 1)
        rgb = decode_rgb(path, pw, ph)
        if not rgb:
            return None
        data = kitty_encode(rgb, pw, ph) if mode == "kitty" else sixel_encode(rgb, pw, ph)
        return Thumb(-(-pw // cw), -(-ph // ch), data)
    cols, rows = fit_cells(iw, ih, bcols, brows, cw, ch)
    if mode == "halves":
        rgb = decode_rgb(path, cols, rows * 2)
        return Thumb(cols, rows, render_halves(rgb, cols, rows, tc)) if rgb else None
    rgb = decode_rgb(path, cols * 2, rows * 2)
    return Thumb(cols, rows, render_quads(rgb, cols, rows, tc)) if rgb else None


class Overlay:
    """Paints a finished thumbnail over the blank area curses keeps free for it."""

    def __init__(self, mode):
        self.mode = mode
        self.cur = None                  # (thumb, x, y) currently on screen

    def wants(self, thumb, x, y):
        return self.cur is not None and self.cur[0] is thumb and self.cur[1:] == (x, y)

    def hide(self):
        if not self.cur:
            return
        thumb, x, y = self.cur
        self.cur = None
        out = [b"\x1b7"]
        if self.mode == "kitty":
            out.append(b"\x1b_Ga=d,d=I,i=%d,q=2\x1b\\" % KITTY_ID)
        else:
            for r in range(thumb.rows):
                out.append(b"\x1b[%d;%dH\x1b[0m%s" % (y + r + 1, x + 1, b" " * thumb.cols))
        out.append(b"\x1b8")
        tty_write(b"".join(out))

    def show(self, thumb, x, y):
        if self.wants(thumb, x, y):
            return
        self.hide()
        out = [b"\x1b7"]                 # save the cursor curses expects, restore it after
        if self.mode in ("kitty", "sixel"):
            out.append(b"\x1b[%d;%dH" % (y + 1, x + 1))
            out.append(thumb.data)
        else:
            for r, line in enumerate(thumb.data):
                out.append(b"\x1b[%d;%dH" % (y + r + 1, x + 1))
                out.append(line.encode("utf-8"))
        out.append(b"\x1b8")
        tty_write(b"".join(out))
        self.cur = (thumb, x, y)

    def forget(self):
        """The screen was wiped by curses; nothing of ours is left to erase."""
        self.cur = None


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
#  STYLES / TEXT HELPERS   (palette shared with hotkeys_tui.py)
# ---------------------------------------------------------------------------
# style -> (fg256, bg256, bold, underline, fallback_fg8, fallback_bg8)
STYLES = {
    "title":   (116, -1, True, False, 6, -1),
    "sub":     (244, -1, False, False, 7, -1),
    "section": (175, -1, True, False, 5, -1),
    "rule":    (238, -1, False, False, 7, -1),
    "mod":     (252, 238, True, False, 7, 0),
    "key":     (16, 108, True, False, 0, 2),
    "plus":    (240, -1, False, False, 7, -1),
    "label":   (210, -1, False, False, 1, -1),
    "hit":     (16, 221, True, False, 0, 3),
    "footer":  (244, 235, False, False, 7, 0),
    "prompt":  (221, 235, True, False, 3, 0),
    "ok":      (108, 235, True, False, 2, 0),
    "err":     (203, 235, True, False, 1, 0),
    "url":     (110, -1, False, True, 4, -1),
    "selbar":  (116, 237, True, False, 6, 0),
    "seltime": (250, 237, False, False, 7, 0),
    "sellabel": (223, 237, True, False, 3, 0),
    "selfill": (244, 237, False, False, 7, 0),
    "none":    (-1, -1, False, False, -1, -1),
}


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


def seg_width(segs):
    return sum(swidth(t) for t, _ in segs)


def wrap(text, width):
    width = max(width, 4)
    out, line = [], ""
    for word in text.split():
        while swidth(word) > width:          # very long token (URLs): hard split
            if line:
                out.append(line)
                line = ""
            piece = clip(word, width)
            out.append(piece)
            word = word[len(piece):]
        if not word:
            continue
        if line and swidth(line) + 1 + swidth(word) > width:
            out.append(line)
            line = word
        else:
            line = (line + " " + word) if line else word
    if line:
        out.append(line)
    return out or [""]


def fit(text, width):
    if swidth(text) <= width:
        return text
    return clip(text, max(width - 1, 0)) + "…" if width > 1 else clip(text, width)


def chip_text(src):
    if src == "All":
        return "All"
    icon = SOURCE_ICONS.get(src, ICON_BROWSER) if USE_ICONS else ""
    return "%s %s" % (icon, src) if icon else src


def highlight(text, query, base="label"):
    toks = query.split()
    if not toks:
        return [(text, base)]
    i = text.lower().find(toks[0].lower())
    if i < 0:
        return [(text, base)]
    n = len(toks[0])
    return [(text[:i], base), (text[i:i + n], "hit"), (text[i + n:], base)]


def entry_segs(e, title, width, chipw, query, selected):
    chip = " %s " % chip_text(e.source)
    time_s = ago(e.ts).ljust(10)
    if selected:
        segs = [("▌ ", "selbar"), (time_s, "seltime"), (chip, "key"),
                (" " * (chipw - swidth(chip) + 2), "selfill")]
        base = "sellabel"
    else:
        segs = [("  ", "none"), (time_s, "sub"), (chip, "mod"),
                (" " * (chipw - swidth(chip) + 2), "none")]
        base = "label"
    room = max(width - seg_width(segs), 0)
    segs += highlight(fit(title, room), query, base)
    if selected:
        segs.append((" " * max(width - seg_width(segs), 0), "selfill"))
    return segs


def entry_hay(e, title):
    return ("%s %s %s" % (e.source, title, e.url)).lower()


# ---------------------------------------------------------------------------
#  OUTPUT: plain / ANSI  (--print)
# ---------------------------------------------------------------------------

def ansi(style):
    fg, bg, bold, ul, _, _ = STYLES[style]
    codes = ["0"]
    if bold:
        codes.append("1")
    if ul:
        codes.append("4")
    if fg >= 0:
        codes.append("38;5;%d" % fg)
    if bg >= 0:
        codes.append("48;5;%d" % bg)
    return "\x1b[" + ";".join(codes) + "m"


def header_lines(count, status, sources, active):
    icon = ICON_TITLE if USE_ICONS else "▶  "
    chips = [("  ", "none")]
    for s in sources:
        chips.append((" %s " % chip_text(s), "key" if s == active else "mod"))
        chips.append(("  ", "none"))
    return [
        [("  " + icon + " " + TITLE, "title")],
        [("  %d link%s  ·  %s" % (count, "" if count == 1 else "s", status), "sub")],
        chips,
        [],
    ]


def print_mode(entries, width, color):
    chipw = max([swidth(" %s " % chip_text(e.source)) for e in entries] or [0])
    sources = ["All"] + sorted({e.source for e in entries})
    lines = header_lines(len(entries), "browser history + clipboard", sources, "All")
    for e in entries:
        lines.append([("  ", "none")] + entry_segs(
            e, e.title or e.video_id, max(width - 4, 20), chipw, "", False))
    for line in lines:
        if color:
            print("".join(ansi(st) + t + "\x1b[0m" for t, st in line))
        else:
            print("".join(t for t, _ in line).rstrip())


# ---------------------------------------------------------------------------
#  CURSES UI
# ---------------------------------------------------------------------------

class UI:
    HDR = 4

    def __init__(self, scr, mode="off"):
        self.scr = scr
        self.entries = []
        self.scanning = True
        self.filter = "All"
        self.query = ""
        self.searching = False
        self.sel = 0
        self.top = 0
        self.msg = None                  # (text, style, expires)
        self.meta = {}                   # video_id -> oembed dict
        self.thumbs = {}                 # (video_id, w, h) -> rows | None (failed)
        self.pending = set()
        self.wanted = None
        self.lock = threading.Lock()
        self.sem = threading.Semaphore(2)
        self.pairs = {}
        self.dyn = {}
        self.next_pair = len(STYLES) + 1
        self.mode = mode
        self.truecolor = has_truecolor()
        self.overlay = Overlay(mode)
        self.init_colors()
        if mode in ("blocks", "halves") and not (self.truecolor or self.rich):
            self.mode = self.overlay.mode = "off"
            global THUMB_NOTE
            THUMB_NOTE = "thumbnails need a 256-colour terminal"
        elif mode != "off":
            self.say("thumbnails: " + mode, "ok", 2.5)
        self.rescan()

    # ---- colours -------------------------------------------------------
    def init_colors(self):
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        self.rich = curses.COLORS >= 256
        for i, (name, st) in enumerate(STYLES.items(), start=1):
            fg, bg = (st[0], st[1]) if self.rich else (st[4], st[5])
            try:
                curses.init_pair(i, fg, bg)
            except curses.error:
                curses.init_pair(i, -1, -1)
            attr = curses.color_pair(i)
            if st[2]:
                attr |= curses.A_BOLD
            if st[3]:
                attr |= curses.A_UNDERLINE
            self.pairs[name] = attr

    def pair_for(self, fg, bg):
        key = (fg, bg)
        attr = self.dyn.get(key)
        if attr is None:
            if self.next_pair >= curses.COLOR_PAIRS:
                return 0
            try:
                curses.init_pair(self.next_pair, fg, bg)
            except curses.error:
                return 0
            attr = curses.color_pair(self.next_pair)
            self.dyn[key] = attr
            self.next_pair += 1
        return attr

    def put(self, y, x, segs, maxw):
        for text, style in segs:
            if x >= maxw:
                break
            text = clip(text, maxw - x)
            if not text:
                continue
            attr = self.pair_for(*style) if isinstance(style, tuple) else self.pairs.get(style, 0)
            try:
                self.scr.addstr(y, x, text, attr)
            except curses.error:
                pass
            x += swidth(text)

    # ---- data ------------------------------------------------------------
    def say(self, text, style="ok", secs=3.0):
        self.msg = (text, style, time.time() + secs)

    def rescan(self):
        self.scanning = True
        self.thumbs = {k: v for k, v in list(self.thumbs.items()) if v}
        self.meta = {k: v for k, v in list(self.meta.items()) if v}

        def work():
            entries = collect_all()
            self.entries = entries
            self.scanning = False
            self.sel = self.top = 0
        threading.Thread(target=work, daemon=True).start()

    def title_of(self, e):
        return self.meta.get(e.video_id, {}).get("title") or e.title or e.video_id

    def sources(self):
        return ["All"] + sorted({e.source for e in self.entries})

    def filtered(self):
        toks = self.query.lower().split()
        out = []
        for e in list(self.entries):
            if self.filter != "All" and e.source != self.filter:
                continue
            if toks:
                hay = entry_hay(e, self.title_of(e))
                if not all(t in hay for t in toks):
                    continue
            out.append(e)
        return out

    def want(self, e, key, bcols, brows, cw, ch):
        """Fetch oembed + thumbnail for the selected entry in the background."""
        self.wanted = e.video_id
        need_t = (key is not None and self.mode != "off" and key not in self.thumbs
                  and ("t",) + key not in self.pending)
        need_m = e.video_id not in self.meta and ("m", e.video_id) not in self.pending
        if not (need_t or need_m):
            return
        with self.lock:
            if need_t:
                self.pending.add(("t",) + key)
            if need_m:
                self.pending.add(("m", e.video_id))

        def work():
            try:
                with self.sem:
                    if self.wanted != e.video_id:
                        return                      # user moved on; retried if reselected
                    if need_t:
                        thumb = None
                        try:
                            path = fetch_thumbnail(e.video_id, self.mode in ("kitty", "sixel"))
                            if path:
                                thumb = build_thumb(path, self.mode, bcols, brows, cw, ch,
                                                    self.truecolor)
                        except Exception:
                            thumb = None
                        self.thumbs[key] = thumb
                        while len(self.thumbs) > 60:         # bound memory: drop the oldest
                            self.thumbs.pop(next(iter(self.thumbs)), None)
                    if need_m:
                        self.meta[e.video_id] = fetch_oembed(e.url)
            finally:
                with self.lock:
                    if key is not None:
                        self.pending.discard(("t",) + key)
                    self.pending.discard(("m", e.video_id))
        threading.Thread(target=work, daemon=True).start()

    # ---- drawing -----------------------------------------------------------
    def preview_lines(self, e, pw, key, rrows):
        lines = [[("PREVIEW", "section")], [("─" * min(pw, 30), "rule")]]
        if self.mode == "off":
            block = [[("  " + (THUMB_NOTE or "thumbnails off"), "sub")]]
        elif key not in self.thumbs:
            block = [[("  loading thumbnail…", "sub")]]
        elif not self.thumbs[key]:
            block = [[("  (no thumbnail)", "sub")]]
        else:
            block = []                  # the picture is painted over this area after the frame
        # fixed height: the text below must not jump when the thumbnail arrives
        lines += (block + [[] for _ in range(rrows)])[:rrows]
        meta = self.meta.get(e.video_id, {})
        lines.append([])
        for part in wrap(self.title_of(e), pw):
            lines.append([(part, "title")])
        if meta.get("author_name"):
            lines.append([("by " + meta["author_name"], "sub")])
        lines.append([])
        lines.append([(" %s " % chip_text(e.source), "mod"), ("  " + ago(e.ts), "label")])
        lines.append([])
        for part in wrap(e.url, pw):
            lines.append([(part, "url")])
        return lines

    def draw(self):
        scr = self.scr
        h, w = scr.getmaxyx()
        scr.erase()
        items = self.filtered()
        n = len(items)
        target = None                    # (thumb, x, y) to paint over the preview area
        self.sel = max(0, min(self.sel, n - 1)) if n else 0
        view_h = max(h - self.HDR - 1, 1)
        if self.sel < self.top:
            self.top = self.sel
        elif self.sel >= self.top + view_h:
            self.top = self.sel - view_h + 1
        self.top = max(0, min(self.top, max(n - view_h, 0)))

        sources = self.sources()
        if self.filter not in sources:
            self.filter = "All"
        status = "scanning clipboard + browser history…" if self.scanning else \
            ("filter: %s" % self.filter if self.filter != "All" else "all sources")
        for i, line in enumerate(header_lines(len(items), status, sources, self.filter)):
            if i < h:
                self.put(i, 0, line, w)

        two = w >= 96
        inner = max(w - 4, 20)
        gap = 4
        lw = inner * 11 // 20 if two else inner
        pw = inner - lw - gap
        xp = 2 + lw + gap
        chipw = max([swidth(" %s " % chip_text(e.source)) for e in self.entries] or [0])

        if not n:
            if self.scanning:
                text = "  scanning clipboard + browser history…"
            elif self.query:
                text = "  nothing matches “%s”" % self.query
            else:
                text = "  no YouTube links found  ·  copy one, or press r to rescan"
            self.put(self.HDR, 0, [(text, "sub")], w)
        else:
            for i in range(view_h):
                j = self.top + i
                if j >= n:
                    break
                e = items[j]
                self.put(self.HDR + i, 2,
                         entry_segs(e, self.title_of(e), lw, chipw, self.query, j == self.sel),
                         2 + lw)
            sel = items[self.sel]
            if two:
                cw, ch = cell_size()
                # the preview box is 16:9; any other picture is fitted inside it
                rcols, rrows = fit_cells(16, 9, max(8, min(pw, 72)),
                                         max(3, min(view_h - 13, 22)), cw, ch)
                key = (sel.video_id, rcols, rrows, cw, ch, self.mode)
                self.want(sel, key, rcols, rrows, cw, ch)
                if self.thumbs.get(key):
                    target = (self.thumbs[key], xp, self.HDR + 2)
                for i in range(view_h):
                    self.put(self.HDR + i, xp - gap // 2, [("│", "rule")], w)
                for i, line in enumerate(self.preview_lines(sel, pw, key, rrows)[:view_h]):
                    self.put(self.HDR + i, xp, line, min(xp + pw, w))
            else:
                self.want(sel, None, 0, 0, 1, 1)

        # footer
        if self.searching:
            foot = [("  / " + self.query + "▏", "prompt")]
        elif self.msg and self.msg[2] > time.time():
            foot = [("  " + self.msg[0], self.msg[1])]
        elif self.query:
            foot = [("  filter: %s   (Esc clears · / edits)" % self.query, "prompt")]
        else:
            foot = [("  ⏎ play · c copy · o browser · tab source · / search · r rescan · q quit",
                     "footer")]
        right = "%d/%d " % (self.sel + 1 if n else 0, n)
        used = seg_width(foot)
        foot.append((" " * max(w - used - len(right) - 1, 0) + right, "footer"))
        try:
            scr.addstr(h - 1, 0, " " * (w - 1), self.pairs["footer"])
        except curses.error:
            pass
        self.put(h - 1, 0, foot, w - 1)
        if self.overlay.cur and not (target and self.overlay.wants(*target)):
            self.overlay.hide()         # selection moved or layout changed: clear the old picture
        scr.refresh()
        if target:
            self.overlay.show(*target)
        return view_h, items

    # ---- actions -----------------------------------------------------------
    def current(self, items):
        return items[self.sel] if items else None

    def do_play(self, e):
        err = play(e.url)
        if err:
            self.say("✗ " + err, "err")
            return False
        self.say("▶ playing: " + self.title_of(e))
        return True

    def do_copy(self, e):
        if clipboard_write(e.url):
            self.say("✓ copied " + e.url)
        else:
            self.say("✗ no clipboard tool found (xclip / xsel / wl-clipboard)", "err")

    def do_open(self, e):
        err = open_in_browser(e.url)
        self.say("✗ " + err if err else "✓ opened in browser", "err" if err else "ok")

    def cycle(self, step):
        srcs = self.sources()
        i = srcs.index(self.filter) if self.filter in srcs else 0
        self.filter = srcs[(i + step) % len(srcs)]
        self.sel = self.top = 0

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.idlok(False)          # no line-scroll tricks: the layout is a 2-pane split
        self.scr.scrollok(False)
        self.scr.timeout(120)
        while True:
            view_h, items = self.draw()
            try:
                k = self.scr.get_wch()
            except curses.error:
                continue
            if self.searching:
                if k in ("\n", "\r") or k == curses.KEY_ENTER:
                    self.searching = False
                elif k == "\x1b":
                    self.searching, self.query, self.sel, self.top = False, "", 0, 0
                elif k in ("\x7f", "\b") or k == curses.KEY_BACKSPACE:
                    self.query = self.query[:-1]
                    self.sel = self.top = 0
                elif isinstance(k, str) and k.isprintable():
                    self.query += k
                    self.sel = self.top = 0
                continue
            e = self.current(items)
            if k in ("q", "Q"):
                return
            if k == "\x1b":
                if self.query:
                    self.query, self.sel, self.top = "", 0, 0
                else:
                    return
            elif k == "/":
                self.searching = True
            elif k in ("j", curses.KEY_DOWN):
                self.sel += 1
            elif k in ("k", curses.KEY_UP):
                self.sel -= 1
            elif k in (" ", curses.KEY_NPAGE):
                self.sel += view_h - 1
            elif k in ("b", curses.KEY_PPAGE):
                self.sel -= view_h - 1
            elif k in ("g", curses.KEY_HOME):
                self.sel = 0
            elif k in ("G", curses.KEY_END):
                self.sel = len(items) - 1
            elif k in ("\t", "]"):
                self.cycle(1)
            elif k in (curses.KEY_BTAB, "["):
                self.cycle(-1)
            elif k == "r":
                self.rescan()
            elif k == "\x0c" or k == curses.KEY_RESIZE:      # Ctrl-L: full repaint
                self.scr.clear()
                self.overlay.forget()
            elif e and (k in ("\n", "\r", "p") or k == curses.KEY_ENTER):
                if self.do_play(e) and QUIT_AFTER_PLAY:
                    return
            elif e and k == "c":
                self.do_copy(e)
            elif e and k == "o":
                self.do_open(e)


def tui(mode="off"):
    os.environ.setdefault("ESCDELAY", "25")

    def main(scr):
        ui = UI(scr, mode)
        try:
            ui.run()
        finally:
            ui.overlay.hide()

    curses.wrapper(main)


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="YouTube links TUI (clipboard + browser history)")
    ap.add_argument("--last", action="store_true",
                    help="no UI: play the clipboard link, else the newest from history")
    ap.add_argument("--print", action="store_true", help="render the list once and exit")
    ap.add_argument("--plain", action="store_true", help="with --print: no colours")
    ap.add_argument("--icons", dest="icons", action="store_true", default=None,
                    help="use Nerd Font icons")
    ap.add_argument("--no-icons", dest="icons", action="store_false", help="plain text only")
    ap.add_argument("--quit-after-play", action="store_true",
                    help="close the TUI after launching celluloid")
    ap.add_argument("--width", type=int, default=0, help="with --print: force width")
    ap.add_argument("--thumbs", choices=THUMB_MODES,
                    default=os.environ.get("YT_TUI_THUMBS", "auto"),
                    help="thumbnail backend: kitty/sixel (real pixels), blocks, halves, off")
    ap.add_argument("--detect", action="store_true",
                    help="list detected browsers and their history databases, then exit")
    args = ap.parse_args()

    global USE_ICONS, QUIT_AFTER_PLAY
    if args.icons is not None:
        USE_ICONS = args.icons
    if args.quit_after_play:
        QUIT_AFTER_PLAY = True
    locale.setlocale(locale.LC_ALL, "")

    if args.detect:
        print_detected()
        return

    if args.last:
        entries = collect_all()
        if not entries:
            sys.exit("No YouTube link or video found.")
        err = play(entries[0].url)
        if err:
            sys.exit(err)
        print("Playing: " + entries[0].url)
        return

    if args.print or not sys.stdout.isatty():
        entries = collect_all()
        width = args.width or (os.get_terminal_size().columns if sys.stdout.isatty() else 120)
        print_mode(entries, width, args.print and not args.plain)
        return
    try:
        tui(pick_mode(args.thumbs if args.thumbs in THUMB_MODES else "auto"))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
