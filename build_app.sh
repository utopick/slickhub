#!/bin/sh
# Builds a self-contained dist/SlickHub.app (native WKWebView window + bundled Python + deps)
# and dist/SlickHub.zip to share. Runtime config/db/logs live in ~/Library/Application Support/SlickHub.
set -eu
cd "$(dirname "$0")"

APP="dist/SlickHub.app"
ZIP="dist/SlickHub.zip"
rm -rf "$APP" "$ZIP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

# Copy application source (never copy secrets like config/config.json or runtime db/ files).
cp server.py anti_loop.py hermes_plugins.py swarm.py "$APP/Contents/Resources/"
cp -R core static "$APP/Contents/Resources/"
if [ -f "config/config.example.json" ]; then
  cp "config/config.example.json" "$APP/Contents/Resources/config.example.json"
fi
find "$APP/Contents/Resources" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$APP/Contents/Resources" -name '.DS_Store' -delete

# Bundle a relocatable Python downloaded by uv (python-build-standalone).
command -v uv >/dev/null || { echo "uv not found: install uv first (https://docs.astral.sh/uv/)"; exit 1; }
PYSRC=$(ls -d "$(uv python dir 2>/dev/null)"/cpython-3.*-macos-*-none 2>/dev/null | while read -r d; do [ -L "$d" ] || echo "$d"; done | sort -V | tail -1)
if [ -z "$PYSRC" ]; then
  echo "No uv-managed Python found. Run: uv python install 3.12"
  exit 1
fi

PY="$APP/Contents/Resources/python"
cp -R "$PYSRC" "$PY"
rm -rf "$PY/include" "$PY/share" "$PY"/lib/tcl* "$PY"/lib/tk* "$PY"/lib/itcl* "$PY"/lib/thread* "$PY"/lib/libtcl* "$PY"/lib/libtk* "$PY/lib/pkgconfig"
L=$(echo "$PY"/lib/python3.*)
rm -rf "$L/test" "$L/idlelib" "$L/tkinter" "$L/turtledemo" "$L/ensurepip" "$L/site-packages" "$L/lib2to3" "$L/pydoc_data" "$L"/config-3.*
mkdir -p "$L/site-packages"
echo "Bundled $(basename "$PYSRC")"

# Install only SlickHub's runtime dependencies into the bundled Python (--no-compile keeps the bundle clean).
uv pip install --python "$PY/bin/python3" --target "$L/site-packages" --no-compile \
  "fastapi>=0.115.0" \
  "uvicorn>=0.32.0" \
  "psutil>=6.1.0" \
  "httpx>=0.27.0" \
  "websockets>=17.4"

find "$PY" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$PY" -name '*.pyc' -delete

# Generate macos/icon.icns from the transparent icon-1024.png (fallback: static/slickhub-icon.png).
ICON_SRC="macos/icon-1024.png"
[ -f "$ICON_SRC" ] || ICON_SRC="static/slickhub-icon.png"
if [ ! -f "macos/icon.icns" ] && [ -f "$ICON_SRC" ]; then
  ICONSET=$(mktemp -d)/SlickHub.iconset
  mkdir -p "$ICONSET"
  for sz in 16 32 128 256 512; do
    sips -z "$sz" "$sz" "$ICON_SRC" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "$sz2" "$sz2" "$ICON_SRC" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o macos/icon.icns
  rm -rf "$(dirname "$ICONSET")"
fi
if [ -f "macos/icon.icns" ]; then
  cp macos/icon.icns "$APP/Contents/Resources/"
fi

# Compile native launcher for both arm64 and x86_64.
command -v swiftc >/dev/null || { echo "swiftc not found: install Apple's Command Line Tools (xcode-select --install)"; exit 1; }
T=$(mktemp -d)
for arch in arm64 x86_64; do
  swiftc -O -target "$arch-apple-macos12" -o "$T/$arch" macos/app.swift
done
lipo -create "$T/arm64" "$T/x86_64" -output "$APP/Contents/MacOS/slickhub"
rm -rf "$T"

cat > "$APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>SlickHub</string>
  <key>CFBundleDisplayName</key><string>SlickHub</string>
  <key>CFBundleIdentifier</key><string>local.slickhub</string>
  <key>CFBundleExecutable</key><string>slickhub</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.2.0</string>
  <key>CFBundleVersion</key><string>0.2.0</string>
  <key>CFBundleIconFile</key><string>icon</string>
  <key>LSMinimumSystemVersion</key><string>12.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSAppTransportSecurity</key><dict>
    <key>NSAllowsLocalNetworking</key><true/>
  </dict>
</dict></plist>
EOF

# Ad-hoc sign the entire bundle cleanly after all files are in place.
codesign --force --deep -s - "$APP"
codesign --verify --deep --strict --verbose=2 "$APP"

ditto -c -k --keepParent "$APP" "$ZIP"
echo "Built $APP and $ZIP"
