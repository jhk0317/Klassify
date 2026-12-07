`Klassify.icon` is an Icon Composer bundle (black body, `Assets/lines.svg` layer); electron-builder compiles it with `actool` (Xcode 26 or newer) into `Assets.car` and the icns fallback.
Preview with `bash scripts/preview_icon.sh` (compiled icon into `.stage/icon-preview/`) or `bash scripts/preview_icon.sh path/to/Klassify.app` (the icon macOS shows for that app).
