#!/usr/bin/env python3
"""
yttui.py - a pretty YouTube downloader + converter for the terminal.

A TUI on top of `yt-dlp` and `ffmpeg`, standard library only (curses),
Python 3.8+. Paste one or more links, they are queued, downloaded as mp4,
converted to MP4 / MKV / MOV / WebM and saved to your Videos folder, with live
progress bars, speed and ETA. Nothing is ever overwritten.

Usage
    yttui.py [URL ...] [--format mp4|mkv|mov|webm] [--out DIR]
             [--demo] [--once] [--no-icons]

    URL ...       links to queue right away
    --format      output format for new downloads (default: mp4)
    --out         output folder (default: XDG Videos, then Downloads, then ~)
    --demo        fake downloads, to preview the interface
    --once        quit by itself when everything is finished (for scripts)
    --no-icons    plain text instead of Nerd Font icons

Keys
    j k / arrows    move                a  add link(s)       A  add link + file name
    v               add link from clipboard                  f F  next / previous format
    o               change output folder                     x  cancel running / remove entry
    r               retry failed / cancelled                 c  clear finished entries
    Enter           open the folder of a finished download   q  quit

Needs `yt-dlp` and `ffmpeg` (Debian: sudo apt install ffmpeg pipx nodejs;
pipx install yt-dlp). YouTube often wants a JS runtime for yt-dlp, hence
nodejs (or deno). Keep yt-dlp current:  pipx upgrade yt-dlp
Clipboard paste (v) uses wl-paste, xclip or xsel, whichever is installed.
As a dwm scratchpad:
    static const char *scratchpad7cmd[] = { "st", "-t", scratchpad7name,
        "-c", scratchpad7name, "-g", "100x28",
        "-e", "python3", "/home/YOU/.config/dwm/yttui.py", NULL };
"""

import argparse
import curses
import itertools
import glob
import locale
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

# Apps started from a launcher / scratchpad may not have ~/.local/bin (pipx) on PATH.
for _p in (os.path.expanduser("~/.local/bin"), "/usr/local/bin"):
    if _p not in os.environ.get("PATH", "").split(":"):
        os.environ["PATH"] = _p + ":" + os.environ.get("PATH", "")

# ---------------------------------------------------------------------------
#  SETTINGS - tweak these
# ---------------------------------------------------------------------------

USE_ICONS = True
PARALLEL_JOBS = 1           # how many downloads run at the same time
INFO_TIMEOUT = 45           # seconds to wait for yt-dlp to read the video title
CLEAR_MESSAGE_AFTER = 12    # seconds a toast stays visible

H264 = ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-c:a", "copy"]

# key, label, extension, ffmpeg arguments
FORMATS = [
    ("mp4", "MP4 · H.264, audio copy", "mp4", H264),
    ("mkv", "MKV · H.264, audio copy", "mkv", H264),
    ("mov", "MOV · H.264, audio copy", "mov", H264),
    ("webm", "WebM · VP9 + Opus", "webm",
     ["-c:v", "libvpx-vp9", "-crf", "32", "-b:v", "0",
      "-deadline", "realtime", "-cpu-used", "8", "-c:a", "libopus"]),
]

ICONS = {
    "youtube": "\uf16a", "queued": "\uf017", "download": "\uf019",
    "convert": "\uf021", "done": "\uf00c", "failed": "\uf00d",
    "cancelled": "\uf05e", "folder": "\uf07b", "film": "\uf008",
}
PLAIN = {
    "queued": "·", "download": "↓", "convert": "⟳", "done": "✓",
    "failed": "✗", "cancelled": "–", "film": "•",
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

ACTIVE_STATES = ("fetching", "downloading", "converting")
FINISHED_STATES = ("done", "failed", "cancelled")


def glyph(name):
    return ICONS.get(name, "•") if USE_ICONS else PLAIN.get(name, "•")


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


def short_path(path):
    home = os.path.expanduser("~")
    if path == home:
        return "~"
    if path.startswith(home + os.sep):
        return "~" + path[len(home):]
    return path


def fmt_eta(seconds):
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return "%d:%02d:%02d" % (seconds // 3600, seconds % 3600 // 60, seconds % 60)
    return "%02d:%02d" % (seconds // 60, seconds % 60)


def default_folder():
    """XDG Videos dir (localised), then Downloads, then home."""
    wanted = {}
    try:
        with open(os.path.expanduser("~/.config/user-dirs.dirs"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r'\s*XDG_(\w+)_DIR="?(.*?)"?\s*$', line)
                if m:
                    wanted[m.group(1)] = m.group(2).replace("$HOME", os.path.expanduser("~"))
    except OSError:
        pass
    for key, fallback in (("VIDEOS", "~/Videos"), ("DOWNLOAD", "~/Downloads")):
        path = wanted.get(key) or os.path.expanduser(fallback)
        if os.path.isdir(path):
            return path
    return os.path.expanduser("~")


def clipboard_text():
    for cmd in (["wl-paste", "-n"], ["xclip", "-o", "-selection", "clipboard"], ["xsel", "-ob"]):
        if not shutil.which(cmd[0]):
            continue
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            continue
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout
    return ""


def open_folder(path):
    opener = shutil.which("xdg-open") or shutil.which("gio")
    if not opener:
        return False
    cmd = [opener, path] if os.path.basename(opener) == "xdg-open" else [opener, "open", path]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def kill_proc(proc):
    """Stop a child and everything it spawned (yt-dlp starts ffmpeg itself)."""
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass


# ---------------------------------------------------------------------------
#  data model
# ---------------------------------------------------------------------------

class Cancelled(Exception):
    pass


class BackendError(Exception):
    pass


class Job:
    _ids = itertools.count(1)

    def __init__(self, url, folder, fmt, name=""):
        self.id = next(Job._ids)
        self.url = url
        self.folder = folder
        self.fmt = fmt                  # one of FORMATS
        self.name = name                # optional file name, without extension
        self.title = ""
        self.reset()

    def reset(self):
        self.state = "queued"           # queued fetching downloading converting done failed cancelled
        self.dl = 0.0                   # download progress 0..1
        self.cv = 0.0                   # conversion progress 0..1
        self.speed = ""
        self.eta = ""
        self.note = ""
        self.out = ""
        self.error = ""
        self.cancelled = False
        self.proc = None
        self.finished = 0.0

    @property
    def label(self):
        return self.name or self.title or self.url


# ---------------------------------------------------------------------------
#  backends
# ---------------------------------------------------------------------------

class YtDlp:
    """Talks to the real yt-dlp and ffmpeg."""

    def __init__(self):
        self.ytdlp = shutil.which("yt-dlp")
        self.ffmpeg = shutil.which("ffmpeg")
        self.ffprobe = shutil.which("ffprobe") or "ffprobe"
        missing = [n for n, p in (("yt-dlp", self.ytdlp), ("ffmpeg", self.ffmpeg)) if not p]
        if missing:
            raise BackendError(
                "%s not found.\n  sudo apt install ffmpeg pipx nodejs && pipx install yt-dlp\n"
                "or try --demo to preview the interface." % " and ".join(missing))

    @staticmethod
    def failure(text, default):
        last = ""
        for line in strip_ansi(text).splitlines():
            if line.strip().startswith("ERROR"):
                last = line.strip()
        if not last:
            return default
        last = re.sub(r"^ERROR:\s*", "", last)
        last = re.sub(r"^\[[\w:.-]+\]\s*[\w-]*:?\s*", "", last) or last
        return last[:110]

    def version(self):
        try:
            p = subprocess.run([self.ytdlp, "--version"], capture_output=True, text=True,
                               timeout=8)
            return p.stdout.strip() or "?"
        except (subprocess.TimeoutExpired, OSError):
            return "?"

    def title(self, job):
        cmd = [self.ytdlp, "--no-playlist", "--no-warnings", "--print", "%(title)s", job.url]
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
        job.proc = p
        deadline = time.time() + INFO_TIMEOUT
        while True:
            try:
                out, err = p.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if job.cancelled:
                    kill_proc(p)
                    raise Cancelled()
                if time.time() > deadline:
                    kill_proc(p)
                    raise RuntimeError("timed out reading video info (check your connection)")
        if job.cancelled:
            raise Cancelled()
        title = (out or "").strip().splitlines()
        if p.returncode != 0 or not title:
            raise RuntimeError(self.failure(
                err, "could not read video info (bad link? try updating yt-dlp)"))
        return title[0].strip()

    def download(self, job, tmp):
        cmd = [
            self.ytdlp, "-S", "res,ext:mp4:m4a", "--recode", "mp4",
            "--no-playlist", "--newline", "--no-colors",
            "--progress-template",
            "download:PROG %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
            "-o", os.path.join(tmp, "%(title).150s.%(ext)s"),
            job.url,
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True)
        job.proc = proc
        last_error = ""
        for line in proc.stdout:
            line = strip_ansi(line).strip()
            m = re.search(r"PROG\s+([\d.]+)%\s*\|([^|]*)\|(.*)$", line)
            if m:
                job.dl = min(1.0, float(m.group(1)) / 100)
                speed, eta = m.group(2).strip(), m.group(3).strip()
                job.speed = "" if speed.lower().startswith("unknown") else speed
                job.eta = "" if eta.lower().startswith("unknown") else eta
                job.note = ""
            elif "[Merger]" in line:
                job.note = "merging video + audio…"
            elif "[VideoConvertor]" in line:
                job.note = "recoding to mp4 (yt-dlp)…"
            elif line.startswith("ERROR"):
                last_error = line
        proc.wait()
        if job.cancelled:
            return None
        if proc.returncode != 0:
            raise RuntimeError(self.failure(
                last_error, "yt-dlp failed (video unavailable? try updating yt-dlp)"))
        files = [f for f in glob.glob(os.path.join(tmp, "*"))
                 if not f.endswith((".part", ".ytdl", ".temp"))]
        if not files:
            raise RuntimeError("no file was downloaded")
        mp4s = [f for f in files if f.endswith(".mp4")]
        job.dl, job.speed, job.eta, job.note = 1.0, "", "", ""
        return max(mp4s or files, key=os.path.getsize)

    def convert(self, job, src, folder):
        _key, _label, ext, args = job.fmt
        os.makedirs(folder, exist_ok=True)
        base = job.name or os.path.splitext(os.path.basename(src))[0]
        base = re.sub(r'[\\/:*?"<>|]', "_", base)
        out = os.path.join(folder, "%s.%s" % (base, ext))
        n = 1
        while os.path.exists(out):                      # never overwrite
            out = os.path.join(folder, "%s (%d).%s" % (base, n, ext))
            n += 1
        duration = 0.0
        try:
            r = subprocess.run([self.ffprobe, "-v", "error", "-show_entries", "format=duration",
                                "-of", "default=nw=1:nk=1", src],
                               capture_output=True, text=True, timeout=20)
            duration = float(r.stdout.strip())
        except (ValueError, OSError, subprocess.TimeoutExpired):
            pass
        cmd = [self.ffmpeg, "-y", "-nostdin", "-loglevel", "error", "-i", src, *args,
               "-progress", "pipe:1", "-nostats", out]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1,
                                start_new_session=True)
        job.proc = proc
        last_error = ""
        speed_x = 0.0
        for line in proc.stdout:
            line = line.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    secs = int(line.split("=")[1]) / 1_000_000      # both are microseconds
                except ValueError:
                    continue
                if duration > 0:
                    job.cv = min(1.0, secs / duration)
                    job.eta = fmt_eta((duration - secs) / speed_x) if speed_x > 0 else ""
            elif line.startswith("speed="):
                job.speed = line.split("=", 1)[1].strip() if line.strip() != "speed=N/A" else ""
                try:
                    speed_x = float(job.speed.rstrip("x"))
                except ValueError:
                    speed_x = 0.0
            elif line and not re.match(r"^\w+=\S*$", line):
                last_error = line
        proc.wait()
        if job.cancelled:
            if os.path.exists(out):
                os.remove(out)
            return None
        if proc.returncode != 0:
            if os.path.exists(out):
                os.remove(out)
            raise RuntimeError("ffmpeg conversion failed" + (": " + last_error[:80] if last_error else ""))
        job.cv = 1.0
        return out


class Demo:
    """Fake downloads, for previewing the UI."""

    TITLES = [
        "Lofi hip hop radio - beats to relax/study to",
        "How a CPU actually works (visual explanation)",
        "I built a keyboard from scratch in a weekend",
        "The most satisfying tiling window manager setup",
        "Why does the Linux kernel have so many filesystems?",
    ]

    def version(self):
        return "demo"

    def title(self, job):
        self._sleep(job, 0.9)
        if "fail" in job.url:
            raise RuntimeError("Video unavailable. This video has been removed by the uploader")
        return random.choice(self.TITLES)

    def _sleep(self, job, secs):
        end = time.time() + secs
        while time.time() < end:
            if job.cancelled:
                raise Cancelled()
            time.sleep(0.05)

    def download(self, job, tmp):
        total, t0 = random.uniform(5, 9), time.time()
        while True:
            if job.cancelled:
                return None
            f = (time.time() - t0) / total
            job.dl = min(1.0, f)
            job.speed = "%.2fMiB/s" % random.uniform(3.5, 9.5)
            job.eta = fmt_eta(total - (time.time() - t0))
            if f >= 1:
                break
            time.sleep(0.1)
        job.speed = job.eta = ""
        return os.path.join(tmp, "demo.mp4")

    def convert(self, job, src, folder):
        total, t0 = random.uniform(4, 7), time.time()
        while True:
            if job.cancelled:
                return None
            f = (time.time() - t0) / total
            job.cv = min(1.0, f)
            job.speed = "%.1fx" % random.uniform(2.0, 3.5)
            job.eta = fmt_eta(total - (time.time() - t0))
            if f >= 1:
                break
            time.sleep(0.1)
        return os.path.join(folder, "%s.%s" % (job.name or job.title, job.fmt[2]))


# ---------------------------------------------------------------------------
#  the UI
# ---------------------------------------------------------------------------

class UI:
    def __init__(self, scr, backend, demo, folder, fmt_idx, once=False):
        self.scr = scr
        self.be = backend
        self.demo = demo
        self.once = once
        self.folder = folder
        self.fmt_idx = fmt_idx
        self.lock = threading.Lock()
        self.jobs = []
        self.pending = queue.Queue()
        self.tmpdirs = set()
        self.ytver = ""
        self.sel = None              # id of the selected job
        self.sel_idx = 0
        self.top = 0
        self.asking = ""             # question waiting for y/n, shown above everything
        self.msg = ("", "dim")
        self.msg_time = 0
        self.stop = threading.Event()
        self.styles = {}
        self.frame = 0
        self.init_colors()
        threading.Thread(target=self.get_version, daemon=True).start()
        self.workers = [threading.Thread(target=self.worker, daemon=True)
                        for _ in range(max(1, PARALLEL_JOBS))]
        for t in self.workers:
            t.start()

    @property
    def fmt(self):
        return FORMATS[self.fmt_idx]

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

    def get_version(self):
        self.ytver = self.be.version()

    def say(self, text, kind="dim"):
        self.msg = (text, kind)
        self.msg_time = time.time()

    def worker(self):
        while not self.stop.is_set():
            try:
                job = self.pending.get(timeout=0.3)
            except queue.Empty:
                continue
            with self.lock:
                if job.state != "queued" or job.cancelled:
                    continue                      # cancelled / retried while waiting
                job.state = "fetching"
            self.run_job(job)

    def run_job(self, job):
        tmp = tempfile.mkdtemp(prefix="yttui_")
        self.tmpdirs.add(tmp)
        try:
            if not job.title:
                job.title = self.be.title(job)
            if job.cancelled:
                raise Cancelled()
            job.state = "downloading"
            src = self.be.download(job, tmp)
            if job.cancelled or not src:
                raise Cancelled()
            job.state, job.speed, job.eta, job.note = "converting", "", "", ""
            out = self.be.convert(job, src, job.folder)
            if job.cancelled or not out:
                raise Cancelled()
            job.out = out
            job.dl = job.cv = 1.0
            job.state = "done"
            self.say("saved: %s" % os.path.basename(out), "green")
        except Cancelled:
            job.state = "cancelled"
            self.say("cancelled: %s" % job.label, "amber")
        except Exception as e:                           # keep the UI alive
            job.state = "failed"
            job.error = str(e)
            self.say("failed: %s" % job.error, "red")
        finally:
            job.proc = None
            job.speed = job.eta = job.note = ""
            job.finished = time.time()
            shutil.rmtree(tmp, ignore_errors=True)
            self.tmpdirs.discard(tmp)

    # ----- model -----------------------------------------------------------------

    def groups(self):
        with self.lock:
            jobs = list(self.jobs)
        active = [j for j in jobs if j.state in ACTIVE_STATES]
        waiting = [j for j in jobs if j.state == "queued"]
        done = [j for j in jobs if j.state in FINISHED_STATES]
        done.sort(key=lambda j: -j.finished)
        return active, waiting, done

    def flat(self):
        a, q, d = self.groups()
        return a + q + d

    def running(self):
        with self.lock:
            return sum(1 for j in self.jobs if j.state in ACTIVE_STATES or j.state == "queued")

    def current(self):
        flat = self.flat()
        if not flat:
            return None
        for i, j in enumerate(flat):
            if j.id == self.sel:
                self.sel_idx = i
                return j
        self.sel_idx = max(0, min(self.sel_idx, len(flat) - 1))
        self.sel = flat[self.sel_idx].id
        return flat[self.sel_idx]

    def move(self, delta):
        flat = self.flat()
        if not flat:
            return
        self.current()
        i = max(0, min(self.sel_idx + delta, len(flat) - 1))
        self.sel = flat[i].id
        self.sel_idx = i

    # ----- drawing ---------------------------------------------------------------

    def bar(self, frac, width=10, style="blue"):
        frac = max(0.0, min(1.0, frac))
        filled = int(round(frac * width))
        return [("▰" * filled, style), ("▱" * (width - filled), "faint")]

    def state_icon(self, j, spin):
        if j.state == "fetching":
            return spin, "blue"
        return {
            "queued": (glyph("queued"), "dim"),
            "downloading": (glyph("download"), "blue"),
            "converting": (glyph("convert"), "amber"),
            "done": (glyph("done"), "green"),
            "failed": (glyph("failed"), "red"),
            "cancelled": (glyph("cancelled"), "faint"),
        }[j.state]

    def job_row(self, j, width, selected, spin):
        suf = "+" if selected else ""
        segs = [("▌" if selected else " ", ("blue" + suf) if selected else "none")]
        icon, istyle = self.state_icon(j, spin)
        segs.append((" %s  " % icon, istyle + suf))
        right = []
        if j.state in ("downloading", "converting"):
            frac = j.dl if j.state == "downloading" else j.cv
            if width >= 56:
                right.append(("download " if j.state == "downloading" else "convert  ", "dim"))
            right += self.bar(frac, 10, "blue" if j.state == "downloading" else "amber")
            right.append((" %3d%%" % int(frac * 100), "text"))
            right.append((" ", "none"))
        elif j.state == "fetching":
            right.append(("reading info ", "dim"))
        elif j.state == "queued":
            right.append(("waiting ", "faint"))
        elif j.state == "done":
            right.append(("%s " % j.fmt[2].upper(), "green"))
        elif j.state == "failed":
            right.append(("failed ", "red"))
        else:
            right.append(("cancelled ", "faint"))
        rw = sum(swidth(t) for t, _ in right)
        left_w = sum(swidth(t) for t, _ in segs)
        name_w = max(width - left_w - rw - 2, 6)
        name = fit(j.label, name_w)
        name_style = "bold" if j.state in ACTIVE_STATES else "text" if j.state != "cancelled" else "dim"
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
        x0 = 2
        inner = w - 2 * x0
        spin = SPINNER[self.frame % len(SPINNER)]
        active, waiting, done = self.groups()

        # ---- header ---------------------------------------------------
        title = (glyph("youtube") + "  " if USE_ICONS else "") + "YouTube"
        self.put(1, x0, title, "title")
        x = w - x0
        pill = " %s " % self.fmt[0].upper()
        x -= swidth(pill)
        self.put(1, x, pill, "pill_busy")
        if active:
            busy = " %s %d ACTIVE " % (spin, len(active))
            x -= swidth(busy) + 1
            self.put(1, x, busy, "pill_scan")
        sub = "%s  ·  yt-dlp %s  ·  %d queued  ·  %d finished" % (
            short_path(self.folder), self.ytver or "…", len(waiting), len(done))
        self.put(2, x0, fit(sub, inner), "dim", maxx=w - x0)
        self.put(3, x0, "─" * inner, "rule")

        # ---- layout ------------------------------------------------------
        detail_h = 7 if h >= 26 else 0
        list_top = 4
        list_h = h - list_top - 2 - detail_h
        self.draw_list(x0, list_top, inner, list_h, (active, waiting, done), spin)

        # ---- details -----------------------------------------------------
        if detail_h:
            self.draw_details(x0, h - 2 - detail_h, inner, detail_h)

        # ---- toast + footer -------------------------------------------------
        text, kind = self.msg
        if self.asking:
            self.put(h - 2, x0, "? " + self.asking, "amber", maxx=w - x0)
        elif text and time.time() - self.msg_time < CLEAR_MESSAGE_AFTER:
            self.put(h - 2, x0, text, kind, maxx=w - x0)
        try:
            self.scr.addstr(h - 1, 0, " " * (w - 1), self.styles["foot"])
        except curses.error:
            pass
        x = 1
        for key, label in (("a", "add"), ("v", "paste"), ("f", "format"), ("o", "folder"),
                           ("x", "cancel"), ("r", "retry"), ("c", "clear"),
                           ("Enter", "open"), ("q", "quit")):
            if x + len(key) + len(label) + 4 > w - 1:
                break
            x = self.put(h - 1, x, " %s " % key, "foot_k")
            x = self.put(h - 1, x, label + " ", "foot")
        self.scr.refresh()

    def draw_list(self, x0, top, inner, height, grouped, spin):
        active, waiting, done = grouped
        cur = self.current()
        lines = []   # ("hdr", title, count, style) | ("job", j) | ("gap",)
        for title, items, style in (("DOWNLOADING", active, "sect_c"),
                                    ("QUEUED", waiting, "sect_n"),
                                    ("FINISHED", done, "sect_p")):
            if not items:
                continue
            if lines:
                lines.append(("gap",))
            lines.append(("hdr", title, len(items), style))
            lines += [("job", j) for j in items]
        if not lines:
            self.put(top + 1, x0, "No downloads yet.", "dim")
            self.put(top + 2, x0, "Press a to paste a link, or v to take it from the clipboard.",
                     "faint", maxx=x0 + inner)
            return
        sel_line = next((i for i, l in enumerate(lines)
                         if l[0] == "job" and cur and l[1].id == cur.id), 0)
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
            elif l[0] == "job":
                selected = bool(cur and l[1].id == cur.id)
                x = x0
                if selected:
                    self.put(y, x0, " " * inner, "none+")
                for text, style in self.job_row(l[1], inner, selected, spin):
                    x = self.put(y, x, text, style, maxx=x0 + inner)

    def draw_details(self, x0, top, inner, height):
        self.put(top, x0, "─" * inner, "rule")
        j = self.current()
        if not j:
            return
        end = x0 + inner
        icon = glyph("film") + "  " if USE_ICONS else ""
        self.put(top + 1, x0, icon + j.label, "bold", maxx=end - 26)
        self.put(top + 1, end - 24, j.fmt[1], "dim", maxx=end)
        x = self.put(top + 2, x0, "link     ", "dim")
        self.put(top + 2, x, j.url, "text", maxx=end)

        def progress_row(y, label, frac, style, extra, state_on):
            x = self.put(y, x0, label, "dim")
            if state_on or frac > 0:
                for t, s in self.bar(frac, 20, style):
                    x = self.put(y, x, t, s, maxx=end)
                x = self.put(y, x, " %3d%%" % int(frac * 100), "text", maxx=end)
                self.put(y, x + 2, extra, "dim", maxx=end)
            else:
                self.put(y, x, "—", "faint")

        dl_extra = " ".join(p for p in (j.speed if j.state == "downloading" else "",
                                        ("eta " + j.eta) if j.eta and j.state == "downloading" else "",
                                        j.note) if p)
        cv_extra = " ".join(p for p in (j.speed if j.state == "converting" else "",
                                        ("eta " + j.eta) if j.eta and j.state == "converting" else "") if p)
        progress_row(top + 3, "download ", j.dl, "blue", dl_extra, j.state in ("downloading", "converting", "done"))
        progress_row(top + 4, "convert  ", j.cv, "amber", cv_extra, j.state in ("converting", "done"))
        if j.state == "failed":
            x = self.put(top + 5, x0, "error    ", "dim")
            self.put(top + 5, x, j.error, "red", maxx=end)
        elif j.state == "done":
            x = self.put(top + 5, x0, "saved    ", "dim")
            self.put(top + 5, x, short_path(j.out), "green", maxx=end)
        else:
            x = self.put(top + 5, x0, "save to  ", "dim")
            self.put(top + 5, x, short_path(j.folder), "text", maxx=end)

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
                avail = max(w - x - 3, 4)
                off = 0
                while swidth("".join(buf[off:pos])) > avail - 1:     # scroll long links
                    off += 1
                shown = clip("".join(buf[off:]), avail)
                self.put(h - 1, x + 1, shown, "none")
                try:
                    self.scr.move(h - 1, min(x + 1 + swidth("".join(buf[off:pos])), w - 1))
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
                elif k == curses.KEY_DC:
                    if pos < len(buf):
                        del buf[pos]
                elif k == curses.KEY_LEFT:
                    pos = max(0, pos - 1)
                elif k == curses.KEY_RIGHT:
                    pos = min(len(buf), pos + 1)
                elif k in (curses.KEY_HOME, "\x01"):
                    pos = 0
                elif k in (curses.KEY_END, "\x05"):
                    pos = len(buf)
                elif k == "\x15":                                      # ^U
                    del buf[:pos]
                    pos = 0
                elif k == "\x17":                                      # ^W
                    s = pos
                    while s > 0 and buf[s - 1] == " ":
                        s -= 1
                    while s > 0 and buf[s - 1] != " ":
                        s -= 1
                    del buf[s:pos]
                    pos = s
                elif isinstance(k, str) and k.isprintable():
                    buf.insert(pos, k)
                    pos += 1
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    # ----- actions ---------------------------------------------------------------

    def add_links(self, text, name=""):
        name = re.sub(r'[\\/:*?"<>|]', "_", name.strip())
        added = bad = 0
        links = text.split()
        for link in links:
            if link.startswith(("www.", "youtu")):
                link = "https://" + link
            if not re.match(r"^https?://\S+$", link):
                bad += 1
                continue
            job = Job(link, self.folder, self.fmt, name if len(links) == 1 else "")
            with self.lock:
                self.jobs.append(job)
            self.pending.put(job)
            self.sel = job.id
            added += 1
        if added:
            self.say("queued %d download%s as %s" % (added, "" if added == 1 else "s",
                                                     self.fmt[0].upper()), "green")
        if bad:
            self.say("%d item%s did not look like a link" % (bad, "" if bad == 1 else "s"), "amber")
        elif not links:
            self.say("nothing to add", "dim")

    def do_add(self, ask_name=False):
        text = self.prompt("link")
        if not text or not text.strip():
            return
        name = ""
        if ask_name and len(text.split()) == 1:
            name = self.prompt("file name (optional)") or ""
        self.add_links(text, name)

    def do_paste(self):
        text = clipboard_text()
        if not text:
            self.say("clipboard is empty (needs wl-paste, xclip or xsel)", "amber")
            return
        self.add_links(text)

    def do_format(self, step):
        self.fmt_idx = (self.fmt_idx + step) % len(FORMATS)
        self.say("new downloads will be saved as %s" % self.fmt[1], "blue")

    def do_folder(self):
        text = self.prompt("save to", short_path(self.folder))
        if not text or not text.strip():
            return
        path = os.path.abspath(os.path.expandvars(os.path.expanduser(text.strip())))
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            self.say("cannot use that folder: %s" % e.strerror, "red")
            return
        self.folder = path
        self.say("new downloads go to %s" % short_path(path), "green")

    def do_cancel(self, j):
        if j.state in FINISHED_STATES:
            with self.lock:
                if j in self.jobs:
                    self.jobs.remove(j)
            return
        if j.state in ACTIVE_STATES and not self.confirm("Cancel %s?" % fit(j.label, 40)):
            return
        j.cancelled = True
        if j.state == "queued":
            j.state, j.finished = "cancelled", time.time()
        else:
            kill_proc(j.proc)

    def do_retry(self, j):
        if j.state not in ("failed", "cancelled"):
            self.say("only failed or cancelled downloads can be retried", "amber")
            return
        j.reset()
        self.pending.put(j)
        self.say("retrying %s" % fit(j.label, 50), "blue")

    def do_clear(self):
        with self.lock:
            before = len(self.jobs)
            self.jobs = [j for j in self.jobs if j.state not in FINISHED_STATES]
            n = before - len(self.jobs)
        self.say("cleared %d entr%s" % (n, "y" if n == 1 else "ies") if n else "nothing to clear")

    def do_open(self, j):
        if j.state == "done":
            if self.demo:
                self.say("demo: would open %s" % short_path(os.path.dirname(j.out)), "dim")
            elif not open_folder(os.path.dirname(j.out)):
                self.say("no xdg-open or gio found", "amber")
        elif j.state == "failed":
            self.say("failed: %s" % j.error, "red")

    def quit_ok(self):
        n = self.running()
        return not n or self.confirm("%d download%s unfinished. Quit and cancel?" %
                                     (n, "" if n == 1 else "s"))

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(120)
        while True:
            self.draw()
            if self.once and self.jobs and not self.running():
                return
            k = self.getkey(wait=False)
            if k is None:
                continue
            j = self.current()
            if k in ("q", "Q", "\x03", "\x1b"):
                if self.quit_ok():
                    return
            elif k in ("j", curses.KEY_DOWN):
                self.move(1)
            elif k in ("k", curses.KEY_UP):
                self.move(-1)
            elif k in ("g", curses.KEY_HOME):
                self.move(-999)
            elif k in ("G", curses.KEY_END):
                self.move(999)
            elif k == "a":
                self.do_add()
            elif k == "A":
                self.do_add(ask_name=True)
            elif k == "v":
                self.do_paste()
            elif k == "f":
                self.do_format(1)
            elif k == "F":
                self.do_format(-1)
            elif k == "o":
                self.do_folder()
            elif k in ("x", curses.KEY_DC) and j:
                self.do_cancel(j)
            elif k == "r" and j:
                self.do_retry(j)
            elif k == "c":
                self.do_clear()
            elif k in ("\n", "\r", curses.KEY_ENTER, "l", curses.KEY_RIGHT) and j:
                self.do_open(j)

    def shutdown(self):
        self.stop.set()
        with self.lock:
            jobs = list(self.jobs)
        for j in jobs:
            j.cancelled = True
            kill_proc(j.proc)
        for t in self.workers:
            t.join(timeout=2)
        for tmp in list(self.tmpdirs):
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------

def main():
    global USE_ICONS
    ap = argparse.ArgumentParser(description="pretty YouTube downloader + converter (TUI)")
    ap.add_argument("urls", nargs="*", help="links to queue right away")
    ap.add_argument("--format", choices=[f[0] for f in FORMATS], default="mp4",
                    help="output format for new downloads")
    ap.add_argument("--out", metavar="DIR", help="output folder")
    ap.add_argument("--demo", action="store_true", help="fake downloads")
    ap.add_argument("--once", action="store_true", help="quit when everything is finished")
    ap.add_argument("--no-icons", action="store_true", help="no Nerd Font icons")
    args = ap.parse_args()
    if args.no_icons:
        USE_ICONS = False
    try:
        backend = Demo() if args.demo else YtDlp()
    except BackendError as e:
        sys.exit(str(e))
    folder = os.path.abspath(os.path.expanduser(args.out)) if args.out else default_folder()
    if not args.demo:
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError as e:
            sys.exit("cannot use output folder %s: %s" % (folder, e.strerror))
    fmt_idx = [f[0] for f in FORMATS].index(args.format)
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    holder = {}

    def run(scr):
        ui = UI(scr, backend, args.demo, folder, fmt_idx, args.once)
        holder["ui"] = ui
        if args.demo:
            ui.add_links("https://youtu.be/demo1 https://youtu.be/demo2 "
                         "https://youtu.be/demo3-fail")
        if args.urls:
            ui.add_links(" ".join(args.urls))
        ui.run()
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass
    finally:
        if "ui" in holder:
            holder["ui"].shutdown()
    ui = holder.get("ui")
    if ui and args.once:                       # leave a trace in the shell when used in scripts
        for j in ui.jobs:
            print(("saved   " + j.out) if j.state == "done" else
                  "%-8s%s  %s" % (j.state, j.url, j.error))
        sys.exit(0 if all(j.state == "done" for j in ui.jobs) else 1)


if __name__ == "__main__":
    main()
