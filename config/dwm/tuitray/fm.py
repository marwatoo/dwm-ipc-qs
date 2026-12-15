#!/usr/bin/env python3
"""
fm.py - a small ranger-style terminal file manager (curses, stdlib only).

Three columns (parent | current | preview), vim keys, Nerd Font icons,
multi-select, copy / cut / paste, rename, trash, filter, bookmarks.
Made to run inside `st` as a dwm scratchpad:

    static const char *scratchpad4cmd[] = { "st", "-t", scratchpad4name,
        "-c", scratchpad4name, "-g", "120x34",
        "-e", "python3", "/home/YOU/.config/dwm/fm.py", NULL };

Usage: fm.py [DIR] [--no-icons] [--choosedir FILE]
Press ? inside for the key list.
"""

import argparse
import curses
import locale
import os
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import time
import unicodedata

# ---------------------------------------------------------------------------
#  SETTINGS - tweak these
# ---------------------------------------------------------------------------

USE_ICONS = True            # Nerd Font icons (override with --no-icons)
SHOW_HIDDEN = False         # start with dotfiles hidden
START_SORT = "name"         # name | size | mtime | ext
PREVIEW_BYTES = 24000       # how much of a text file to read for the preview
EDITOR_FALLBACKS = ["nvim", "vim", "nano", "micro", "vi"]

# `g` + key jumps (like ranger's gh, gd ...)
BOOKMARKS = {
    "h": "~",
    "d": "~/Downloads",
    "D": "~/Documents",
    "c": "~/.config",
    "p": "~/Pictures",
    "v": "~/Videos",
    "m": "~/Music",
    "r": "/",
    "t": "/tmp",
    "e": "/etc",
    "u": "/usr",
    "n": "/mnt",
}

TEXT_EXT = {
    "txt", "md", "markdown", "rst", "py", "sh", "bash", "zsh", "fish", "c", "h",
    "cpp", "hpp", "cc", "rs", "go", "js", "ts", "jsx", "tsx", "json", "yaml",
    "yml", "toml", "ini", "cfg", "conf", "lua", "vim", "css", "html", "xml",
    "csv", "log", "diff", "patch", "mk", "service", "desktop", "tex", "sql",
    "java", "kt", "rb", "php", "pl", "el", "org", "nix", "make", "env",
}

ICONS = {
    "dir": "", "dir_open": "", "file": "", "text": "",
    "link": "", "exe": "", "image": "", "video": "",
    "audio": "", "archive": "", "pdf": "", "code": "",
    "python": "", "markdown": "", "json": "", "git": "",
    "config": "", "lock": "",
}
EXT_ICON = {
    "png": "image", "jpg": "image", "jpeg": "image", "gif": "image",
    "webp": "image", "svg": "image", "bmp": "image", "ico": "image",
    "mp4": "video", "mkv": "video", "webm": "video", "avi": "video", "mov": "video",
    "mp3": "audio", "flac": "audio", "ogg": "audio", "wav": "audio", "m4a": "audio",
    "zip": "archive", "tar": "archive", "gz": "archive", "xz": "archive",
    "bz2": "archive", "7z": "archive", "rar": "archive", "zst": "archive",
    "pdf": "pdf", "py": "python", "md": "markdown", "json": "json",
    "c": "code", "h": "code", "cpp": "code", "rs": "code", "go": "code",
    "js": "code", "ts": "code", "lua": "code", "sh": "exe", "bash": "exe",
    "html": "code", "css": "code", "java": "code", "rb": "code",
    "txt": "text", "log": "text", "conf": "config", "toml": "config",
    "ini": "config", "yaml": "config", "yml": "config",
}

# name -> (fg256, bg256, bold, fg8, bg8)
STYLES = {
    "none":    (-1, -1, False, -1, -1),
    "header":  (116, -1, True, 6, -1),
    "path":    (221, -1, True, 3, -1),
    "dim":     (244, -1, False, 7, -1),
    "dir":     (110, -1, True, 4, -1),
    "file":    (252, -1, False, 7, -1),
    "link":    (116, -1, False, 6, -1),
    "exe":     (114, -1, True, 2, -1),
    "broken":  (203, -1, False, 1, -1),
    "size":    (244, -1, False, 7, -1),
    "sel":     (175, -1, True, 5, -1),
    "copy":    (114, -1, True, 2, -1),
    "cut":     (203, -1, True, 1, -1),
    "sep":     (238, -1, False, 7, -1),
    "status":  (250, 236, False, 7, 0),
    "stat_hi": (116, 236, True, 6, 0),
    "msg":     (221, -1, False, 3, -1),
    "err":     (203, -1, True, 1, -1),
    "prompt":  (16, 221, True, 0, 3),
    "help":    (252, 235, False, 7, 0),
    "help_k":  (16, 108, True, 0, 2),
}

HELP = [
    ("Move", ""),
    ("j k / ↓ ↑", "down / up"),
    ("h / ←", "parent directory"),
    ("l / → / Enter", "open file or enter directory"),
    ("gg  G", "top / bottom"),
    ("Ctrl-d  Ctrl-u", "half page down / up"),
    ("g + key", "bookmark (gh home, gd Downloads, gc ~/.config, gr /, ...)"),
    ("-", "previous directory"),
    ("Files", ""),
    ("Space", "select + move down      v select all      u clear"),
    ("y  x  p", "copy / cut / paste"),
    ("d  D", "trash / delete permanently"),
    ("r", "rename            a new file      A new directory"),
    ("e  O", "edit with $EDITOR / open with xdg-open"),
    ("Y", "copy path to the clipboard"),
    ("!", "run a shell command (%f = current file, %s = selection)"),
    ("S", "open a shell here"),
    ("View", ""),
    (".", "toggle hidden files"),
    ("s", "cycle sort: name > size > mtime > ext      R reverse"),
    ("/", "filter (Enter keeps, Esc clears)"),
    ("Esc", "clear filter / selection"),
    ("q", "quit"),
]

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


def fit(name, width):
    """Shorten a name to `width` cells, keeping the extension visible."""
    if width <= 0:
        return ""
    if swidth(name) <= width:
        return name
    base, ext = os.path.splitext(name)
    if ext and 0 < len(ext) <= 8 and width > swidth(ext) + 2:
        return clip(base, width - swidth(ext) - 1) + "…" + ext
    return clip(name, width - 1) + "…"


def human(n):
    n = float(n)
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return ("%d%s" % (n, unit)) if unit == "B" else ("%.1f%s" % (n, unit))
        n /= 1024.0


def printable(line):
    return "".join(c if (c.isprintable() or c == " ") else "·" for c in line.expandtabs(4))


# ---------------------------------------------------------------------------
#  filesystem model
# ---------------------------------------------------------------------------

class Entry:
    __slots__ = ("name", "path", "is_dir", "is_link", "broken", "size",
                 "mtime", "mode", "is_exe")

    def __init__(self, de):
        self.name = de.name
        self.path = de.path
        try:
            st = de.stat(follow_symlinks=False)
        except OSError:
            st = None
        self.is_link = de.is_symlink()
        try:
            self.is_dir = de.is_dir()
        except OSError:
            self.is_dir = False
        self.broken = self.is_link and not os.path.exists(de.path)
        self.size = st.st_size if st else 0
        self.mtime = st.st_mtime if st else 0
        self.mode = st.st_mode if st else 0
        self.is_exe = bool(self.mode & 0o111) and not self.is_dir


def list_dir(path, hidden, sort="name", reverse=False):
    with os.scandir(path) as it:
        items = [Entry(de) for de in it if hidden or not de.name.startswith(".")]
    keyf = {
        "name": lambda e: e.name.casefold(),
        "size": lambda e: e.size,
        "mtime": lambda e: -e.mtime,
        "ext": lambda e: (os.path.splitext(e.name)[1].casefold(), e.name.casefold()),
    }[sort]
    items.sort(key=keyf, reverse=reverse)
    items.sort(key=lambda e: not e.is_dir)   # directories first, stable
    return items


def unique_dest(directory, name):
    dest = os.path.join(directory, name)
    if not os.path.lexists(dest):
        return dest
    base, ext = os.path.splitext(name)
    i = 1
    while True:
        cand = os.path.join(directory, "%s (%d)%s" % (base, i, ext))
        if not os.path.lexists(cand):
            return cand
        i += 1


def looks_text(path):
    ext = os.path.splitext(path)[1][1:].lower()
    if ext in TEXT_EXT:
        return True
    try:
        with open(path, "rb") as f:
            chunk = f.read(2048)
    except OSError:
        return False
    if not chunk:
        return True
    if b"\0" in chunk:
        return False
    try:
        chunk.decode("utf-8")
    except UnicodeDecodeError as e:
        return e.start > len(chunk) - 4     # cut in the middle of a character
    return True


def icon_for(e, open_=False):
    if not USE_ICONS:
        return ""
    if e.is_dir:
        return ICONS["dir_open" if open_ else "dir"] + " "
    if e.broken:
        return ICONS["lock"] + " "
    if e.is_link:
        return ICONS["link"] + " "
    name = e.name.lower()
    if name in (".gitignore", ".gitconfig", ".gitmodules"):
        return ICONS["git"] + " "
    ext = os.path.splitext(name)[1][1:]
    key = EXT_ICON.get(ext)
    if key:
        return ICONS[key] + " "
    if e.is_exe:
        return ICONS["exe"] + " "
    return ICONS["file"] + " "


def style_for(e):
    if e.broken:
        return "broken"
    if e.is_dir:
        return "dir"
    if e.is_link:
        return "link"
    if e.is_exe:
        return "exe"
    return "file"


def find_editor():
    for var in ("VISUAL", "EDITOR"):
        v = os.environ.get(var)
        if v:
            return shlex.split(v)
    for name in EDITOR_FALLBACKS:
        if shutil.which(name):
            return [name]
    return ["vi"]


# ---------------------------------------------------------------------------
#  the file manager
# ---------------------------------------------------------------------------

class FM:
    def __init__(self, scr, start, choosedir):
        self.scr = scr
        self.choosedir = choosedir
        self.cwd = os.path.abspath(start)
        self.prev = self.cwd
        self.hidden = SHOW_HIDDEN
        self.sort = START_SORT
        self.reverse = False
        self.filt = ""
        self.all = []
        self.view = []
        self.parent_items = []
        self.cur = 0
        self.top = 0
        self.ptop = 0
        self.cursors = {}
        self.sel = set()
        self.clip = ("copy", [])
        self.msg = ("", "msg")
        self.pending_g = False
        self.preview_cache = {}
        self.styles = {}
        self.init_colors()
        self.load()

    # ----- colours / drawing primitives ---------------------------------

    def init_colors(self):
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        rich = curses.COLORS >= 256
        for i, (name, st) in enumerate(STYLES.items(), start=1):
            fg, bg = (st[0], st[1]) if rich else (st[3], st[4])
            try:
                curses.init_pair(i, fg, bg)
            except curses.error:
                curses.init_pair(i, -1, -1)
            attr = curses.color_pair(i)
            if st[2]:
                attr |= curses.A_BOLD
            self.styles[name] = attr

    def put(self, y, x, text, style="none", extra=0, maxx=None):
        h, w = self.scr.getmaxyx()
        limit = min(maxx if maxx is not None else w, w)
        if y < 0 or y >= h or x >= limit:
            return x
        text = clip(text, limit - x)
        try:
            self.scr.addstr(y, x, text, self.styles.get(style, 0) | extra)
        except curses.error:
            pass
        return x + swidth(text)

    def getkey(self):
        """Read a key; Ctrl-C comes back as "\x03" instead of raising."""
        while True:
            try:
                return self.scr.get_wch()
            except KeyboardInterrupt:
                return "\x03"
            except curses.error:        # "no input": read was interrupted, retry
                time.sleep(0.02)

    def say(self, text, kind="msg"):
        self.msg = (text, kind)

    # ----- loading -------------------------------------------------------

    def load(self, keep=None):
        try:
            self.all = list_dir(self.cwd, self.hidden, self.sort, self.reverse)
        except OSError as e:
            self.all = []
            self.say("cannot read %s: %s" % (self.cwd, e.strerror), "err")
        self.apply_filter()
        want = keep or self.cursors.get(self.cwd)
        self.cur = 0
        if want:
            for i, e in enumerate(self.view):
                if e.name == want:
                    self.cur = i
                    break
        self.top = 0
        parent = os.path.dirname(self.cwd)
        try:
            self.parent_items = list_dir(parent, self.hidden, self.sort, self.reverse) \
                if parent != self.cwd else []
        except OSError:
            self.parent_items = []
        self.sel &= {e.path for e in self.all}
        self.preview_cache.clear()

    def apply_filter(self):
        q = self.filt.casefold()
        self.view = [e for e in self.all if q in e.name.casefold()] if q else list(self.all)
        self.cur = max(0, min(self.cur, len(self.view) - 1))

    def current(self):
        return self.view[self.cur] if self.view else None

    def chdir(self, path, keep=None):
        path = os.path.abspath(path)
        if not os.path.isdir(path):
            self.say("not a directory: %s" % path, "err")
            return
        if not os.access(path, os.R_OK | os.X_OK):
            self.say("permission denied: %s" % path, "err")
            return
        cur = self.current()
        if cur:
            self.cursors[self.cwd] = cur.name
        if path != self.cwd:
            self.prev = self.cwd
        self.cwd = path
        self.filt = ""
        self.load(keep)

    def targets(self):
        if self.sel:
            return sorted(self.sel)
        c = self.current()
        return [c.path] if c else []

    # ----- preview -------------------------------------------------------

    def preview_lines(self, e, height):
        key = (e.path, e.mtime)
        if key in self.preview_cache:
            return self.preview_cache[key]
        lines = []
        try:
            if e.is_dir:
                items = list_dir(e.path, self.hidden)
                if not items:
                    lines = [("(empty)", "dim")]
                for it in items[:height]:
                    lines.append((icon_for(it) + it.name, style_for(it)))
                if len(items) > height:
                    lines.append(("… %d more" % (len(items) - height), "dim"))
            elif looks_text(e.path):
                with open(e.path, "rb") as f:
                    data = f.read(PREVIEW_BYTES)
                text = data.decode("utf-8", "replace")
                for ln in text.splitlines()[:max(height, 1) * 2]:
                    lines.append((printable(ln), "file"))
                if not lines:
                    lines = [("(empty file)", "dim")]
            else:
                lines = [("binary file", "dim"), (human(e.size), "dim")]
        except OSError as ex:
            lines = [(ex.strerror or "error", "err")]
        if e.is_link:
            try:
                lines.insert(0, ("→ " + os.readlink(e.path), "link"))
            except OSError:
                pass
        self.preview_cache[key] = lines
        return lines

    # ----- drawing -------------------------------------------------------

    def draw_list(self, x, y0, width, height, items, idx, top, current=False):
        for row in range(height):
            i = top + row
            if i >= len(items):
                break
            e = items[i]
            at_cursor = (i == idx)
            marks = ""
            mstyle = "none"
            if current:
                if e.path in self.sel:
                    marks, mstyle = "▌", "sel"
                elif e.path in self.clip[1]:
                    marks = "▌"
                    mstyle = "copy" if self.clip[0] == "copy" else "cut"
            extra = curses.A_REVERSE if at_cursor else 0
            name_style = "sel" if (current and e.path in self.sel) else style_for(e)
            icon = icon_for(e, open_=(not current and at_cursor))
            size = ""
            if current and not e.is_dir and width >= 34:
                size = human(e.size)
            avail = width - 1 - swidth(icon) - (len(size) + 1 if size else 0)
            label = fit(e.name, avail)
            pad = width - 1 - swidth(icon) - swidth(label) - (len(size) + 1 if size else 0)
            cx = x
            cx = self.put(y0 + row, cx, marks or " ", mstyle, extra)
            cx = self.put(y0 + row, cx, icon, name_style, extra)
            cx = self.put(y0 + row, cx, label, name_style, extra)
            cx = self.put(y0 + row, cx, " " * max(pad, 0), "none", extra)
            if size:
                self.put(y0 + row, cx, size.rjust(len(size) + 1), "size", extra)

    def scroll_for(self, idx, top, height, n):
        if idx < top:
            top = idx
        elif idx >= top + height:
            top = idx - height + 1
        return max(0, min(top, max(n - height, 0)))

    def draw(self):
        h, w = self.scr.getmaxyx()
        self.scr.erase()
        if h < 6 or w < 24:
            self.put(0, 0, "terminal too small")
            self.scr.refresh()
            return
        body_h = h - 3
        # header
        home = os.path.expanduser("~")
        shown = self.cwd.replace(home, "~", 1) if self.cwd.startswith(home) else self.cwd
        x = self.put(0, 1, shown, "path")
        if self.filt:
            x = self.put(0, x + 2, "/" + self.filt, "msg")
        if self.sel:
            self.put(0, x + 2, "[%d selected]" % len(self.sel), "sel")
        # columns
        if w >= 100:
            pw, cw = w // 5, w * 2 // 5
        elif w >= 64:
            pw, cw = 0, w * 11 // 20
        else:
            pw, cw = 0, w
        prw = w - pw - cw
        self.top = self.scroll_for(self.cur, self.top, body_h, len(self.view))
        x = 0
        if pw:
            pidx = next((i for i, e in enumerate(self.parent_items)
                         if e.path == self.cwd), 0)
            self.ptop = self.scroll_for(pidx, self.ptop, body_h, len(self.parent_items))
            self.draw_list(x, 1, pw - 1, body_h, self.parent_items, pidx, self.ptop)
            for r in range(body_h):
                self.put(1 + r, x + pw - 1, "│", "sep")
            x += pw
        self.draw_list(x, 1, cw - (1 if prw else 0), body_h, self.view, self.cur,
                       self.top, current=True)
        if prw:
            for r in range(body_h):
                self.put(1 + r, x + cw - 1, "│", "sep")
        x += cw
        if prw > 2:
            c = self.current()
            if c:
                for r, (text, st) in enumerate(self.preview_lines(c, body_h)[:body_h]):
                    self.put(1 + r, x + 1, text, st, maxx=w - 1)
            elif not self.view:
                self.put(1, x + 1, "(empty)", "dim")
        if not self.view:
            self.put(1, (pw or 0) + 1, "(empty)" if not self.filt else "no match", "dim")
        # status line
        bar = " " * w
        try:
            self.scr.addstr(h - 2, 0, bar[:w - 1], self.styles["status"])
        except curses.error:
            pass
        c = self.current()
        if c:
            try:
                owner = pwd.getpwuid(os.lstat(c.path).st_uid).pw_name
            except (KeyError, OSError):
                owner = "?"
            info = "%s  %s  %s  %s" % (stat.filemode(c.mode), owner, human(c.size),
                                       time.strftime("%Y-%m-%d %H:%M", time.localtime(c.mtime)))
            self.put(h - 2, 1, info, "status")
        right = "%d/%d  %s%s%s " % (self.cur + 1 if self.view else 0, len(self.view),
                                    self.sort, "↓" if self.reverse else "↑",
                                    "  hidden" if self.hidden else "")
        self.put(h - 2, max(w - 1 - swidth(right), 0), right, "stat_hi")
        # message line
        text, kind = self.msg
        self.put(h - 1, 1, text, kind)
        self.scr.refresh()

    # ----- prompts -------------------------------------------------------

    def prompt(self, label, initial=""):
        """Single-line editor on the bottom row. Returns text or None (Esc)."""
        buf = list(initial)
        pos = len(buf)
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
                lab = " %s " % label
                x = self.put(h - 1, 0, lab, "prompt")
                text = "".join(buf)
                self.put(h - 1, x + 1, text, "none")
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

    def confirm(self, question):
        self.say(question + " [y/N]", "err")
        self.draw()
        k = self.getkey()
        self.say("")
        return k in ("y", "Y")

    # ----- external programs ---------------------------------------------

    def suspend(self):
        curses.def_prog_mode()
        curses.endwin()

    def resume(self):
        curses.reset_prog_mode()
        self.scr.clear()
        self.scr.refresh()
        try:
            curses.curs_set(0)
        except curses.error:
            pass

    def run_tui(self, argv, pause=False, shell=False):
        self.suspend()
        try:
            subprocess.call(argv if not shell else argv[0], cwd=self.cwd, shell=shell)
            if pause:
                input("\n[press Enter to return]")
        except (OSError, KeyboardInterrupt, EOFError) as e:
            print(e)
        finally:
            self.resume()
        self.load(keep=(self.current().name if self.current() else None))

    def open_detached(self, path):
        opener = shutil.which("xdg-open")
        if not opener:
            self.say("xdg-open not found", "err")
            return
        try:
            subprocess.Popen([opener, path], cwd=self.cwd, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            self.say("opened %s" % os.path.basename(path))
        except OSError as e:
            self.say(str(e), "err")

    def open_entry(self, e, force=None):
        if e.is_dir and force is None:
            self.chdir(e.path)
        elif force == "gui" or (force is None and not looks_text(e.path)):
            self.open_detached(e.path)
        else:
            self.run_tui(find_editor() + [e.path])

    def copy_to_clipboard(self, text):
        for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"],
                    ["xsel", "-ib"]):
            if shutil.which(cmd[0]):
                try:
                    p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                         stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL,
                                         start_new_session=True)
                    p.stdin.write(text.encode())
                    p.stdin.close()
                    self.say("copied path: " + text)
                    return
                except OSError:
                    continue
        self.say("no clipboard tool (wl-copy/xclip/xsel); path: " + text, "err")

    # ----- file operations -----------------------------------------------

    def do_paste(self):
        mode, paths = self.clip
        if not paths:
            self.say("clipboard is empty", "err")
            return
        done, errs = 0, []
        for src in paths:
            if not os.path.lexists(src):
                errs.append("%s: missing" % os.path.basename(src))
                continue
            name = os.path.basename(src.rstrip("/"))
            if os.path.isdir(src) and (self.cwd + os.sep).startswith(src + os.sep):
                errs.append("%s: cannot paste into itself" % name)
                continue
            dest = unique_dest(self.cwd, name)
            try:
                if mode == "copy":
                    if os.path.isdir(src) and not os.path.islink(src):
                        shutil.copytree(src, dest, symlinks=True)
                    else:
                        shutil.copy2(src, dest, follow_symlinks=False)
                else:
                    shutil.move(src, dest)
                done += 1
            except (OSError, shutil.Error) as e:
                errs.append("%s: %s" % (name, getattr(e, "strerror", None) or e))
        if mode == "cut":
            self.clip = ("copy", [])
        self.sel.clear()
        self.load(keep=(self.current().name if self.current() else None))
        if errs:
            self.say("%d ok, errors: %s" % (done, "; ".join(errs[:2])), "err")
        else:
            self.say("%s %d item(s)" % ("pasted" if mode == "copy" else "moved", done))

    def trash_tool(self):
        if shutil.which("gio"):
            return ["gio", "trash"]
        if shutil.which("trash-put"):
            return ["trash-put"]
        return None

    def do_delete(self, permanent):
        paths = self.targets()
        if not paths:
            return
        n = len(paths)
        tool = None if permanent else self.trash_tool()
        label = os.path.basename(paths[0]) if n == 1 else "%d items" % n
        if tool:
            if not self.confirm("Trash %s?" % label):
                return
        else:
            extra = "" if permanent else " (no trash tool found)"
            if not self.confirm("DELETE %s permanently%s?" % (label, extra)):
                return
        errs = 0
        for p in paths:
            try:
                if tool:
                    subprocess.run(tool + [p], check=True, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
                elif os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p)
                else:
                    os.remove(p)
            except (OSError, subprocess.CalledProcessError):
                errs += 1
        self.sel.clear()
        idx = self.cur
        self.load()
        self.cur = max(0, min(idx, len(self.view) - 1))
        self.say(("%d failed" % errs) if errs else "removed %d item(s)" % n,
                 "err" if errs else "msg")

    def do_rename(self):
        c = self.current()
        if not c:
            return
        new = self.prompt("rename", c.name)
        if not new or new == c.name:
            return
        if "/" in new:
            self.say("name cannot contain /", "err")
            return
        dest = os.path.join(self.cwd, new)
        if os.path.lexists(dest):
            self.say("%s already exists" % new, "err")
            return
        try:
            os.rename(c.path, dest)
        except OSError as e:
            self.say(e.strerror or str(e), "err")
            return
        self.load(keep=new)
        self.say("renamed to %s" % new)

    def do_create(self, is_dir):
        name = self.prompt("new directory" if is_dir else "new file")
        if not name:
            return
        dest = os.path.join(self.cwd, name)
        if os.path.lexists(dest):
            self.say("%s already exists" % name, "err")
            return
        try:
            if is_dir:
                os.makedirs(dest)
            else:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                open(dest, "a").close()
        except OSError as e:
            self.say(e.strerror or str(e), "err")
            return
        self.load(keep=name.split("/")[0])
        self.say("created %s" % name)

    def do_shell(self):
        cmd = self.prompt("$")
        if not cmd:
            return
        c = self.current()
        cmd = cmd.replace("%f", shlex.quote(c.name) if c else "")
        cmd = cmd.replace("%s", " ".join(shlex.quote(os.path.basename(p))
                                         for p in self.targets()))
        self.run_tui([cmd], pause=True, shell=True)

    # ----- main loop -----------------------------------------------------

    def move(self, delta):
        if self.view:
            self.cur = max(0, min(self.cur + delta, len(self.view) - 1))

    def show_help(self):
        h, w = self.scr.getmaxyx()
        self.scr.erase()
        y = 0
        for key, desc in HELP:
            if y >= h - 1:
                break
            if not desc:
                y += 1
                self.put(y, 2, key.upper(), "header")
            else:
                self.put(y, 2, " %s " % key, "help_k")
                self.put(y, 4 + max(swidth(key), 14) + 2, desc, "none")
            y += 1
        self.put(h - 1, 2, "press any key", "dim")
        self.scr.refresh()
        self.getkey()

    def run(self):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        self.scr.keypad(True)
        while True:
            self.draw()
            h, _ = self.scr.getmaxyx()
            page = max(h - 3, 1)
            k = self.getkey()
            if self.pending_g:
                self.pending_g = False
                self.say("")
                if k == "g":
                    self.cur = 0
                elif isinstance(k, str) and k in BOOKMARKS:
                    self.chdir(os.path.expanduser(BOOKMARKS[k]))
                else:
                    self.say("no bookmark for that key", "err")
                continue
            self.say("")
            if k in ("q", "Q", "\x03"):
                break
            elif k == "j" or k == curses.KEY_DOWN:
                self.move(1)
            elif k == "k" or k == curses.KEY_UP:
                self.move(-1)
            elif k in ("h", curses.KEY_LEFT, "\x7f", curses.KEY_BACKSPACE):
                parent = os.path.dirname(self.cwd)
                if parent != self.cwd:
                    self.chdir(parent, keep=os.path.basename(self.cwd))
            elif k in ("l", curses.KEY_RIGHT, "\n", "\r", curses.KEY_ENTER):
                c = self.current()
                if c:
                    self.open_entry(c)
            elif k == "g":
                self.pending_g = True
                self.say("g-", "msg")
            elif k == "G":
                self.cur = max(len(self.view) - 1, 0)
            elif k == "\x04":
                self.move(page // 2)
            elif k == "\x15":
                self.move(-(page // 2))
            elif k == curses.KEY_NPAGE:
                self.move(page)
            elif k == curses.KEY_PPAGE:
                self.move(-page)
            elif k == curses.KEY_HOME:
                self.cur = 0
            elif k == curses.KEY_END:
                self.cur = max(len(self.view) - 1, 0)
            elif k == "-":
                self.chdir(self.prev)
            elif k == " ":
                c = self.current()
                if c:
                    self.sel ^= {c.path}
                    self.move(1)
            elif k == "v":
                self.sel = {e.path for e in self.view}
            elif k == "u":
                self.sel.clear()
            elif k == "y":
                self.clip = ("copy", self.targets())
                self.say("yanked %d item(s)" % len(self.clip[1]))
                self.sel.clear()
            elif k == "x":
                self.clip = ("cut", self.targets())
                self.say("cut %d item(s)" % len(self.clip[1]))
                self.sel.clear()
            elif k == "p":
                self.do_paste()
            elif k == "d":
                self.do_delete(False)
            elif k == "D":
                self.do_delete(True)
            elif k == "r":
                self.do_rename()
            elif k == "a":
                self.do_create(False)
            elif k == "A":
                self.do_create(True)
            elif k == "e":
                c = self.current()
                if c and not c.is_dir:
                    self.open_entry(c, force="edit")
            elif k == "O":
                c = self.current()
                if c:
                    self.open_detached(c.path)
            elif k == "Y":
                c = self.current()
                if c:
                    self.copy_to_clipboard(c.path)
            elif k == "!":
                self.do_shell()
            elif k == "S":
                self.run_tui([os.environ.get("SHELL", "/bin/sh")])
            elif k == ".":
                self.hidden = not self.hidden
                self.load(keep=(self.current().name if self.current() else None))
                self.say("hidden files: %s" % ("shown" if self.hidden else "hidden"))
            elif k == "s":
                order = ["name", "size", "mtime", "ext"]
                self.sort = order[(order.index(self.sort) + 1) % len(order)]
                self.load(keep=(self.current().name if self.current() else None))
            elif k == "R":
                self.reverse = not self.reverse
                self.load(keep=(self.current().name if self.current() else None))
            elif k == "/":
                keep = self.current().name if self.current() else None
                old = self.filt
                text = self.prompt("filter", self.filt)
                if text is None:
                    self.filt = old
                else:
                    self.filt = text
                self.apply_filter()
                if keep:
                    for i, e in enumerate(self.view):
                        if e.name == keep:
                            self.cur = i
                            break
            elif k == "\x1b":
                if self.filt:
                    self.filt = ""
                    self.apply_filter()
                elif self.sel:
                    self.sel.clear()
            elif k == "?":
                self.show_help()
            elif k == curses.KEY_RESIZE:
                self.preview_cache.clear()
        if self.choosedir:
            try:
                with open(self.choosedir, "w") as f:
                    f.write(self.cwd)
            except OSError:
                pass


def main():
    global USE_ICONS
    ap = argparse.ArgumentParser(description="small ranger-style file manager")
    ap.add_argument("dir", nargs="?", default=os.getcwd())
    ap.add_argument("--no-icons", action="store_true", help="no Nerd Font icons")
    ap.add_argument("--choosedir", metavar="FILE",
                    help="on quit, write the last directory to FILE")
    args = ap.parse_args()
    if args.no_icons:
        USE_ICONS = False
    start = os.path.expanduser(args.dir)
    if not os.path.isdir(start):
        sys.exit("not a directory: %s" % start)
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")

    def run(scr):
        FM(scr, start, args.choosedir).run()
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
