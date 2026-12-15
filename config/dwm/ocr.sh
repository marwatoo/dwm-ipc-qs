#!/bin/bash

API_KEY="K86532801588957"

img_dir="$HOME/Pictures/Screenshots"
txt_dir="$HOME/Pictures/Screenshots/txt"

mkdir -p "$img_dir" "$txt_dir"

name=$(date +"%Y-%m-%d_%H-%M-%S")

img_path="$img_dir/${name}.png"
txt_path="$txt_dir/${name}.txt"

choice=$(zenity --list \
    --title="Choose a language" \
    --text="Text OCR" \
    --column="Language" \
    Arabic English French \
    --height=250 --width=300)

[[ -z "$choice" ]] && exit 0

case "$choice" in
  Arabic)  LANG_CODE="ara" ;;
  English) LANG_CODE="eng" ;;
  French)  LANG_CODE="fre" ;;
  *) exit 1 ;;
esac

# Take screenshot
if ! flameshot gui -r > "$img_path"; then
    exit 0
fi

# OCR.Space call
response=$(curl -s -X POST "https://api.ocr.space/parse/image" \
  -H "apikey: $API_KEY" \
  -F "file=@$img_path" \
  -F "language=$LANG_CODE" \
  -F "isOverlayRequired=false" \
  -F "OCREngine=1")

# Extract text
if [ -z "$response" ]; then
    case "$choice" in
        Arabic)  tesseract -l ara "$img_path" "${txt_path%.txt}" ;;
        English) tesseract -l eng "$img_path" "${txt_path%.txt}" ;;
        French)  tesseract -l fra "$img_path" "${txt_path%.txt}" ;;
        *) exit 0 ;;
    esac
else
    echo "$response" | jq -r '.ParsedResults[]?.ParsedText // empty' > "$txt_path"
fi

# Copy to clipboard
xclip -selection clipboard < "$txt_path"
