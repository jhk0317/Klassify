#!/usr/bin/env bash
# Preview the app icon. No argument: compile build/icon/Klassify.icon with actool the way
# electron-builder does and expand the icns fallback. With an app path: write the icon
# macOS shows for that app as PNGs.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$ROOT/.stage/icon-preview"

if [ $# -ge 1 ]; then
  APP_ARG="${1%/}"
  case "$APP_ARG" in *.app) ;; *) APP_ARG="" ;; esac
  if [ -z "$APP_ARG" ] || [ ! -d "$APP_ARG" ] || [ ! -f "$APP_ARG/Contents/Info.plist" ]; then
    echo "preview_icon.sh: '$1' is not an app (need an existing .app directory with Contents/Info.plist)" >&2
    exit 1
  fi
  mkdir -p "$OUT"
  APP="$(cd "$(dirname "$APP_ARG")" && pwd)/$(basename "$APP_ARG")"
  for size in 1024 128 32; do
    swift -e '
import AppKit
let a = CommandLine.arguments
let src = NSWorkspace.shared.icon(forFile: a[1])
let s = Int(a[3])!
let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: s, pixelsHigh: s, bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
rep.size = NSSize(width: s, height: s)
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
src.draw(in: NSRect(x: 0, y: 0, width: s, height: s))
NSGraphicsContext.restoreGraphicsState()
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: a[2]))
' "$APP" "$OUT/app-$size.png" "$size"
  done
  echo "wrote $OUT/app-1024.png app-128.png app-32.png"
  exit 0
fi

SRC_ICON="$ROOT/build/icon/Klassify.icon"
if [ ! -d "$SRC_ICON" ]; then
  echo "preview_icon.sh: $SRC_ICON not found" >&2
  exit 1
fi
ACTOOL_VERSION="$(xcrun actool --version 2>/dev/null | sed -n '/short-bundle-version/{n;s/.*<string>\(.*\)<\/string>.*/\1/p;}' || true)"
ACTOOL_MAJOR="${ACTOOL_VERSION%%.*}"
case "$ACTOOL_MAJOR" in ''|*[!0-9]*) ACTOOL_MAJOR=0 ;; esac
if [ "$ACTOOL_MAJOR" -lt 26 ]; then
  echo "preview_icon.sh: needs actool from Xcode 26 or newer (found: ${ACTOOL_VERSION:-none}). Install Xcode 26+ and run xcode-select -s to it." >&2
  exit 1
fi
mkdir -p "$OUT"

# actool wants the .icon's base name to match --app-icon, so compile from a copy named like electron-builder's.
rm -rf "$OUT/compiled" "$OUT/src"
mkdir -p "$OUT/compiled" "$OUT/src"
cp -R "$SRC_ICON" "$OUT/src/Klassify.icon"
xcrun actool "$OUT/src/Klassify.icon" --compile "$OUT/compiled" \
  --output-format human-readable-text --notices --warnings \
  --output-partial-info-plist "$OUT/compiled/assetcatalog_generated_info.plist" \
  --app-icon Klassify --include-all-app-icons \
  --platform macosx --minimum-deployment-target 13.0
cp "$OUT/compiled/Assets.car" "$OUT/Assets.car"
cp "$OUT/compiled/Klassify.icns" "$OUT/Klassify.icns"
rm -rf "$OUT/Klassify.iconset"
iconutil -c iconset "$OUT/Klassify.icns" -o "$OUT/Klassify.iconset"
echo "wrote $OUT/Assets.car $OUT/Klassify.icns $OUT/Klassify.iconset"
