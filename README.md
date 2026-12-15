<div align="center">

# marwatoo/dwm-ipc-qs

**A personalized build of [dwm](https://dwm.suckless.org) 6.8 with a full IPC interface and first-class [Quickshell](https://quickshell.org) integration**

*Gaps · RTL/Arabic support · Fibonacci & i3 layouts · Scratchpads · dwm-ipc (v1.5.7) · External Quickshell bar mode*

![C](https://img.shields.io/badge/language-C-blue?style=flat-square)
![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)
![dwm](https://img.shields.io/badge/based%20on-dwm%206.8-black?style=flat-square)
![dwm-ipc](https://img.shields.io/badge/dwm--ipc-v1.5.7-orange?style=flat-square)
![Quickshell](https://img.shields.io/badge/Quickshell-integration-8be9fd?style=flat-square)

![dwm screenshot](dwm.png)

![Desktop screenshot](screen.png)

</div>

---

## About

This is my personal fork of **dwm**, patched by hand and with the help of AI to fit my daily workflow: Arabic/RTL text support, gaps, custom stack rotation, scratchpads, and several quality-of-life tweaks that vanilla dwm doesn't ship with.

This version adds two big pieces on top of that:

1. **The [dwm-ipc](https://github.com/mihirlad55/dwm-ipc/releases) patch (v1.5.7)** by mihirlad55 — a Unix-socket IPC interface that lets external programs query dwm's state (tags, layouts, monitors, clients), run commands, and subscribe to events. It ships with the `dwm-msg` command-line client.
2. **Quickshell integration** *(AI-assisted)* — a compile-time switch (`quickbar`) that turns off dwm's built-in bar and systray, and lets an external [Quickshell](https://quickshell.org) shell own the screen edge. dwm never tiles Quickshell's windows, reserves screen space from the bar's `_NET_WM_STRUT(_PARTIAL)`, and hands keyboard focus to Quickshell popups, menus and launchers while they are open.

Together they let a Quickshell config work as a full desktop shell (bar, dock, launcher, power menu, notifications, panels, OSDs) driven by dwm's live tag/layout state, while dwm stays a tiny, fast window manager.

It's not meant to be a general-purpose distribution — it's tuned for my machine, my fonts and my keybindings — but everything below is documented so you (or future me) can understand exactly what changed and why.

> **Note:** the Quickshell integration code (the `quickbar` logic in `dwm.c`) was written with AI assistance. The IPC code (`ipc.c`, `ipc.h`, `IPCClient.c`, `IPCClient.h`, `yajl_dumps.c`, `yajl_dumps.h`, `dwm-msg.c`) comes from the upstream dwm-ipc patch.

---

## Table of Contents

- [Features](#features)
- [Requirements](#requirements)
- [Installation (Debian 13)](#installation-debian-13)
- [Running dwm](#running-dwm)
- [IPC (dwm-ipc v1.5.7)](#ipc-dwm-ipc-v157)
  - [What the patch adds](#what-the-patch-adds)
  - [Querying state](#querying-state)
  - [Running commands](#running-commands)
  - [Subscribing to events](#subscribing-to-events)
  - [Protocol overview](#protocol-overview)
  - [Adding your own IPC commands](#adding-your-own-ipc-commands)
- [Quickshell Integration (AI-assisted)](#quickshell-integration-ai-assisted)
  - [Enabling it](#enabling-it)
  - [How it works](#how-it-works)
  - [Quickshell side: reading dwm state](#quickshell-side-reading-dwm-state)
  - [Quickshell side: driving the shell from dwm keybindings](#quickshell-side-driving-the-shell-from-dwm-keybindings)
  - [Using dwm's built-in bar instead](#using-dwms-built-in-bar-instead)
  - [Troubleshooting](#troubleshooting)
- [Configuration](#configuration)
- [Keybindings](#keybindings)
- [Mouse Bindings](#mouse-bindings)
- [Repository Layout](#repository-layout)
- [Companion Tools / Ecosystem](#companion-tools--ecosystem)
- [Credits](#credits)
- [License](#license)

---

## Features

Every item below was verified directly against the source (`dwm.c`, `drw.c`, `config.h`). Items marked **AI-assisted** are original modifications written for this build rather than ported from suckless.org's patch list.

### IPC & External Shell

| Feature | Description |
|---|---|
| **dwm-ipc v1.5.7** | Unix-socket IPC (default `/tmp/dwm.sock`) with `get_monitors`, `get_tags`, `get_layouts`, `get_dwm_client`, `run_command` and `subscribe`, plus the `dwm-msg` client. Integrated into dwm's main loop through epoll. |
| **`setlayoutsafe`** | An IPC command that sets a layout by address, but only after checking that the pointer is one of the entries in `layouts[]` (or null), so a bad value from a client can't crash dwm. |
| **Quickshell bar mode** (AI-assisted) | `quickbar = 1` hides dwm's bar and systray, never manages windows that belong to Quickshell, reserves space from the external bar's struts, and manages keyboard focus for Quickshell popups. See [Quickshell Integration](#quickshell-integration-ai-assisted). |

### Layout & Window Management

| Feature | Description |
|---|---|
| **Gaps (`gappx`)** | Configurable pixel gaps between tiled windows, tracked per-monitor via `m->gappx`. |
| **Pertag** | Each tag remembers its own layout, `mfact`, and `nmaster` independently (`struct Pertag`). |
| **Fibonacci layouts** | `dwindle` and `spiral` arrangements on top of the stock `tile`/`monocle`/floating layouts. |
| **i3 layout** (AI-assisted) | `i3layout` arrangement. |
| **Rotate Stack** (AI-assisted) | `rotatestack()` cycles the tiled client order forward/backward (`MOD+s` / `MOD+d`), built on custom `enqueue()`, `enqueuestack()` and `prepend()` helpers. |
| **Shift View / Shift Tag** | `shiftview()` / `shifttag()` cycle to the adjacent tag or move a client to it (`MOD+←/→`, `MOD+SHIFT+←/→`). Also exposed over IPC. Scratchpad-aware: the hidden scratchpad bit is ignored when shifting. |
| **Aspect Resize** (AI-assisted) | `aspectresize()` resizes the focused floating window while preserving its aspect ratio (`MOD+CTRL+h/l`). |
| **Lock Fullscreen** | `lockfullscreen` keeps focus pinned to a fullscreen client. |
| **Focus on Wheel toggle** | `focusonwheel` lets you disable focus-follows-scroll on mouse-wheel events. |
| **Scratchpads** (AI-assisted) | Up to six toggleable floating `st` windows defined in the `scratchpads[]` array and handled by `togglescratch()`. Each is matched by its window title, centered and floated on spawn, and lives on its own hidden pseudo-tag bit above the real tags (`SCRATCHTAG(i)` / `SCRATCHMASK`). Pressing the key spawns the scratchpad if it isn't running, otherwise shows/hides it; only one is visible at a time. The tag-handling code masks these pseudo-tag bits out so they never get rotated into a real tag. A compile-time check ensures tags + scratchpads fit in 31 bits. |

### Bar & Visuals (when `quickbar = 0`)

| Feature | Description |
|---|---|
| **System Tray** | Full systray (`Systray` struct, `updatesystray()`, XEMBED) with `systraypinning`, `systrayonleft`, `systrayspacing`. |
| **Bar Padding** | `vertpad` / `sidepad` add breathing room around the bar. |
| **Colored / Scriptable Status Bar** | `drawstatusbar()` renders the status text with custom drawing logic. Status text is fed by [marwatoo/slstatus](https://github.com/marwatoo/slstatus) or [marwatoo/dwmblocks](https://github.com/marwatoo/dwmblocks). |
| **Underline Tags** (AI-assisted) | Selected, occupied and urgent tags get an underline accent (`ulinestroke`, `ulinevoffset`, `SchemeTagUnderline`, `SchemeTagUrgUnderline`, `SchemeTagUnderlineSel`). Scratchpad pseudo-tag bits are never drawn. |
| **Extended Color Schemes** | `SchemeTitle`, `SchemeTag`, `SchemeTagSel`, `SchemeTagUrg`, `SchemeTagEmpty` for independent tag/title styling. |
| **Multiple Theme Palettes** | Dracula and Vimix Dark palettes defined in `config.h`, swappable via the `colors[]` mapping. The active theme is Vimix Dark. |

With `quickbar = 1` none of this is drawn — dwm's bar and systray are disabled and Quickshell takes over.

### Internationalization

| Feature | Description |
|---|---|
| **RTL / Arabic Text Rendering** (AI-assisted) | `apply_fribidi()` runs bar text through **FriBidi** (`fribidi_log2vis`) before rendering so Arabic and other RTL scripts display correctly. Paired with `Noto Sans Arabic` and an emoji fallback font. |

### System / Session

| Feature | Description |
|---|---|
| **Autostart** | `autostart[]` (`config.h`) is executed on startup via `autostart_exec()`; every spawned PID is tracked and killed cleanly when dwm exits. This build runs a single entry, `~/.config/dwm/start.sh`. |

---

## Requirements

Tested on **Debian 13 (trixie)** with X11. Everything is configured at compile time (`config.h`), so you need the build tools; the runtime programs below are what the keybindings and the autostart script call.

| | Packages (Debian 13) |
|---|---|
| **Build** | `build-essential` `libx11-dev` `libxinerama-dev` `libxft-dev` `libfreetype-dev` `libfribidi-dev` `libyajl-dev` |
| **X session** | `xorg` `xinit` (or a display manager such as `lightdm` / `sddm`) |
| **Quickshell mode** | [Quickshell](https://quickshell.org) (`qs`) with a config such as [victoria-shell](https://github.com/marwatoo/victoria-shell) |

`libfreetype-dev` is the Debian 13 name (older releases: `libfreetype6-dev`). The build was checked with exactly this list: `make` produces both `dwm` and `dwm-msg` with no errors.

## Installation (Debian 13)

### 1. Build dependencies

```bash
sudo apt update
sudo apt install build-essential libx11-dev libxinerama-dev libxft-dev \
                 libfreetype-dev libfribidi-dev libyajl-dev
```

### 2. Get the source, build and install

```bash
git clone https://github.com/marwatoo/dwm-ipc-qs.git
cd dwm-ipc-qs
sudo make clean install
```

This installs to `/usr/bin` (see `PREFIX` in `config.mk`):

- `dwm`: the window manager
- `dwm-msg`: the IPC command-line client (Quickshell configs like victoria-shell call it)
- `dwm.1`: the man page

`config.mk` expects the headers in `/usr/include/yajl`, `/usr/include/fribidi` and `/usr/include/freetype2`, which is where Debian puts them. `config.h` is committed and used directly. Every change to it needs `sudo make clean install` and a dwm restart: there is no quit keybinding, so run `dwm-msg run_command quit` (or log out) and start dwm again.

### 3. Runtime packages

What the keybindings and the autostart script use. The first block is the base; the rest is optional.

```bash
# base: X session, the tools the shell shells out to, notifications, polkit, compositor, screenshots
sudo apt install xorg xinit x11-utils x11-xkb-utils x11-xserver-utils \
                 picom lxpolkit flameshot libnotify-bin network-manager \
                 python3 jq brightnessctl pulseaudio-utils wireplumber

# fonts used by config.h (see step 4 for the Nerd Font)
sudo apt install fonts-symbola fonts-noto-core

# apps bound to keys / used by rules (swap for your own)
sudo apt install stterm xfce4-terminal thunar rofi nitrogen lxappearance
```

| Package | Why |
|---|---|
| `xorg`, `xinit` | X server and `startx` |
| `x11-utils` | `xprop`: the shell reads window classes with it |
| `x11-xkb-utils` | `setxkbmap`: keyboard layouts |
| `x11-xserver-utils` | `xset` (bell off) and `xrandr` |
| `picom` | compositor (transparency, shadows, animations) |
| `lxpolkit` | polkit agent for privileged dialogs |
| `flameshot` | `Print` key |
| `libnotify-bin`, `network-manager` | `notify-send`, `nmcli`: used by Quickshell shells |
| `python3`, `jq` | helper scripts, reading `dwm-msg` JSON |
| `brightnessctl`, `pulseaudio-utils` | fallbacks for the brightness / volume keys (`pactl`) when Quickshell is not running |
| `fonts-symbola`, `fonts-noto-core` | emoji fallback and Noto Sans Arabic for RTL text |
| `stterm`, `xfce4-terminal` | terminals bound to `MOD+Return` and `MOD+Alt+Return` |
| `thunar`, `rofi`, `nitrogen`, `lxappearance` | file manager, menus, wallpaper, GTK theme (only if you use them) |

Not in a default Debian 13 install, so get them from their own sites (or check `apt policy <name>`): **Quickshell**, **Ghostty**, **Superfile** (`spf`), **Brave**, **Obsidian**, **VS Code**, **`glow`**, **`xed`** and **libinput-gestures**. The keybindings that launch them simply do nothing if the program is missing.

> **Quickshell on Debian 13.** It is packaged in Debian unstable/testing but not in trixie stable. Check `apt policy quickshell`; if there is no candidate, build it from source following Quickshell's [BUILD.md](https://git.outfoxxed.me/quickshell/quickshell/src/branch/master/BUILD.md). If you use the community [butterrepo](https://justaguy.dev/drew/butterrepo) APT repository for Debian 13, check there first.

### 4. Nerd Font

`config.h` asks for **`JetBrainsMonoNL NFP`** (JetBrainsMono *NL* Nerd Font *Propo*: no ligatures, proportional icons), then Symbola, then Noto Sans Arabic. Debian has no package for it:

```bash
mkdir -p ~/.local/share/fonts && cd ~/.local/share/fonts
curl -LO https://github.com/ryanoasis/nerd-fonts/releases/latest/download/JetBrainsMono.zip
unzip -o JetBrainsMono.zip && rm JetBrainsMono.zip
fc-cache -fv
fc-list | grep -i "JetBrainsMonoNL NFP"      # should list the font
```

### 5. Start dwm

Pick one:

- **`startx`**: put `exec dwm` in `~/.xinitrc`.
- **Display manager** (LightDM, SDDM, GDM...): create `/usr/share/xsessions/dwm.desktop` and choose *dwm* at the login screen:

```bash
sudo tee /usr/share/xsessions/dwm.desktop >/dev/null <<'EOF'
[Desktop Entry]
Name=dwm
Comment=Dynamic window manager (dwm-ipc-qs)
Exec=dwm
Type=Application
EOF
```

## Running dwm

To launch with `startx`, put this in `~/.xinitrc` (see [Start dwm](#5-start-dwm) for a display manager):

```bash
exec dwm
```

To target a specific display:

```bash
DISPLAY=foo.bar:1 exec dwm
```

dwm then runs `~/.config/dwm/start.sh` through `autostart[]`. That script is where you start your compositor, wallpaper, polkit agent and — with `quickbar = 1` — Quickshell itself.

### Autostart script (`start.sh`)

Put it at `~/.config/dwm/start.sh` and make it executable:

```bash
mkdir -p ~/.config/dwm
$EDITOR ~/.config/dwm/start.sh
chmod +x ~/.config/dwm/start.sh
```

The [victoria-shell](https://github.com/marwatoo/victoria-shell) repository ships a ready-made `dwm/start.sh` (and a matching `dwm/config.h`); copy it to `~/.config/dwm/start.sh`. A minimal example for the Quickshell setup (adjust to taste):

```bash
#!/bin/sh
picom --config ~/.config/picom/dwm.conf &
setxkbmap -option grp:caps_toggle fr,ma &
xset b off &
lxpolkit &
qs -c victoria-shell &     # the Quickshell shell (bar, launcher, notifications, ...)
```

Because Quickshell can provide the tray, notifications, volume/brightness OSD, clipboard and so on, most of the applets that a plain dwm setup needs (see [Companion Tools](#companion-tools--ecosystem)) become optional.

---

## IPC (dwm-ipc v1.5.7)

### What the patch adds

This build includes [**dwm-ipc v1.5.7**](https://github.com/mihirlad55/dwm-ipc/releases) by [mihirlad55](https://github.com/mihirlad55). It adds a Unix-domain socket server inside dwm's main loop (epoll-based) so that any program can talk to dwm: status bars, scripts, shells, and so on.

- **Socket path:** `/tmp/dwm.sock` (set by `ipcsockpath` in `config.h`)
- **Client:** `dwm-msg` (built and installed together with dwm)
- **Encoding:** JSON replies (via libyajl)

Files added by the patch: `ipc.c`, `ipc.h`, `IPCClient.c`, `IPCClient.h`, `yajl_dumps.c`, `yajl_dumps.h`, `dwm-msg.c`, plus small helpers in `util.c` / `util.h`.

### Querying state

```bash
dwm-msg get_monitors              # monitors, their geometry, selected tag set, layout, clients
dwm-msg get_tags                  # list of tags (names and bitmasks)
dwm-msg get_layouts               # list of layouts (symbol + address)
dwm-msg get_dwm_client <window>   # properties of one client, by X window id
```

Replies are JSON, so they pipe nicely into `jq`:

```bash
dwm-msg get_tags | jq .
```

### Running commands

```bash
dwm-msg run_command <name> [args...]
```

Commands available in this build (the `ipccommands[]` table in `config.h`):

| Command | Argument | Description |
|---|---|---|
| `view` | uint (tag bitmask) | View the given tag(s). |
| `toggleview` | uint (tag bitmask) | Toggle tag(s) in the current view. |
| `tag` | uint (tag bitmask) | Move the focused client to the given tag(s). |
| `toggletag` | uint (tag bitmask) | Toggle tag(s) on the focused client. |
| `tagmon` | uint | Send the focused client to another monitor. |
| `focusmon` | int | Focus the next/previous monitor. |
| `focusstack` | int | Focus the next (`+1`) / previous (`-1`) window. |
| `zoom` | — | Swap the focused window with the master. |
| `incnmaster` | int | Increase/decrease the number of master windows. |
| `killclient` | int | Close the focused window. |
| `togglefloating` | — | Toggle floating on the focused window. |
| `setmfact` | float | Change the master area size (e.g. `0.05`, `-0.05`). |
| `setlayoutsafe` | pointer | Set the layout by address, validated against `layouts[]`. |
| `shiftview` | int | Move the view to the adjacent tag (`+1` / `-1`). |
| `shifttag` | int | Move the focused client to the adjacent tag. |
| `quit` | — | Quit dwm. |

**Tag arguments are bitmasks**, not indices: tag *n* (1-based) is `1 << (n-1)`.

```bash
dwm-msg run_command view 1        # tag 1
dwm-msg run_command view 4        # tag 3
dwm-msg run_command tag 512       # move focused window to tag 10
dwm-msg run_command shiftview 1   # next tag
dwm-msg run_command focusstack -1
dwm-msg run_command setmfact 0.05
```

To set a layout from outside dwm, take the layout's `address` from `get_layouts` and pass it to `setlayoutsafe`:

```bash
dwm-msg get_layouts
dwm-msg run_command setlayoutsafe <address>
```

### Subscribing to events

`dwm-msg subscribe` keeps the connection open and prints an event each time something changes — this is how a shell keeps its tag/layout/title display in sync without polling.

```bash
dwm-msg subscribe tag_change_event layout_change_event
```

| Event | Fired when |
|---|---|
| `tag_change_event` | The selected tags (or tag occupancy/urgency) of a monitor change. |
| `client_focus_change_event` | The focused client changes. |
| `layout_change_event` | A monitor's layout changes. |
| `monitor_focus_change_event` | Focus moves to another monitor. |
| `focused_title_change_event` | The title of the focused window changes. |
| `focused_state_change_event` | The focused window's state changes (e.g. floating, fullscreen, urgent). |

Add `--ignore-reply` to silence the replies to `run_command`/`subscribe`.

### Protocol overview

Every message is a packed header followed by a JSON payload:

```
| "DWM-IPC" (7 bytes) | payload size (uint32) | message type (uint8) | payload ... |
```

| Type | Name |
|---|---|
| 0 | `IPC_TYPE_RUN_COMMAND` |
| 1 | `IPC_TYPE_GET_MONITORS` |
| 2 | `IPC_TYPE_GET_TAGS` |
| 3 | `IPC_TYPE_GET_LAYOUTS` |
| 4 | `IPC_TYPE_GET_DWM_CLIENT` |
| 5 | `IPC_TYPE_SUBSCRIBE` |
| 6 | `IPC_TYPE_EVENT` |

You can speak this protocol directly from any language that can open a Unix socket — `dwm-msg.c` is a compact reference implementation. For the full upstream documentation see the [dwm-ipc project](https://github.com/mihirlad55/dwm-ipc).

### Adding your own IPC commands

Any function with the signature `void fn(const Arg *)` can be exposed. Declare it in `ipccommands[]` in `config.h`:

```c
static IPCCommand ipccommands[] = {
  IPCCOMMAND( view,        1, {ARG_TYPE_UINT}  ),
  IPCCOMMAND( setmfact,    1, {ARG_TYPE_FLOAT} ),
  IPCCOMMAND( togglebar,   1, {ARG_TYPE_NONE}  ),   /* example */
};
```

The second field is the number of arguments; the third is the list of argument types (`ARG_TYPE_NONE`, `ARG_TYPE_UINT`, `ARG_TYPE_SINT`, `ARG_TYPE_FLOAT`, `ARG_TYPE_PTR`, `ARG_TYPE_STR`). Rebuild and run it with `dwm-msg run_command <name> ...`.

---

## Quickshell Integration (AI-assisted)

> The `quickbar` code in `dwm.c` was written with AI assistance and tested on my own setup (Debian 13, X11). It works well for me, but treat it as experimental and please open an issue if something misbehaves with your Quickshell config.

### Enabling it

All switches are in `config.h`:

```c
/* Quickshell bar */
static const int   quickbar      = 1;          /* 1: hide dwm's bar + systray, let Quickshell own the screen edge */
static const int   quickbarsize  = 0;          /* 0: reserve space from the bar's _NET_WM_STRUT(_PARTIAL);
                                                  >0: reserve this many px on the topbar edge instead */
static const char *quickbarclass = "quickshell"; /* windows whose WM_CLASS contains this are never managed */
```

| Option | Value | Effect |
|---|---|---|
| `quickbar` | `1` | Quickshell mode. dwm's bar is moved off-screen, the systray is disabled, `togglebar` does nothing. |
| `quickbar` | `0` | Normal dwm: built-in bar and systray. |
| `quickbarsize` | `0` | Work area is computed from the struts that Quickshell windows advertise. |
| `quickbarsize` | `N > 0` | Fixed `N` px reserved at the top (or bottom if `topbar = 0`), ignoring struts. |
| `quickbarclass` | string | Case-insensitive match against a window's `WM_CLASS` class **and** instance name. |

Rebuild with `sudo make clean install` after changing them.

### How it works

When `quickbar = 1`, dwm treats Quickshell as part of the desktop rather than as ordinary clients:

- **Never tiled.** A window is considered an external-shell window if its `WM_CLASS` contains `quickbarclass` (default `quickshell`), or if its `_NET_WM_WINDOW_TYPE` is one of *desktop, dock, notification, tooltip, popup menu, dropdown menu*. These windows are not managed: no borders, no tags, no tiling, no gaps.
- **Adopted instead.** dwm maps such a window itself (it holds `SubstructureRedirect`) and tracks it in a small table (up to 64 windows). Desktop-type windows are lowered; everything else is raised, so a popup that opens later lands above an older one.
- **Screen space from struts.** dwm reads `_NET_WM_STRUT_PARTIAL` (falling back to `_NET_WM_STRUT`) from adopted windows, clips the reservation to each monitor, and shrinks the tiling area accordingly. It updates live when a strut changes or a bar window disappears, re-tiling only if the work area actually moved. Set `quickbarsize` if you'd rather hard-code the reservation.
- **Keyboard focus for popups.** A newly adopted window that wants the keyboard — it sets the `input` hint, or it's a full-monitor overlay — becomes the keyboard owner. While it is open no other window can steal focus; when it closes, focus returns to the previously selected client. Bars (windows with a strut), notifications, tooltips and desktop windows never take the keyboard.
- **No dwm bar drawing.** The bar window stays off-screen and `drawbar()` and all systray code are skipped, so there's no duplicate bar or tray.
- **Live state over IPC.** Quickshell reads tags, layouts, monitors and the focused window title through the [IPC interface](#ipc-dwm-ipc-v157), and can switch tags/layouts by sending commands back.

### Quickshell side: reading dwm state

Quickshell can use `dwm-msg` through a `Process`, or open `/tmp/dwm.sock` directly and speak the [protocol](#protocol-overview). A minimal sketch using `dwm-msg` (adapt to your own config structure):

```qml
import Quickshell
import Quickshell.Io

Scope {
    // initial state
    Process {
        id: tagsProc
        command: ["dwm-msg", "get_tags"]
        running: true
        stdout: StdioCollector {
            onStreamFinished: console.log("tags:", text)   // parse with JSON.parse(text)
        }
    }

    // live updates, no polling
    Process {
        command: ["dwm-msg", "subscribe", "tag_change_event", "layout_change_event",
                  "client_focus_change_event", "focused_title_change_event"]
        running: true
        stdout: SplitParser {
            onRead: data => console.log("event:", data)    // JSON.parse(data) and update your models
        }
    }
}
```

To act on a click in the bar:

```qml
Process { id: viewProc }
function viewTag(n) {                 // n is 1-based
    viewProc.command = ["dwm-msg", "run_command", "view", String(1 << (n - 1))]
    viewProc.running = true
}
```

Layouts work the same way: read the list from `get_layouts`, then send the chosen entry's address to `setlayoutsafe`.

### Quickshell side: driving the shell from dwm keybindings

dwm triggers Quickshell features through Quickshell's own IPC (`IpcHandler`). The keybindings in `config.h` call:

```bash
qs -c victoria-shell ipc call <target> <function> [args]
```

`victoria-shell` is the name of my Quickshell config directory (`~/.config/quickshell/victoria-shell`); **change it to yours** in `config.h`. The targets used by this build:

| Keybinding | Command |
|---|---|
| `MOD+q` | `ipc call launcher toggle` |
| `MOD+l` | `ipc call power toggle` |
| `MOD+CTRL+a` | `ipc call panel toggle hotkeys` |
| `MOD+CTRL+e` | `ipc call panel toggle files` |
| `MOD+CTRL+z` | `ipc call panel toggle emoji` |
| `MOD+v` | `ipc call panel toggle yt` |
| `MOD+CTRL+w` | `ipc call browsers toggle` |
| Volume up/down/mute, mic mute | `ipc call audio up|down|mute|micmute` |
| Brightness up/down | `ipc call brightness up|down` |

The volume, brightness and mute keys fall back to `pactl` / `brightnessctl` when Quickshell isn't running (`qs ... || pactl ...`), so the hardware keys keep working in a bare dwm session.

### Using dwm's built-in bar instead

Set `quickbar = 0` and rebuild. dwm then draws its own bar and systray, `MOD+r` toggles the bar again, and Quickshell windows are treated like any other client unless you stop Quickshell. The IPC interface is independent of this switch and always available.

### Troubleshooting

- **Quickshell windows get tiled / have borders.** Check that `quickbar = 1`, and that the window's `WM_CLASS` contains `quickbarclass` (`xprop WM_CLASS`, then click the window) or that it uses a dock/popup/notification/tooltip window type.
- **Windows overlap the bar, or there's an empty gap.** The bar window must advertise a strut. Check with `xprop _NET_WM_STRUT_PARTIAL` on it, or set `quickbarsize` to a fixed number of pixels.
- **A popup can't receive keyboard input.** It must set the input hint or cover a whole monitor to be treated as a keyboard owner. Bars, notifications and tooltips intentionally never get it.
- **`dwm-msg` says "Failed to connect to socket".** dwm isn't running, or `ipcsockpath` doesn't match `/tmp/dwm.sock` (`dwm-msg` uses that default).
- **`ipc call` from a keybinding does nothing.** Make sure the config name after `-c` matches your Quickshell config, and that Quickshell is already running (check `qs -c <name> ipc show`).

---

## Configuration

All configuration lives in `config.h` and is applied at compile time:

```bash
sudo make clean install
```

Key sections:

- **`ipcsockpath`** — path of the IPC socket (default `/tmp/dwm.sock`).
- **`quickbar` / `quickbarsize` / `quickbarclass`** — Quickshell mode, see [above](#enabling-it).
- **`ipccommands[]`** — the commands exposed over IPC.
- **`fonts[]`** — font stack: `JetBrainsMonoNL NFP` (Nerd Font, no ligatures, Propo), Symbola (emoji), Noto Sans Arabic.
- **`colors[]`** — active theme; swap in the Dracula or Vimix palettes defined above it. (Only matters with `quickbar = 0`, as dwm's own bar isn't drawn otherwise; window borders still use it.)
- **`tags[]` / `mytags`** — tag labels and count (10 tags; `mytags` is used for tag box sizing).
- **`autostart[]`** — launches `~/.config/dwm/start.sh`.
- **`rules[]`** — per-application tag / floating / monitor placement. Defaults: browsers → tag 1, terminals → 2, file managers → 3, Gimp → 4, notes (Obsidian) → 5, Spotify → 6, chat (Telegram, Signal) → 7, editors (VS Code, Xed, Kate, ...) → 8, video (mpv, VLC, Celluloid, FreeTube) → 9, mail and calendar → 10. MEGAsync always floats.
- **`layouts[]`** — order and icons: `dwindle`, `tile`, `monocle`, floating, `spiral`, `i3layout`. The order matters: indices `0–5` are used by the `MOD+ALT+…` layout keys.
- **`scratchpads[]`** — window title + launch command for each scratchpad. To add one, define a name and `cmd` array, append it to `scratchpads[]`, and bind a key to `togglescratch` with `{.v = yourcmd }`. Several commands point at personal scripts under `/home/marwa/.config/dwm/` (`hotkeys/hotkeys.py`, `browsers.py`, `btui.py`, `emoji_tui.py`), and `MOD+Shift+e` / `MOD+Ctrl+x` call `~/.config/dwm/files.sh` / `nvim.sh`; **change these paths to your own home directory** or remove the entries.
- **`ulinestroke` / `ulinevoffset`** — tag underline thickness and offset.
- **`gappx`, `borderpx`, `mfact`, `nmaster`, `refreshrate`, `lockfullscreen`, `focusonwheel`** — the usual dwm tunables.

## Keybindings

<details>
<summary><b>Click to expand the full keybinding table</b></summary>

`MODKEY` = <kbd>Super</kbd> (Windows key)

**Windows & layout**

| Keys | Action |
|---|---|
| `MOD + Return` | Open terminal (`st`) |
| `MOD + SHIFT + Return` | Open secondary terminal (`ghostty`) |
| `MOD + ALT + Return` | Open fallback terminal (`xfce4-terminal`) |
| `MOD + CTRL + Return` | Toggle **Terminal** scratchpad |
| `MOD + r` | Toggle dwm bar (no effect when `quickbar = 1`) |
| `MOD + ←` / `→` | Shift view to adjacent tag |
| `MOD + SHIFT + ←` / `→` | Shift focused client to adjacent tag |
| `MOD + j` / `k` | Focus next / previous window |
| `MOD + h` / `g` | Decrease / increase master area size |
| `MOD + s` / `d` | Rotate stack backward / forward |
| `MOD + CTRL + j` / `k` | Increase / decrease number of masters |
| `MOD + CTRL + h` / `l` | Aspect-ratio resize (floating windows) |
| `MOD + Tab` | View previously selected tag |
| `MOD + ALT + c` | Kill focused client |
| `MOD + ALT + s / d / f / m / o / i` | Layout: dwindle / tile / monocle / floating / spiral / i3 |
| `MOD + SHIFT + Space` | Toggle floating |
| `F1`–`F10` | View tag 1–10 |
| `SHIFT + F1`–`F10` | Move client to tag 1–10 |

**Quickshell (via `qs -c victoria-shell ipc call …`)**

| Keys | Action |
|---|---|
| `MOD + q` | Launcher |
| `MOD + l` | Power menu |
| `MOD + CTRL + a` | Hotkeys panel |
| `MOD + CTRL + e` | Files panel |
| `MOD + CTRL + z` | Emoji panel |
| `MOD + v` | YouTube panel |
| `MOD + CTRL + w` | Browsers picker |
| `XF86AudioRaise/LowerVolume`, `XF86AudioMute`, `XF86AudioMicMute` | Volume / mute OSD (falls back to `pactl`) |
| `XF86MonBrightnessUp/Down` | Brightness OSD (falls back to `brightnessctl`) |

**Applications**

| Keys | Action |
|---|---|
| `MOD + w` | Browser (`brave-origin`) |
| `MOD + e` | File manager (`thunar ~`) |
| `MOD + SHIFT + e` | File search script (`~/.config/dwm/files.sh`) |
| `MOD + b` | Obsidian |
| `MOD + SHIFT + b` | Browse notes with `glow` in `st` |
| `MOD + u` | VS Code |
| `MOD + x` | `xed` |
| `MOD + CTRL + x` | Neovim script (`~/.config/dwm/nvim.sh`) |
| `Print` | Screenshot (`flameshot gui`) |

> **Scratchpads:** `config.h` defines six (Terminal, Hotkeys, Files, Browsers, Bluetooth, Emoji). Only **Terminal** has a `togglescratch` binding by default; the Hotkeys, Files, Browsers and Emoji keys now open the matching Quickshell panels instead. The others remain available if you bind them.

</details>

## Mouse Bindings

| Click | Action |
|---|---|
| Layout symbol — left / right | Cycle layout / monocle |
| Window title — middle | Zoom (swap with master) |
| Status text — middle | Open terminal |
| `MOD` + client — left drag | Move window |
| `MOD` + client — middle | Toggle floating |
| `MOD` + client — right drag | Resize window |
| `MOD` + wheel (client or root window) | Shift view to previous / next tag |
| Tag — left / right | View / toggle view |
| `MOD` + tag — left / right | Move window to tag / toggle tag on window |

(The bar-related bindings only apply when `quickbar = 0`.)

## Repository Layout

```
.
├── config.h          # User configuration (keys, rules, theme, IPC commands, quickbar switch)
├── config.mk         # Build-time configuration (paths, flags, yajl/fribidi)
├── Makefile          # Builds dwm and dwm-msg
├── dwm.c             # Core window manager + custom patches + Quickshell integration
├── drw.c / drw.h     # Drawing / font / color abstraction
├── ipc.c / ipc.h     # dwm-ipc: socket server and command dispatch
├── IPCClient.c / .h  # dwm-ipc: per-client connection handling
├── yajl_dumps.c / .h # dwm-ipc: JSON serialization of tags, layouts, monitors, clients
├── dwm-msg.c         # dwm-ipc: command-line client
├── transient.c       # Transient window helper
├── util.c / util.h   # Shared utilities (plus path helpers used by IPC)
├── dwm.1             # Man page
├── dwm.png           # Screenshot
└── screen.png        # Desktop screenshot
```

## Companion Tools / Ecosystem

With `quickbar = 1`, Quickshell can replace most of the applets below (tray, notifications, volume, clipboard, launcher, power menu). They're listed because they're what a plain-dwm session of this build uses, and what you need when `quickbar = 0`.

| Role | Tool |
|---|---|
| Shell / bar / launcher | [Quickshell](https://quickshell.org) (own config) |
| Status text (`quickbar = 0`) | [marwatoo/slstatus](https://github.com/marwatoo/slstatus), [marwatoo/dwmblocks](https://github.com/marwatoo/dwmblocks) (run only one) |
| Terminal | [marwatoo/st](https://github.com/marwatoo/st) (with the FriBidi Arabic patch), `ghostty`, `xfce4-terminal` |
| Compositor | `picom` |
| Wallpaper | `nitrogen` (or Quickshell) |
| Menus | `rofi` ([adi1090x/rofi](https://github.com/adi1090x/rofi) scripts) |
| File managers | `thunar`, [Superfile](https://superfile.dev/) |
| Screenshots | `flameshot` |
| Polkit agent | `lxpolkit` |
| Touchpad gestures | [libinput-gestures](https://github.com/bulletmark/libinput-gestures) |
| Fonts | JetBrainsMonoNL Nerd Font Propo, Symbola, Noto Sans Arabic |

On Debian 13 the install commands are in [Runtime packages](#3-runtime-packages). Quickshell, Superfile, Ghostty, libinput-gestures and the Nerd Font are not in the standard repos; follow their own install instructions (font: see [Nerd Font](#4-nerd-font)).

---

## Credits

- [suckless.org](https://dwm.suckless.org) — original dwm
- [**mihirlad55/dwm-ipc**](https://github.com/mihirlad55/dwm-ipc) — the IPC patch (v1.5.7), `dwm-msg`, and the protocol
- [Quickshell](https://quickshell.org) — the shell toolkit this build integrates with
- The dwm patch community, whose ideas (gaps, systray, pertag, Fibonacci layouts) shaped several features above
- AI-assisted development for the custom parts marked **AI-assisted**: the **Quickshell integration**, rotate stack, aspect resize, i3 layout, RTL/FriBidi bar rendering, scratchpads, and the underline / tag-selection fixes

## License

See [LICENSE](LICENSE) for copyright and license details (MIT/X Consortium, following upstream dwm). The dwm-ipc files remain under their original license; see the [upstream repository](https://github.com/mihirlad55/dwm-ipc).
