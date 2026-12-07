`Klassify.icon` is an Icon Composer bundle (black body, `Assets/lines.svg` layer); electron-builder compiles it with `actool` (Xcode 26 or newer) into `Assets.car` and the icns fallback.
Preview with `bash scripts/preview_icon.sh` (compiled icon into `.stage/icon-preview/`) or `bash scripts/preview_icon.sh path/to/Klassify.app` (the icon macOS shows for that app).
Translucency is off on purpose, so the white and orange colours stay exact.
The icns fallback actool makes has no 1024 px file; the 1024 renditions are in `Assets.car`.
