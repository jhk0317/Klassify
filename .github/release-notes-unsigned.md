## Unsigned build

This dmg is signed ad hoc and not notarized by Apple. The first time you open it, macOS blocks it as an app it cannot verify. Open it once like this:

1. Drag Klassify to the Applications folder and open it. When macOS blocks it, click "Done".
2. Go to System Settings > Privacy & Security, click "Open Anyway" next to Klassify in the Security section, then click "Open Anyway" again.

If macOS says Klassify "is damaged and can't be opened", run `xattr -dr com.apple.quarantine /Applications/Klassify.app` in Terminal and open it again.
