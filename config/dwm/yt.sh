#!/bin/bash

# play-last-youtube.sh
# Plays the last watched/copied YouTube video using celluloid


CELLULOID_FLATPAK="io.github.celluloid_player.Celluloid"



YOUTUBE_REGEX='https?://(www\.)?(youtube\.com/watch\?[^[:space:]"'"'"'<>]*|youtu\.be/[^[:space:]"'"'"'<>]*)'

notify() {
    notify-send -i youtube "$1" "$2"
}

play() {
    local url="$1"
    local args=(
        --mpv-hwdec=auto-safe
        --mpv-ytdl-format='bv*[height<=1080][vcodec^=avc1]+ba/bv*[height<=1080]+ba/b'
        --mpv-demuxer-max-bytes=300MiB
        --mpv-demuxer-readahead-secs=60
        "$url"
    )

    if command -v celluloid &>/dev/null; then
        exec celluloid "${args[@]}"
    elif command -v flatpak &>/dev/null &&
         flatpak info "$CELLULOID_FLATPAK" &>/dev/null; then
        exec flatpak run "$CELLULOID_FLATPAK" "${args[@]}"
    else
        notify "$ICON_ERROR" "YouTube Player" "Celluloid is not installed."
        exit 1
    fi
}

is_youtube_url() {
    echo "$1" | grep -qE "$YOUTUBE_REGEX"
}

# 1: Notify start
notify "YouTube Player" "🔍 Searching for last YouTube link..."

# 2: Check clipboard
CLIP=""
if command -v xclip &>/dev/null; then
    CLIP=$(xclip -selection clipboard -o 2>/dev/null)
elif command -v xsel &>/dev/null; then
    CLIP=$(xsel --clipboard --output 2>/dev/null)
elif command -v wl-paste &>/dev/null; then
    CLIP=$(wl-paste 2>/dev/null)
fi

if is_youtube_url "$CLIP"; then
    URL=$(echo "$CLIP" | grep -oE "$YOUTUBE_REGEX" | head -1)
    notify "YouTube Player" "▶ Found link in clipboard:\n$URL"
    exec celluloid "$URL"
fi

# 3: Collect all YouTube URLs with UNIX timestamps from all browsers
# Results stored as: "UNIX_TIMESTAMP|URL"
declare -a CANDIDATES=()

# Firefox / Zen
# last_visit_date is microseconds since Unix epoch → divide by 1,000,000
query_firefox_db() {
    local db="$1"
    local tmp
    tmp=$(mktemp /tmp/places_XXXXXX.sqlite)
    cp "$db" "$tmp" 2>/dev/null || { rm -f "$tmp"; return; }
    sqlite3 "$tmp" \
        "SELECT CAST(last_visit_date / 1000000 AS INTEGER) || '|' || url
         FROM moz_places
         WHERE (url LIKE '%youtube.com/watch%' OR url LIKE '%youtu.be/%')
           AND last_visit_date IS NOT NULL
         ORDER BY last_visit_date DESC
         LIMIT 1;" 2>/dev/null
    rm -f "$tmp"
}

collect_firefox_like() {
    local base="$1"
    [[ -d "$base" ]] || return
    while IFS= read -r db; do
        local row
        row=$(query_firefox_db "$db")
        [[ -n "$row" ]] && CANDIDATES+=("$row")
    done < <(find "$base" -name "places.sqlite" 2>/dev/null)
}

collect_firefox_like "$HOME/.mozilla/firefox"
collect_firefox_like "$HOME/.var/app/app.zen_browser.zen"

# Chromium-based (History SQLite)
# last_visit_time is microseconds since 1601-01-01 UTC
# Subtract 11,644,473,600 seconds to convert to Unix epoch
query_chromium_db() {
    local db="$1"
    local tmp
    tmp=$(mktemp /tmp/chromium_history_XXXXXX.db)
    cp "$db" "$tmp" 2>/dev/null || { rm -f "$tmp"; return; }
    sqlite3 "$tmp" \
        "SELECT CAST(last_visit_time / 1000000 - 11644473600 AS INTEGER) || '|' || url
         FROM urls
         WHERE (url LIKE '%youtube.com/watch%' OR url LIKE '%youtu.be/%')
           AND last_visit_time IS NOT NULL
         ORDER BY last_visit_time DESC
         LIMIT 1;" 2>/dev/null
    rm -f "$tmp"
}

collect_chromium_like() {
    local db="$1"
    [[ -f "$db" ]] || return
    local row
    row=$(query_chromium_db "$db")
    [[ -n "$row" ]] && CANDIDATES+=("$row")
}

collect_chromium_like "$HOME/.config/google-chrome/Default/History"
collect_chromium_like "$HOME/.config/chromium/Default/History"
collect_chromium_like "$HOME/.config/BraveSoftware/Brave-Browser/Default/History"
collect_chromium_like "$HOME/.config/vivaldi/Default/History"
collect_chromium_like "$HOME/.config/opera/History"

# 4: Pick the globally newest URL across all browsers
BEST_TS=0
BEST_URL=""

for entry in "${CANDIDATES[@]}"; do
    ts="${entry%%|*}"
    url="${entry#*|}"
    [[ "$ts" =~ ^-?[0-9]+$ ]] || continue
    (( ts > BEST_TS )) && { BEST_TS="$ts"; BEST_URL="$url"; }
done

# 5: Play or report failure
if [[ -n "$BEST_URL" ]]; then
    notify "YouTube Player" "▶ Playing last watched video:\n$BEST_URL"
    play "$BEST_URL"
else
    notify "YouTube Player" "❌ No YouTube link or video found."
    exit 1
fi
