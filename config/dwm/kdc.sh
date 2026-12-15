#!/bin/bash
# KDE Connect for waybar, driven by your kdc.py running headless (`--daemon`: JSON state on stdout, JSON commands on stdin).
#   kdc.sh            -> daemon mode, prints one waybar JSON line per state change (used as the module's exec)
#   kdc.sh send_clip  -> send the clipboard to the connected phone(s)      (also: refresh)
# Run only one of kdc.py / GSConnect (they share one identity).
KDC="${KDC_SCRIPT:-$HOME/.config/dwm/kdc.py}"
FIFO="${XDG_RUNTIME_DIR:-/tmp}/kdc.in"

if [ -n "$1" ]; then
  timeout 2 sh -c 'printf "{\"cmd\":\"%s\"}\n" "$1" > "$2"' sh "$1" "$FIFO"
  exit 0
fi

rm -f "$FIFO"; mkfifo -m 600 "$FIFO"
trap 'kill 0' EXIT
# stdin = the fifo opened read-write, so kdc.py never sees EOF (it stops when its stdin closes)
python3 "$KDC" --daemon 0<>"$FIFO" | jq --unbuffered -c --argjson bi '["󰂎", "󰁺", "󰁻", "󰁼", "󰁽", "󰁾", "󰁿", "󰂀", "󰂁", "󰂂", "󰁹"]' '
  def hasbat: select(.battery != null and .battery >= 0);
  if .fatal != null then {text: "󰥐", class: "fatal", tooltip: .fatal}
  else
    [.devices[] | select(.online and .paired)] as $on
    | ([.devices[] | select(.pair == "in")] | length) as $pairs
    | ([.devices[] | select(.paired) | (.notifs // [])[]] | length) as $notifs
    | ([$on[] | hasbat | select((.charging // false) | not) | select(.battery <= 15)] | length > 0) as $low
    | ([$on[0:2][] | hasbat | (if .charging then "󰂄" else $bi[(.battery / 10 | round)] end) + " \(.battery)%"] | join("  ")) as $bats
    | { text: (if $pairs > 0 then "󰄜 pair?"
               else (if ($on | length) > 0 then "󰄡" else "󰄜" end)
                    + (if $bats != "" then " " + $bats else "" end)
                    + (if $notifs > 0 then "  󰂚 \($notifs)" else "" end) end),
         class: (if $pairs > 0 then "pair" elif $low then "low" elif ($on | length) > 0 then "online" else "offline" end),
         tooltip: (if ($on | length) == 0 then "No phone connected"
                   else ([$on[] | "\(.name // .id)  \(if (.battery // -1) >= 0 then "\(.battery)%" else "?" end)"] | join("\n")) end) }
  end'
