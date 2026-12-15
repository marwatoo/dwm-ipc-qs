#!/usr/bin/env python3
"""
launcher.py - a pretty TUI application launcher (stdlib only).

Features
  * reads .desktop files, fuzzy search with highlighted matches
  * Nerd Font icons, colour-coded by category (--no-icons to disable)
  * frecency: apps you launch often float to the top
  * rounded border, scrollbar, 256-colour theme (falls back to 8 colours)

Keys
  type ............ filter           Ctrl-u / Ctrl-w .. clear / delete word
  Up/Down, Ctrl-p/n  move             PgUp/PgDn, Home/End jump
  Enter ........... launch (no match = run what you typed as a command)
  Esc / Ctrl-c .... quit

Env
  TERMINAL        terminal for Terminal=true apps (default: st)
  LAUNCHER_ICONS  set to 0 to disable icons

Icons need a Nerd Font (https://www.nerdfonts.com) set as your terminal font,
e.g. in st's config.h:  "JetBrainsMono Nerd Font:pixelsize=15:antialias=true"
"""

import curses
import json
import locale
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

TERMINAL = os.environ.get("TERMINAL", "st")
USE_ICONS = "--no-icons" not in sys.argv and os.environ.get("LAUNCHER_ICONS", "1") != "0"
HIST_FILE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "launcher-history.json"

# --------------------------------------------------------------------------
# Categories: (key, desktop Categories, glyph, colour256, colour8, label)
# Order = priority when an app has several categories. Last one is the default.
# --------------------------------------------------------------------------
CATS = [
    ("game",     {"Game"},                                   "\uf11b ", 203, curses.COLOR_RED,     "game"),
    ("dev",      {"Development", "IDE", "TextEditor"},       "\uf121 ", 114, curses.COLOR_GREEN,   "dev"),
    ("net",      {"Network", "WebBrowser", "Email", "Chat"}, "\uf0ac ",  75, curses.COLOR_BLUE,    "net"),
    ("media",    {"AudioVideo", "Audio", "Video", "Player"}, "\uf001 ", 176, curses.COLOR_MAGENTA, "media"),
    ("gfx",      {"Graphics"},                               "\uf03e ", 211, curses.COLOR_MAGENTA, "gfx"),
    ("office",   {"Office"},                                 "\uf0f6 ", 221, curses.COLOR_YELLOW,  "office"),
    ("settings", {"Settings", "DesktopSettings"},            "\uf013 ", 245, curses.COLOR_WHITE,   "config"),
    ("system",   {"System", "Monitor", "Security"},          "\uf085 ", 209, curses.COLOR_YELLOW,  "system"),
    ("util",     {"Utility", "Accessories"},                 "\uf0ad ",  80, curses.COLOR_CYAN,    "util"),
    ("other",    set(),                                      "\uf1b2 ", 252, curses.COLOR_WHITE,   "app"),
]

# Specific icons by token (first match wins). "foo$" = exact token match.
ICON_KEYWORDS = [
    ("firefox", "\uf269 "), ("chrom", "\uf268 "), ("brave", "\uf268 "), ("vivaldi", "\uf268 "),
    ("opera", "\uf26a "), ("qutebrowser", "\uf0ac "), ("librewolf", "\uf269 "),
    ("spotify", "\uf1bc "), ("steam", "\uf1b6 "), ("discord", "\uf086 "), ("telegram", "\uf2c6 "),
    ("youtube", "\uf16a "), ("github", "\uf09b "), ("slack", "\uf198 "),
    ("vlc", "\uf008 "), ("mpv", "\uf04b "), ("obs", "\uf03d "), ("kdenlive", "\uf008 "),
    ("gimp", "\uf1fc "), ("inkscape", "\uf1fc "), ("krita", "\uf1fc "), ("blender", "\uf1b2 "),
    ("nvim", "\ue62b "), ("neovim", "\ue62b "), ("vim", "\ue62b "), ("gvim", "\ue62b "),
    ("code", "\uf121 "), ("htop ", "\uf0e4"), ("btop", "\uf0e4 "),
    ("alacritty", "\uf120 "), ("kitty", "\uf120 "), ("xterm", "\uf120 "), ("st$", "\uf120 "),
    ("foot", "\uf120 "), ("konsole", "\uf120 "), ("wezterm", "\uf120 "), ("terminal", "\uf120 "),
    ("thunar", "\uf07b "), ("nautilus", "\uf07b "), ("dolphin", "\uf07b "), ("pcmanfm", "\uf07b "),
    ("nemo", "\uf07b "), ("ranger", "\uf07b "), ("thunderbird", "\uf0e0 "), ("mail", "\uf0e0 "),
    ("calc", "\uf1ec "), ("libreoffice", "\uf0f6 "), ("writer", "\uf0f6 "),
    ("zathura", "\uf1c1 "), ("evince", "\uf1c1 "), ("okular", "\uf1c1 "), ("pdf", "\uf1c1 "),
    ("bluetooth", "\uf293 "), ("blueman", "\uf293 "), ("network", "\uf1eb "), ("wifi", "\uf1eb "),
    ("pavucontrol", "\uf028 "), ("volume", "\uf028 "), ("print", "\uf02f "),
    ("file-roller", "\uf187 "), ("archive", "\uf187 "), ("virtualbox", "\uf108 "), ("qemu", "\uf108 "),
    ("settings", "\uf013 "),
]


def pick_glyph(app_icon_name, argv0, name, cat_idx):
    text = f"{app_icon_name} {os.path.basename(argv0)} {name}".lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", text) if t]
    for kw, glyph in ICON_KEYWORDS:
        if kw.endswith("$"):
            if kw[:-1] in tokens:
                return glyph
        elif any(t.startswith(kw) for t in tokens):
            return glyph
    return CATS[cat_idx][2]


def detect_cat(categories):
    cats = {c for c in categories.split(";") if c}
    for i, c in enumerate(CATS):
        if c[1] & cats:
            return i
    return len(CATS) - 1


# --------------------------------------------------------------------------
# .desktop parsing
# --------------------------------------------------------------------------
def desktop_dirs():
    home = Path.home()
    dirs = [home / ".local/share/applications"]
    xdg = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    dirs += [Path(d) / "applications" for d in xdg.split(":") if d]
    dirs += [
        Path("/var/lib/flatpak/exports/share/applications"),
        home / ".local/share/flatpak/exports/share/applications",
        Path("/var/lib/snapd/desktop/applications"),
    ]
    seen, out = set(), []
    for d in dirs:
        if d not in seen and d.is_dir():
            seen.add(d)
            out.append(d)
    return out


def parse_desktop(path):
    data, in_entry = {}, False
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("["):
                    if in_entry:
                        break
                    in_entry = line == "[Desktop Entry]"
                    continue
                if in_entry and "=" in line:
                    k, v = line.split("=", 1)
                    k = k.strip()
                    if "[" in k:
                        continue
                    data.setdefault(k, v.strip())
    except OSError:
        return None
    return data


def clean_exec(exec_str):
    try:
        parts = shlex.split(exec_str)
    except ValueError:
        parts = exec_str.split()
    argv = []
    for p in parts:
        if p == "%%":
            argv.append("%")
            continue
        for code in "fFuUdDnNickvm":
            p = p.replace("%" + code, "")
        p = p.replace("%%", "%")
        if p:
            argv.append(p)
    return argv


def load_apps():
    apps, seen_ids = [], set()
    for d in desktop_dirs():
        for path in sorted(d.rglob("*.desktop")):
            if path.name in seen_ids:
                continue
            e = parse_desktop(path)
            if not e or e.get("Type", "Application") != "Application":
                continue
            if e.get("NoDisplay", "").lower() == "true" or e.get("Hidden", "").lower() == "true":
                continue
            name, exe = e.get("Name"), e.get("Exec")
            if not name or not exe:
                continue
            argv = clean_exec(exe)
            if not argv:
                continue
            seen_ids.add(path.name)
            cat = detect_cat(e.get("Categories", ""))
            apps.append({
                "name": name,
                "generic": e.get("GenericName", ""),
                "comment": e.get("Comment", ""),
                "keywords": e.get("Keywords", "").replace(";", " "),
                "argv": argv,
                "terminal": e.get("Terminal", "").lower() == "true",
                "path": e.get("Path"),
                "cat": cat,
                "glyph": pick_glyph(e.get("Icon", ""), argv[0], name, cat) if USE_ICONS else "\u2022 ",
            })
    apps.sort(key=lambda a: a["name"].lower())
    return apps


# --------------------------------------------------------------------------
# History (frecency-lite) and matching
# --------------------------------------------------------------------------
def load_hist():
    try:
        return json.loads(HIST_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_hist(hist, name):
    hist[name] = hist.get(name, 0) + 1
    try:
        HIST_FILE.parent.mkdir(parents=True, exist_ok=True)
        HIST_FILE.write_text(json.dumps(hist))
    except OSError:
        pass


def word_score(word, text):
    idx = text.find(word)
    if idx != -1:
        score = 1000 - idx
        if idx == 0:
            score += 200
        elif text[idx - 1] in " -_.":
            score += 100
        return score
    pos, last, gaps = 0, -1, 0
    for ch in word:
        pos = text.find(ch, pos)
        if pos == -1:
            return None
        if last != -1:
            gaps += pos - last - 1
        last = pos
        pos += 1
    return max(1, 300 - gaps)


def match_score(words, app):
    name = app["name"].lower()
    hay = " ".join([name, app["generic"].lower(), app["keywords"].lower(),
                    app["argv"][0].lower(), CATS[app["cat"]][5]])
    total = 0
    for w in words:
        s = word_score(w, name)
        if s is not None:
            s += 500
        else:
            s = word_score(w, hay)
            if s is None:
                return None
        total += s
    return total


def filter_apps(apps, query, hist):
    words = query.lower().split()
    if not words:
        return sorted(apps, key=lambda a: (-hist.get(a["name"], 0), a["name"].lower()))
    scored = []
    for a in apps:
        s = match_score(words, a)
        if s is not None:
            s += min(hist.get(a["name"], 0), 30) * 20
            scored.append((-s, a["name"].lower(), a))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [t[2] for t in scored]


def match_positions(words, name):
    low, pos = name.lower(), set()
    for w in words:
        i = low.find(w)
        if i != -1:
            pos.update(range(i, i + len(w)))
            continue
        p, tmp = 0, []
        for ch in w:
            p = low.find(ch, p)
            if p == -1:
                tmp = []
                break
            tmp.append(p)
            p += 1
        pos.update(tmp)
    return pos


# --------------------------------------------------------------------------
# Launching
# --------------------------------------------------------------------------
def launch(argv, terminal=False, cwd=None):
    if terminal:
        argv = [TERMINAL, "-e"] + argv
    subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
        cwd=cwd if cwd and os.path.isdir(cwd) else str(Path.home()),
    )


# --------------------------------------------------------------------------
# Colours
# --------------------------------------------------------------------------
def init_colors():
    curses.use_default_colors()
    wide = curses.COLORS >= 256

    def c(a, b):
        return a if wide else b

    sel_bg = c(237, curses.COLOR_BLUE)
    P, n = {}, [0]

    def pair(name, fg, bg, extra=0):
        n[0] += 1
        curses.init_pair(n[0], fg, bg)
        P[name] = curses.color_pair(n[0]) | extra

    pair("text", c(252, 7), -1)
    pair("dim", c(243, 7), -1, 0 if wide else curses.A_DIM)
    pair("border", c(240, 7), -1, 0 if wide else curses.A_DIM)
    pair("accent", c(111, curses.COLOR_CYAN), -1, curses.A_BOLD)
    pair("match", c(215, curses.COLOR_YELLOW), -1, curses.A_BOLD)
    pair("s_text", c(255, 7), sel_bg, curses.A_BOLD)
    pair("s_dim", c(246, 7), sel_bg)
    pair("s_accent", c(111, curses.COLOR_CYAN), sel_bg, curses.A_BOLD)
    pair("s_match", c(215, curses.COLOR_YELLOW), sel_bg, curses.A_BOLD)
    for i, cat in enumerate(CATS):
        pair(f"cat{i}", c(cat[3], cat[4]), -1, curses.A_BOLD)
        pair(f"scat{i}", c(cat[3], cat[4]), sel_bg, curses.A_BOLD)
    return P


# --------------------------------------------------------------------------
# UI
# --------------------------------------------------------------------------
def run(scr, apps, hist):
    curses.curs_set(1)
    P = init_colors()
    query, sel, top = "", 0, 0

    search_icon = "\uf002 " if USE_ICONS else "/"
    title_icon = "\uf135 " if USE_ICONS else ""
    title = f" {title_icon}Launcher "

    while True:
        h, w = scr.getmaxyx()

        def put(y, x, s, a=0):
            if y < 0 or y >= h or x < 0 or x >= w:
                return
            try:
                scr.addstr(y, x, s[: w - x], a)
            except curses.error:
                pass

        scr.erase()
        if h < 8 or w < 30:
            put(0, 0, "window too small", P["text"])
            scr.refresh()
            key = scr.get_wch()
            if key in ("\x1b", "\x03"):
                return None
            continue

        list_h = h - 4
        results = filter_apps(apps, query, hist)
        n = len(results)
        sel = max(0, min(sel, n - 1))
        if sel < top:
            top = sel
        elif sel >= top + list_h:
            top = sel - list_h + 1
        top = max(0, min(top, max(0, n - list_h)))

        B = P["border"]

        # ---- frame -------------------------------------------------------
        put(0, 0, "\u256d\u2500 ", B)
        put(0, 2, title, P["accent"])
        fill = max(0, w - 3 - len(title))
        put(0, 2 + len(title), "\u2500 " * fill + "\u256e ", B)
        for y in range(1, h - 1):
            put(y, 0, "\u2502 ", B)
            put(y, w - 1, "\u2502 ", B)
        put(2, 0, "\u251c " + "\u2500 " * (w - 2) + "\u2524 ", B)

        # ---- search row --------------------------------------------------
        put(1, 2, search_icon, P["accent"])
        room = w - 8
        shown = query[-room:] if room > 0 else ""
        if query:
            put(1, 5, shown, P["text"])
        else:
            put(1, 5, "Type to search\u2026 ", P["dim"])

        # ---- list --------------------------------------------------------
        words = query.lower().split()
        if n == 0:
            msg = f"No matches \u2014 \u23ce runs \u201c{query}\u201d" if query else "No applications found"
            put(3 + list_h // 2, max(2, (w - len(msg)) // 2), msg, P["dim"])

        for r in range(list_h):
            i = top + r
            y = 3 + r
            if i >= n:
                break
            a = results[i]
            is_sel = i == sel
            p = (lambda k: P["s_" + k]) if is_sel else (lambda k: P[k])

            if is_sel:
                put(y, 1, " " * (w - 2), P["s_text"])
                put(y, 1, "\u258c ", P["s_accent"])
            put(y, 3, a["glyph"], P[("scat" if is_sel else "cat") + str(a["cat"])])

            tag = CATS[a["cat"]][5]
            tag_x = w - 3 - len(tag)
            name_x = 6
            name = a["name"][: max(0, tag_x - name_x - 2)]
            pos = match_positions(words, name) if words else ()
            for k, ch in enumerate(name):
                put(y, name_x + k, ch, p("match") if k in pos else p("text"))

            cx = name_x + len(name) + 2
            extra = a["generic"] or a["comment"]
            space = tag_x - cx - 1
            if extra and space > 6:
                put(y, cx, extra[:space], p("dim"))
            put(y, tag_x, tag, P[("scat" if is_sel else "cat") + str(a["cat"])])

        # ---- scrollbar ---------------------------------------------------
        if n > list_h:
            thumb = max(1, list_h * list_h // n)
            tpos = top * (list_h - thumb) // max(1, n - list_h)
            for r in range(list_h):
                if tpos <= r < tpos + thumb:
                    put(3 + r, w - 1, "\u2503", P["accent"])

        # ---- footer ------------------------------------------------------
        hints = " \u2191\u2193 move \u00b7 \u23ce launch \u00b7 esc quit "
        right = f" {sel + 1 if n else 0}/{n} "
        fill = w - 4 - len(hints) - len(right)
        if fill < 0:
            hints, fill = "", w - 4 - len(right)
        put(h - 1, 0, "\u2570\u2500", B)
        put(h - 1, 2, hints, P["dim"])
        put(h - 1, 2 + len(hints), "\u2500" * max(0, fill), B)
        put(h - 1, 2 + len(hints) + max(0, fill), right, P["accent"])
        put(h - 1, w - 2, "\u2500\u256f", B)

        scr.move(1, min(5 + len(shown), w - 2))
        scr.refresh()

        # ---- input -------------------------------------------------------
        key = scr.get_wch()
        if key in ("\x1b", "\x03"):
            return None
        elif key in ("\n", "\r", curses.KEY_ENTER):
            if n:
                a = results[sel]
                return {"argv": a["argv"], "terminal": a["terminal"], "path": a["path"], "name": a["name"]}
            if query.strip():
                try:
                    argv = shlex.split(query)
                except ValueError:
                    argv = query.split()
                return {"argv": argv, "terminal": False, "path": None, "name": None}
        elif key in (curses.KEY_UP, "\x10"):
            sel = max(0, sel - 1)
        elif key in (curses.KEY_DOWN, "\x0e"):
            sel = min(max(0, n - 1), sel + 1)
        elif key == curses.KEY_PPAGE:
            sel = max(0, sel - list_h)
        elif key == curses.KEY_NPAGE:
            sel = min(max(0, n - 1), sel + list_h)
        elif key == curses.KEY_HOME:
            sel = 0
        elif key == curses.KEY_END:
            sel = max(0, n - 1)
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            query, sel, top = query[:-1], 0, 0
        elif key == "\x15":  # Ctrl-u
            query, sel, top = "", 0, 0
        elif key == "\x17":  # Ctrl-w
            query, sel, top = re.sub(r"\S*\s*$", "", query), 0, 0
        elif isinstance(key, str) and key.isprintable():
            query, sel, top = query + key, 0, 0


def main():
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")

    apps, hist = load_apps(), load_hist()
    try:
        choice = curses.wrapper(run, apps, hist)
    except KeyboardInterrupt:
        choice = None

    if choice and choice["argv"]:
        try:
            launch(choice["argv"], choice["terminal"], choice["path"])
            if choice["name"]:
                save_hist(hist, choice["name"])
        except (OSError, ValueError) as e:
            print(f"launcher: failed to run {choice['argv'][0]}: {e}", file=sys.stderr)
            input("Press Enter to close...")
            sys.exit(1)


if __name__ == "__main__":
    main()
