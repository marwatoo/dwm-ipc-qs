#!/usr/bin/env python3
"""
emoji_tui.py - a pretty emoji picker for the terminal.

A curses TUI (same look and feel as btui.py) on top of the `emoji` package.
Live search with ranked results, multi-select that survives new searches,
recently used emojis, mouse support, and clipboard copy through wl-copy,
xclip, xsel or pbcopy (falls back to OSC 52, which also works over ssh).

Usage
    emoji_tui.py [--print] [--simple] [--tones] [--no-mouse] [--list [QUERY]]

    --print       print the picked emojis to stdout on exit (no clipboard),
                  so it can be used in scripts:  xdotool type "$(emoji_tui.py --print)"
    --simple      hide ZWJ sequences, flags and keycaps (terminals that draw
                  them as several glyphs, e.g. plain st, will thank you)
    --tones       include skin-tone variants (hidden by default)
    --no-mouse    do not capture the mouse
    --list [Q]    print matching emojis and exit

Keys
    type            search (always active)      Esc    clear search / quit
    arrows          move around the grid        PgUp PgDn  Home End
    Enter           select / unselect           Ctrl-X     clear selection
    Tab             copy selection (or the highlighted emoji) and quit
    Ctrl-Y          copy and keep the picker open
    Ctrl-U Ctrl-W   clear search / delete word  Ctrl-C     quit
    Mouse           click = select, right click = copy and quit, wheel = scroll

Needs:  pip install emoji        (Arch: python-emoji, Debian: python3-emoji)
Python 3.8+, otherwise standard library only.

As a dwm scratchpad (see btui.py for the pattern):
    static const char *scratchpad7cmd[] = { "st", "-t", scratchpad7name,
        "-c", scratchpad7name, "-g", "76x28",
        "-e", "python3", "/home/YOU/.config/dwm/emoji_tui.py", NULL };
"""

import argparse
import base64
import curses
import json
import locale
import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata

try:
    import emoji
except ImportError:
    sys.exit("emoji_tui.py needs the 'emoji' package:  pip install emoji")

# ---------------------------------------------------------------------------
#  SETTINGS - tweak these
# ---------------------------------------------------------------------------

CELL_W = 6                  # width of one emoji cell (bar, space, emoji, space, bar)
MAX_COLS = 20               # never use more columns than this
MAX_RECENT = 36             # how many recently used emojis to remember
TOAST_SECONDS = 5
FLASH_SECONDS = 2
SHOW_DETAILS = True         # preview panel with name / code points (needs 24+ rows)
USE_MOUSE = True

# name -> (fg256, bg256, bold, fg8, bg8)
STYLES = {
    "none":     (-1, -1, False, -1, -1),
    "title":    (75, -1, True, 4, -1),
    "dim":      (244, -1, False, 7, -1),
    "faint":    (240, -1, False, 7, -1),
    "text":     (252, -1, False, 7, -1),
    "bold":     (255, -1, True, 7, -1),
    "green":    (114, -1, True, 2, -1),
    "blue":     (75, -1, True, 4, -1),
    "amber":    (221, -1, True, 3, -1),
    "red":      (203, -1, True, 1, -1),
    "pink":     (175, -1, False, 5, -1),
    "pill_on":  (16, 114, True, 0, 2),
    "pill_sel": (16, 75, True, 0, 4),
    "sect_c":   (114, -1, True, 2, -1),
    "sect_p":   (110, -1, True, 4, -1),
    "sect_n":   (221, -1, True, 3, -1),
    "rule":     (238, -1, False, 7, -1),
    "foot":     (244, 236, False, 7, 0),
    "foot_k":   (75, 236, True, 4, 0),
    "mark":     (255, 29, True, 7, 2),      # selected emoji cell
}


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


def tail(s, width):
    """The last `width` columns of s (used for long search text)."""
    out, w = [], 0
    for c in reversed(s):
        cw = cwidth(c)
        if w + cw > width:
            break
        out.append(c)
        w += cw
    return "".join(reversed(out))


def ewidth(ch):
    """Columns an emoji (or sequence) takes up when drawn."""
    if "\ufe0f" in ch or "\u200d" in ch or any(cwidth(c) == 2 for c in ch):
        return 2
    return 1


def fold(s):
    """Lowercase and strip accents, so 'sao tome' finds 'São Tomé'."""
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


WORDS = re.compile(r"[\w&]+")


# ---------------------------------------------------------------------------
#  emoji index + search
# ---------------------------------------------------------------------------

class Emoji:
    __slots__ = ("char", "name", "code", "version", "aliases", "terms", "group")

    def __init__(self, char, name, code, version, aliases):
        self.char = char
        self.name = name
        self.code = code
        self.version = version
        self.aliases = aliases
        self.group = group_of(char)
        self.terms = []
        for n in [name] + aliases:
            f = fold(n)
            self.terms.append((f, WORDS.findall(f)))

    @property
    def title(self):
        return self.name[:1].upper() + self.name[1:]

    def codepoints(self):
        return " ".join("U+%04X" % ord(c) for c in self.char if c != "\ufe0f")


def is_complex(ch):
    for c in ch:
        o = ord(c)
        if c in ("\u200d", "\u20e3") or 0x1F1E6 <= o <= 0x1F1FF or 0xE0020 <= o <= 0xE007F:
            return True
    return False


# The `emoji` package has no categories, so emojis are grouped by code point.
# It is a heuristic (a handful land in a neighbouring group) but reads far
# better than the package's arbitrary order.
GROUPS = ["SMILEYS & PEOPLE", "ANIMALS & NATURE", "FOOD & DRINK", "TRAVEL & PLACES",
          "ACTIVITIES", "OBJECTS", "SYMBOLS", "FLAGS"]
SMI, ANI, FOO, TRA, ACT, OBJ, SYM, FLG = range(8)
RANGES = [
    # flags
    (0x1F1E6, 0x1F1FF, FLG), (0x1F3F3, 0x1F3F4, FLG), (0x1F3C1, 0x1F3C1, FLG),
    (0x1F6A9, 0x1F6A9, FLG), (0x1F38C, 0x1F38C, FLG),
    # exceptions that sit inside bigger ranges below
    (0x1F48D, 0x1F48E, OBJ), (0x1F490, 0x1F490, ANI), (0x1F492, 0x1F492, TRA),
    (0x1F4A1, 0x1F4A1, OBJ), (0x1F6A3, 0x1F6A3, SMI), (0x1F3C7, 0x1F3C7, SMI),
    # smileys & people
    (0x1F600, 0x1F64F, SMI), (0x1F90C, 0x1F93E, SMI), (0x1F970, 0x1F97A, SMI),
    (0x1F440, 0x1F450, SMI), (0x1F464, 0x1F487, SMI), (0x1F48B, 0x1F49F, SMI),
    (0x1F4A2, 0x1F4AF, SMI), (0x1F9B4, 0x1F9B9, SMI), (0x1F9BB, 0x1F9BB, SMI),
    (0x1F9BE, 0x1F9BF, SMI), (0x1F9D0, 0x1F9E1, SMI), (0x1FAC0, 0x1FAC5, SMI),
    (0x1FAE0, 0x1FAE8, SMI), (0x1FAF0, 0x1FAF8, SMI), (0x1F6B4, 0x1F6B6, SMI),
    (0x1F6C0, 0x1F6C0, SMI), (0x1F6CC, 0x1F6CC, SMI), (0x1F3C2, 0x1F3C4, SMI),
    (0x1F3CA, 0x1F3CC, SMI), (0x1F441, 0x1F441, SMI), (0x1F5E3, 0x1F5E3, SMI),
    (0x1F5E8, 0x1F5E8, SMI), (0x1F5EF, 0x1F5EF, SMI), (0x1F5A4, 0x1F5A4, SMI),
    (0x2639, 0x263A, SMI), (0x2620, 0x2620, SMI), (0x261D, 0x261D, SMI),
    (0x270A, 0x270D, SMI), (0x2763, 0x2764, SMI),
    # animals & nature
    (0x1F400, 0x1F43F, ANI), (0x1F331, 0x1F335, ANI), (0x1F337, 0x1F33C, ANI),
    (0x1F33E, 0x1F33F, ANI), (0x1F340, 0x1F344, ANI), (0x1F940, 0x1F940, ANI),
    (0x1F980, 0x1F9AF, ANI), (0x1FAB0, 0x1FABF, ANI), (0x1FACE, 0x1FACF, ANI),
    (0x1F54A, 0x1F54A, ANI), (0x1F577, 0x1F578, ANI), (0x1F3F5, 0x1F3F5, ANI),
    (0x2618, 0x2618, ANI),
    # food & drink
    (0x1F345, 0x1F37F, FOO), (0x1F330, 0x1F330, FOO), (0x1F336, 0x1F336, FOO),
    (0x1F33D, 0x1F33D, FOO), (0x1F32D, 0x1F32F, FOO), (0x1F950, 0x1F96F, FOO),
    (0x1F9C0, 0x1F9CB, FOO), (0x1FAD0, 0x1FADB, FOO), (0x2615, 0x2615, FOO),
    (0x1F3FA, 0x1F3FA, FOO),
    # activities
    (0x1F383, 0x1F38B, ACT), (0x1F38D, 0x1F393, ACT), (0x1F396, 0x1F397, ACT),
    (0x1F39E, 0x1F39F, ACT), (0x1F3A3, 0x1F3A3, ACT), (0x1F3A8, 0x1F3A8, ACT),
    (0x1F3AD, 0x1F3B4, ACT), (0x1F3C5, 0x1F3C6, ACT), (0x1F3C8, 0x1F3C9, ACT),
    (0x1F3CF, 0x1F3D3, ACT), (0x1F3F8, 0x1F3F9, ACT), (0x1F93F, 0x1F94F, ACT),
    (0x1F9E7, 0x1F9E9, ACT), (0x1F9FF, 0x1F9FF, ACT), (0x1FA80, 0x1FA86, ACT),
    (0x26BD, 0x26BE, ACT), (0x26F3, 0x26F3, ACT), (0x26F8, 0x26F8, ACT),
    (0x265F, 0x265F, ACT), (0x1F0CF, 0x1F0CF, ACT), (0x1F004, 0x1F004, ACT),
    # travel & places
    (0x1F300, 0x1F32F, TRA), (0x1F3A0, 0x1F3A2, TRA), (0x1F3AA, 0x1F3AA, TRA),
    (0x1F3D4, 0x1F3F0, TRA), (0x1F5FA, 0x1F5FF, TRA), (0x1F680, 0x1F6A8, TRA),
    (0x1F6B2, 0x1F6B2, TRA), (0x1F6D5, 0x1F6D7, TRA), (0x1F6E3, 0x1F6E5, TRA),
    (0x1F6E9, 0x1F6EC, TRA), (0x1F6F0, 0x1F6FC, TRA), (0x2600, 0x2604, TRA),
    (0x2614, 0x2614, TRA), (0x26C4, 0x26C5, TRA), (0x26C8, 0x26C8, TRA),
    (0x26EA, 0x26FA, TRA), (0x2708, 0x2708, TRA), (0x2693, 0x2693, TRA),
    (0x231A, 0x231B, TRA), (0x23F0, 0x23F3, TRA), (0x1F550, 0x1F567, TRA),
    (0x1F525, 0x1F525, TRA), (0x1F4A7, 0x1F4A7, TRA),
    # symbols
    (0x1F500, 0x1F506, SYM), (0x1F518, 0x1F524, SYM), (0x1F530, 0x1F53D, SYM),
    (0x1F4F3, 0x1F4F6, SYM), (0x1F6AB, 0x1F6AB, SYM), (0x1F6AD, 0x1F6B1, SYM),
    (0x1F6B3, 0x1F6B3, SYM), (0x1F6B7, 0x1F6BC, SYM), (0x1F6C2, 0x1F6C5, SYM),
    (0x1F6D0, 0x1F6D0, SYM), (0x1F7E0, 0x1F7F0, SYM),
]
FACES = [(0x1F600, 0x1F644), (0x1F910, 0x1F915), (0x1F917, 0x1F917),
         (0x1F920, 0x1F92F), (0x1F970, 0x1F97A), (0x1FAE0, 0x1FAE3)]


def group_of(ch):
    cp = ord(ch[0])
    for lo, hi, g in RANGES:
        if lo <= cp <= hi:
            return g
    return OBJ if cp >= 0x1F300 else SYM


def sort_key(e):
    cp = ord(e.char[0])
    face = e.group == SMI and any(lo <= cp <= hi for lo, hi in FACES)
    return (e.group, 0 if face else 1, [ord(c) for c in e.char])


def build_index(tones=False, simple=False):
    fq = getattr(emoji, "STATUS", {}).get("fully_qualified")
    out = []
    for ch, data in emoji.EMOJI_DATA.items():
        st = data.get("status")
        if fq is not None and st is not None and st != fq:
            continue
        code = data.get("en", "")
        name = code.strip(":").replace("_", " ").strip()
        if not name:
            continue
        if not tones and "skin tone" in name:
            continue
        if simple and is_complex(ch):
            continue
        aliases = [a.strip(":").replace("_", " ").strip() for a in data.get("alias", [])]
        out.append(Emoji(ch, name, code, data.get("E"), [a for a in aliases if a]))
    out.sort(key=sort_key)
    return out


def search(index, query):
    """Ranked search: whole-name > word prefix > substring. All words must match."""
    toks = WORDS.findall(fold(query))
    if not toks:
        return list(index)
    scored = []
    for pos, e in enumerate(index):
        total = 0
        for t in toks:
            best = 0
            for full, words in e.terms:
                if full == t:
                    s = 100
                elif words and words[0].startswith(t):
                    s = 70
                elif any(w.startswith(t) for w in words):
                    s = 50
                elif t in full:
                    s = 20
                else:
                    continue
                if s > best:
                    best = s
            if not best:
                total = 0
                break
            total += best
        if total:
            scored.append((-total, len(e.name), pos, e))
    scored.sort(key=lambda r: r[:3])
    return [r[3] for r in scored]


# ---------------------------------------------------------------------------
#  recents + clipboard
# ---------------------------------------------------------------------------

def recent_path():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "emoji_tui", "recent.json")


def load_recent():
    try:
        with open(recent_path(), encoding="utf-8") as f:
            data = json.load(f)
        return [c for c in data if isinstance(c, str)][:MAX_RECENT]
    except (OSError, ValueError):
        return []


def save_recent(chars):
    try:
        path = recent_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(chars[:MAX_RECENT], f, ensure_ascii=False)
    except OSError:
        pass


def copy_to_clipboard(text):
    """Returns the name of whatever worked."""
    cmds = []
    if os.environ.get("WAYLAND_DISPLAY"):
        cmds.append(["wl-copy"])
    if os.environ.get("DISPLAY"):
        cmds += [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    cmds.append(["pbcopy"])
    for cmd in cmds:
        if not shutil.which(cmd[0]):
            continue
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            p.stdin.write(text.encode("utf-8"))
            p.stdin.close()
            try:
                if p.wait(timeout=0.6) != 0:
                    continue
            except subprocess.TimeoutExpired:
                pass            # xclip & co. keep running to serve the selection
            return cmd[0]
        except OSError:
            continue
    try:                        # OSC 52: terminal sets the clipboard, works over ssh
        payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
        with open("/dev/tty", "w") as tty:
            tty.write("\x1b]52;c;%s\x07" % payload)
        return "terminal (OSC 52)"
    except OSError:
        return None


# ---------------------------------------------------------------------------
#  UI
# ---------------------------------------------------------------------------

class UI:
    def __init__(self, scr, index, use_mouse):
        self.scr = scr
        self.index = index
        self.by_char = {e.char: e for e in index}
        self.recent = [c for c in load_recent() if c in self.by_char]
        self.query = ""
        self.selected = []
        self.msg = ("", "dim")
        self.msg_time = 0.0
        self.flash_until = 0.0
        self.result = None
        self.styles = {}
        self.hits = []              # (y, x0, x1, item index) for the mouse
        self.overlay = []           # emoji painted after curses, see glyph()
        self.parity = 0
        self.shown = (False, False)   # (toast, flash) visible in the last frame
        self.rich = False
        self.secs = []
        self.items = []
        self.rows = []
        self.row_of = []
        self.cur = 0
        self.want = 0               # remembered column for up / down
        self.top = 0
        self.gh = 10                # grid height, set while drawing
        self.cols = 8
        self._lkey = None
        self.qver = 0
        self.use_mouse = use_mouse
        self.init_colors()
        self.refresh_results()

    # ----- colours ----------------------------------------------------------

    def init_colors(self):
        curses.start_color()
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        rich = self.rich = curses.COLORS >= 256
        n = 1
        for name, st in STYLES.items():
            fg, bg = (st[0], st[1]) if rich else (st[3], st[4])
            for variant in ("", "+"):
                use_bg, extra = bg, 0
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

    def glyph(self, y, x, ch, style="none", clear_from=None, clear_w=3):
        """Reserve room for an emoji.

        Terminals disagree about how wide emojis are (ZWJ sequences, VS16...),
        and curses' idea of the cursor column drifts when they do. So curses only
        ever sees blanks here; the real glyphs are painted by paint_glyphs()
        with absolute cursor positioning once curses is done.
        """
        cf = x if clear_from is None else clear_from
        # The blank alternates between two look-alikes every frame. Curses only
        # redraws cells that changed, so this guarantees a slot is rewritten
        # (wiping the old emoji) whenever it is no longer a slot next frame.
        self.put(y, cf, ("\u00a0", "\u202f")[self.parity] * clear_w, style)
        self.overlay.append((y, x, ch, style, cf, clear_w))

    def paint_glyphs(self):
        h, w = self.scr.getmaxyx()
        out = ["\x1b7\x1b[?25l"]
        for y, x, ch, style, cf, cw in self.overlay:
            if y >= h or x >= w - 2:
                continue
            if style.endswith("+"):
                sgr = "\x1b[0;48;5;238m" if self.rich else "\x1b[0;7m"
            elif style == "mark":
                sgr = "\x1b[0;48;5;29m" if self.rich else "\x1b[0;42m"
            else:
                sgr = "\x1b[0m"
            out.append("%s\x1b[%d;%dH%s\x1b[%d;%dH%s" %
                       (sgr, y + 1, cf + 1, " " * cw, y + 1, x + 1, ch))
        out.append("\x1b[0m\x1b8\x1b[?25h")
        try:
            os.write(sys.__stdout__.fileno(), "".join(out).encode("utf-8"))
        except OSError:
            pass

    def say(self, text, kind="dim"):
        self.msg = (text, kind)
        self.msg_time = time.time()

    # ----- results / layout -------------------------------------------------

    def refresh_results(self):
        q = self.query.strip()
        if q:
            self.secs = [("RESULTS", search(self.index, q), "sect_c")]
        else:
            self.secs = []
            rec = [self.by_char[c] for c in self.recent]
            if rec:
                self.secs.append(("RECENT", rec, "sect_n"))
            for gi, title in enumerate(GROUPS):
                ents = [e for e in self.index if e.group == gi]
                if ents:
                    self.secs.append((title, ents, "sect_p"))
        self.qver += 1
        self.cur = self.want = self.top = 0

    def layout(self, cols):
        key = (self.qver, cols)
        if key == self._lkey:
            return
        self._lkey = key
        rows, row_of, items = [], [], []
        for si, (title, ents, style) in enumerate(self.secs):
            if not ents:
                continue
            if rows:
                rows.append(("gap",))
            rows.append(("hdr", title, len(ents), style))
            for s in range(0, len(ents), cols):
                chunk = ents[s:s + cols]
                start = len(items)
                items.extend(chunk)
                rows.append(("row", start, len(items)))
                row_of.extend([len(rows) - 1] * len(chunk))
        self.rows, self.row_of, self.items = rows, row_of, items
        self.cur = min(self.cur, max(len(items) - 1, 0))

    def current(self):
        if self.items and 0 <= self.cur < len(self.items):
            return self.items[self.cur]
        return None

    # ----- movement ---------------------------------------------------------

    def move_cols(self, d):
        if not self.items:
            return
        self.cur = max(0, min(len(self.items) - 1, self.cur + d))
        self.want = self.cur - self.rows[self.row_of[self.cur]][1]

    def move_rows(self, n):
        if not self.items:
            return
        r = self.row_of[self.cur]
        step = 1 if n > 0 else -1
        for _ in range(abs(n)):
            nr = r + step
            while 0 <= nr < len(self.rows) and self.rows[nr][0] != "row":
                nr += step
            if not 0 <= nr < len(self.rows):
                break
            r = nr
        st, en = self.rows[r][1], self.rows[r][2]
        self.cur = min(st + self.want, en - 1)

    def ensure_visible(self, gh):
        if not self.items:
            self.top = 0
            return
        r = self.row_of[self.cur]
        first = r - 1 if r > 0 and self.rows[r - 1][0] == "hdr" else r
        if first < self.top:
            self.top = first
        if r >= self.top + gh:
            self.top = r - gh + 1
        self.top = max(0, min(self.top, max(len(self.rows) - gh, 0)))

    # ----- drawing ----------------------------------------------------------

    def draw(self):
        h, w = self.scr.getmaxyx()
        self.scr.erase()
        self.hits = []
        self.overlay = []
        self.parity ^= 1
        if h < 14 or w < 40:
            self.put(0, 0, "terminal too small (min 40x14)")
            self.scr.refresh()
            return
        x0 = 2
        inner = w - 2 * x0
        now = time.time()
        text0 = self.msg[0]
        self.shown = (bool(text0) and now - self.msg_time < TOAST_SECONDS,
                      now < self.flash_until)

        # ---- header ---------------------------------------------------
        self.put(1, x0, "🙂  Emoji Picker", "title")
        pills = []
        if now < self.flash_until:
            pills.append((" COPIED ", "pill_on"))
        if self.selected:
            pills.append((" %d SELECTED " % len(self.selected), "pill_sel"))
        x = w - x0
        for text, st in pills:
            x -= swidth(text)
            self.put(1, x, text, st)
            x -= 1
        q = self.query.strip()
        n_all = sum(len(s[1]) for s in self.secs)
        if q:
            sub = "%d match%s for “%s”" % (n_all, "" if n_all == 1 else "es", q)
        else:
            sub = "{:,} emojis  ·  just start typing to search".format(len(self.index))
        self.put(2, x0, sub, "dim", maxx=w - x0)

        # ---- search box -----------------------------------------------
        self.put(3, x0, "╭" + "─" * (inner - 2) + "╮", "blue")
        self.put(4, x0, "│", "blue")
        self.put(4, x0 + inner - 1, "│", "blue")
        self.put(5, x0, "╰" + "─" * (inner - 2) + "╯", "blue")
        self.put(4, x0 + 2, "❯", "blue")
        avail = inner - 8
        shown = ""
        if self.query:
            shown = self.query if swidth(self.query) <= avail else "…" + tail(self.query, avail - 1)
            self.put(4, x0 + 4, shown, "bold")
        else:
            self.put(4, x0 + 4, "smile, heart, cat, flag morocco…", "faint", maxx=x0 + inner - 2)
        if q:
            cnt = str(n_all)
            self.put(4, x0 + inner - 2 - len(cnt), cnt, "dim")
        cursor_x = min(x0 + 4 + swidth(shown), x0 + inner - 3)

        # ---- layout numbers -------------------------------------------
        detail_h = 4 if SHOW_DETAILS and h >= 24 else 0
        gtop = 7
        gh = h - gtop - 3 - detail_h
        cols = max(1, min(MAX_COLS, (inner - 2) // CELL_W))
        self.cols, self.gh = cols, gh
        self.layout(cols)
        self.ensure_visible(gh)

        # ---- grid -----------------------------------------------------
        if not self.items:
            self.put(gtop + 1, x0 + 2, "No emojis match “%s”" % q, "dim")
            self.put(gtop + 3, x0 + 2, "Try a shorter word, a synonym, or fewer words.", "faint")
        else:
            self.draw_grid(x0, gtop, inner, gh, cols)

        # ---- details --------------------------------------------------
        if detail_h:
            self.draw_details(x0, h - 3 - detail_h, inner)

        # ---- selection tray -------------------------------------------
        y = h - 3
        if self.selected:
            x = self.put(y, x0, "▸ ", "blue")
            x = self.put(y, x, "picked ", "dim")
            limit = x0 + inner
            for i, ch in enumerate(self.selected):
                left = len(self.selected) - i
                need = ewidth(ch) + 1
                reserve = 6 if left > 1 else 0
                if x + need + reserve > limit:
                    self.put(y, x, "+%d" % left, "dim")
                    break
                self.glyph(y, x, ch, "none", x, need)
                x += need
        else:
            self.put(y, x0, "▸ nothing picked yet  ·  Enter picks, Tab copies the highlighted one",
                     "faint", maxx=x0 + inner)

        # ---- toast + footer -------------------------------------------
        text, kind = self.msg
        if text and now - self.msg_time < TOAST_SECONDS:
            self.put(h - 2, x0, text, kind, maxx=w - x0)
        try:
            self.scr.addstr(h - 1, 0, " " * (w - 1), self.styles["foot"])
        except curses.error:
            pass
        x = 1
        for key, label in (("Enter", "pick"), ("Tab", "copy+quit"), ("^Y", "copy"),
                           ("^X", "clear"), ("Esc", "back"), ("^C", "quit")):
            if x + len(key) + len(label) + 4 > w - 1:
                break
            x = self.put(h - 1, x, " %s " % key, "foot_k")
            x = self.put(h - 1, x, label + " ", "foot")

        try:
            self.scr.move(4, cursor_x)
        except curses.error:
            pass
        self.scr.refresh()
        self.paint_glyphs()

    def draw_grid(self, x0, gtop, inner, gh, cols):
        gx = x0 + max((inner - cols * CELL_W) // 2, 0)
        selset = set(self.selected)
        for row in range(gh):
            i = self.top + row
            if i >= len(self.rows):
                break
            r = self.rows[i]
            y = gtop + row
            if r[0] == "hdr":
                x = self.put(y, x0, "● " if r[3] == "sect_c" else "○ ", r[3])
                x = self.put(y, x, r[1], r[3])
                self.put(y, x + 1, " {:,} ".format(r[2]), "dim")
            elif r[0] == "row":
                for k, idx in enumerate(range(r[1], r[2])):
                    e = self.items[idx]
                    x = gx + k * CELL_W
                    is_cur = idx == self.cur
                    is_sel = e.char in selset
                    base = "mark" if is_sel else ("none+" if is_cur else "none")
                    if is_sel or is_cur:
                        self.put(y, x, " " * CELL_W, base)
                    if is_cur:
                        bar = "mark" if is_sel else "blue+"
                        self.put(y, x, "▌", bar)
                        self.put(y, x + CELL_W - 1, "▐", bar)
                    self.glyph(y, x + 2, e.char, base, x + 1, 4)
                    self.hits.append((y, x, x + CELL_W, idx))
        total = len(self.rows)
        if total > gh:                       # scrollbar
            thumb = max(1, gh * gh // total)
            pos = self.top * (gh - thumb) // max(total - gh, 1)
            sx = x0 + inner
            for row in range(gh):
                on = pos <= row < pos + thumb
                self.put(gtop + row, sx, "┃" if on else "│", "blue" if on else "rule")

    def draw_details(self, x0, top, inner):
        self.put(top, x0, "─" * inner, "rule")
        e = self.current()
        if not e:
            return
        self.glyph(top + 1, x0, e.char, "none", x0, 3)
        self.put(top + 1, x0 + 4, e.title, "bold", maxx=x0 + inner)
        meta = "%s  ·  %s" % (e.codepoints(), e.code)
        if e.version is not None:
            meta += "  ·  Emoji %s" % e.version
        self.put(top + 2, x0 + 4, meta, "dim", maxx=x0 + inner)
        if e.aliases:
            x = self.put(top + 3, x0 + 4, "also ", "dim")
            self.put(top + 3, x, ", ".join(e.aliases), "text", maxx=x0 + inner)
        elif e.char in self.selected:
            self.put(top + 3, x0 + 4, "picked", "green")

    # ----- actions ----------------------------------------------------------

    def toggle(self, e):
        if not e:
            return
        if e.char in self.selected:
            self.selected.remove(e.char)
        else:
            self.selected.append(e.char)

    def payload(self):
        if self.selected:
            return list(self.selected)
        e = self.current()
        return [e.char] if e else []

    def remember(self, chars):
        new = []
        for c in chars + self.recent:
            if c not in new:
                new.append(c)
        self.recent = new[:MAX_RECENT]
        save_recent(self.recent)

    def copy(self, quit_after, to_stdout):
        chars = self.payload()
        if not chars:
            self.say("nothing to copy", "amber")
            return
        text = "".join(chars)
        self.remember(chars)
        if to_stdout and quit_after:
            self.result = text
            return
        how = copy_to_clipboard(text)
        if how:
            self.flash_until = time.time() + FLASH_SECONDS
            self.say("copied %s via %s" % (" ".join(chars[:12]), how), "green")
            if quit_after:
                self.result = text
        else:
            self.say("no clipboard tool found (install wl-clipboard or xclip)", "red")

    def set_query(self, q):
        if q != self.query:
            self.query = q
            self.refresh_results()

    def mouse(self, to_stdout):
        try:
            _, mx, my, _, bstate = curses.getmouse()
        except curses.error:
            return
        up = getattr(curses, "BUTTON4_PRESSED", 0x10000)
        down = getattr(curses, "BUTTON5_PRESSED", 0x200000)
        if bstate & up:
            self.move_rows(-3)
        elif bstate & down:
            self.move_rows(3)
        elif bstate & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
            for y, xa, xb, idx in self.hits:
                if y == my and xa <= mx < xb:
                    self.cur = idx
                    self.want = idx - self.rows[self.row_of[idx]][1]
                    self.toggle(self.items[idx])
                    break
        elif bstate & (curses.BUTTON3_PRESSED | curses.BUTTON3_CLICKED):
            for y, xa, xb, idx in self.hits:
                if y == my and xa <= mx < xb:
                    self.cur = idx
                    self.copy(True, to_stdout)
                    break

    def run(self, to_stdout):
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        self.scr.keypad(True)
        self.scr.timeout(400)
        if self.use_mouse:
            try:
                curses.mouseinterval(0)
                curses.mousemask(curses.ALL_MOUSE_EVENTS)
            except curses.error:
                pass
        dirty = True
        while True:
            if dirty:
                self.draw()
                dirty = False
            try:
                k = self.scr.get_wch()
            except KeyboardInterrupt:
                return None
            except curses.error:
                # idle: redraw only when a toast / COPIED pill has just expired
                now = time.time()
                if self.shown != (bool(self.msg[0]) and now - self.msg_time < TOAST_SECONDS,
                                  now < self.flash_until):
                    dirty = True
                continue
            dirty = True
            if k in ("\x03", "\x04"):
                return None
            elif k == "\x1b":
                if self.query:
                    self.set_query("")
                else:
                    return None
            elif k == curses.KEY_MOUSE:
                self.mouse(to_stdout)
            elif k in (curses.KEY_LEFT, "\x02"):
                self.move_cols(-1)
            elif k in (curses.KEY_RIGHT, "\x06"):
                self.move_cols(1)
            elif k in (curses.KEY_UP, "\x10"):
                self.move_rows(-1)
            elif k in (curses.KEY_DOWN, "\x0e"):
                self.move_rows(1)
            elif k == curses.KEY_PPAGE:
                self.move_rows(-max(self.gh - 1, 1))
            elif k == curses.KEY_NPAGE:
                self.move_rows(max(self.gh - 1, 1))
            elif k == curses.KEY_HOME:
                self.move_cols(-len(self.items))
            elif k == curses.KEY_END:
                self.move_cols(len(self.items))
            elif k in ("\n", "\r", curses.KEY_ENTER):
                self.toggle(self.current())
            elif k == "\t":
                self.copy(True, to_stdout)
                if self.result is not None:
                    return self.result
            elif k == "\x19":
                self.copy(False, False)
            elif k == "\x18":
                self.selected.clear()
                self.say("selection cleared")
            elif k == "\x15":
                self.set_query("")
            elif k == "\x17":
                self.set_query(re.sub(r"\S*\s*$", "", self.query))
            elif k in ("\x7f", "\b", curses.KEY_BACKSPACE):
                self.set_query(self.query[:-1])
            elif k == "\x0c":
                self.scr.clearok(True)
            elif isinstance(k, str) and k.isprintable():
                self.set_query(self.query + k)


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="pretty emoji picker (TUI)")
    ap.add_argument("--print", action="store_true", help="print picked emojis on exit instead of copying")
    ap.add_argument("--simple", action="store_true", help="hide ZWJ sequences, flags and keycaps")
    ap.add_argument("--tones", action="store_true", help="include skin-tone variants")
    ap.add_argument("--no-mouse", action="store_true", help="do not capture the mouse")
    ap.add_argument("--list", nargs="?", const="", metavar="QUERY", help="print matches and exit")
    args = ap.parse_args()

    locale.setlocale(locale.LC_ALL, "")
    index = build_index(tones=args.tones, simple=args.simple)

    if args.list is not None:
        for e in search(index, args.list):
            print("%s\t%s" % (e.char, e.name))
        return

    os.environ.setdefault("ESCDELAY", "25")

    # With --print, stdout may be a pipe or $(...): draw on the tty instead.
    saved_out = saved_in = None
    if args.print:
        try:
            tty = os.open("/dev/tty", os.O_RDWR)
            if not sys.stdout.isatty():
                sys.stdout.flush()
                saved_out = os.dup(1)
                os.dup2(tty, 1)
            if not sys.stdin.isatty():
                saved_in = os.dup(0)
                os.dup2(tty, 0)
            os.close(tty)
        except OSError:
            sys.exit("--print needs a controlling terminal")

    result = None

    def run(scr):
        nonlocal result
        result = UI(scr, index, USE_MOUSE and not args.no_mouse).run(args.print)

    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass
    finally:
        if saved_out is not None:
            os.dup2(saved_out, 1)
        if saved_in is not None:
            os.dup2(saved_in, 0)
    if args.print and result:
        print(result)


if __name__ == "__main__":
    main()
