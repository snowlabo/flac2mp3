#!/bin/bash
# Build FLAC2MP3.app with PyInstaller (run on macOS)
set -e
cd "$(dirname "$0")"

# 1. Dependencies
python3 -m pip install --upgrade pyinstaller tkinterdnd2 mutagen

# 2. Static ffmpeg binary to bundle.
#    Homebrew's ffmpeg depends on shared libraries, so use a static build.
#    Download from https://evermeet.cx/ffmpeg/ and place the `ffmpeg`
#    binary next to this script, or let the script fetch it:
if [ ! -f ./ffmpeg ]; then
  echo "Downloading static ffmpeg..."
  ARCH=$(uname -m)
  if [ "$ARCH" = "arm64" ]; then
    # Apple Silicon native build (Martin Riedl's build server)
    FFMPEG_URL="https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/release/ffmpeg.zip"
  else
    FFMPEG_URL=$(python3 -c "
import json, urllib.request
info = json.load(urllib.request.urlopen(
    'https://evermeet.cx/ffmpeg/info/ffmpeg/release'))
print(info['download']['zip']['url'])
")
  fi
  echo "URL: $FFMPEG_URL"
  curl -L -o ffmpeg.zip "$FFMPEG_URL"
  unzip -o ffmpeg.zip ffmpeg
  rm ffmpeg.zip
fi
chmod +x ./ffmpeg
./ffmpeg -version | head -1

# 3. App icon (.icns) from icon.png
ICON_ARG=""
if [ -f ./icon.png ]; then
  rm -rf icon.iconset && mkdir icon.iconset
  for size in 16 32 64 128 256 512 1024; do
    sips -z $size $size icon.png --out "icon.iconset/icon_${size}x${size}.png" >/dev/null
  done
  cp icon.iconset/icon_32x32.png    icon.iconset/icon_16x16@2x.png
  cp icon.iconset/icon_64x64.png    icon.iconset/icon_32x32@2x.png
  cp icon.iconset/icon_256x256.png  icon.iconset/icon_128x128@2x.png
  cp icon.iconset/icon_512x512.png  icon.iconset/icon_256x256@2x.png
  cp icon.iconset/icon_1024x1024.png icon.iconset/icon_512x512@2x.png
  iconutil -c icns icon.iconset -o icon.icns
  ICON_ARG="--icon icon.icns"
fi

# 4. Package
python3 -m PyInstaller --noconfirm --clean FLAC2MP3.spec

echo ""
echo "Done: dist/FLAC2MP3.app"
echo "Note: unsigned app. First launch: right-click -> Open."
