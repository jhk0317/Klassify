#!/bin/bash
# Selects Xcode 26 or newer for the build (actool 26 makes the app icon): bash scripts/select_xcode.sh [--dry-run]
# Rule: /Applications/Xcode.app when it is 26 or newer, otherwise the newest /Applications/Xcode_<digits and dots>.app
# (beta and RC names do not match). Fails when none is 26 or newer. --dry-run prints the choice and changes nothing.
# XCODE_APPS_DIR overrides /Applications (for tests).
set -eu

dir="${XCODE_APPS_DIR:-/Applications}"
dry=0
[ "${1:-}" = "--dry-run" ] && dry=1

version_of() { # $1 = app path; prints the version, or nothing
  /usr/bin/defaults read "$1/Contents/Info" CFBundleShortVersionString 2>/dev/null || true
}
major_ok() { # $1 = version
  case "${1%%.*}" in "" | *[!0-9]*) return 1 ;; esac
  [ "${1%%.*}" -ge 26 ]
}

best=""
if [ -d "$dir/Xcode.app" ] && major_ok "$(version_of "$dir/Xcode.app")"; then
  best="$dir/Xcode.app"
else
  best_ver=""
  for app in "$dir"/Xcode_*.app; do
    [ -d "$app" ] || continue
    ver="${app##*/Xcode_}"
    ver="${ver%.app}"
    case "$ver" in "" | *[!0-9.]*) continue ;; esac
    major_ok "$ver" || continue
    if [ -z "$best" ] || [ "$(printf '%s\n%s\n' "$best_ver" "$ver" | sort -V | tail -n 1)" = "$ver" ]; then
      best="$app"
      best_ver="$ver"
    fi
  done
fi

if [ -z "$best" ]; then
  echo "select_xcode: no Xcode 26 or newer is installed under $dir (Xcode.app or Xcode_<version>.app)" >&2
  exit 1
fi

echo "select_xcode: chosen $best"
[ "$dry" = 1 ] && exit 0
sudo xcode-select -s "$best/Contents/Developer"
xcodebuild -version
echo "actool: $(actool --version 2>/dev/null | tr -s ' \n' ' ')"
