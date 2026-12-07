# Bundled fonts

`scripts/fetch_fonts.mjs` checks every file here against a pinned sha256 and downloads the ones that are not committed.

## Interlude-KoLatin.woff2

Committed, not downloaded. It is a Hangul and Latin subset of Interlude 1.3.1 (SIL OFL 1.1, license in `OFL-Interlude.txt`).

- Source: https://github.com/avanturation/interlude/releases/download/1.3.1/InterludeVariable.ttf
- Source sha256: `4a845132df3964973aabb0ea9c12a10505f3d6e1cc702e6e53ec330f4b1b3a64`
- Tool: fontTools 4.58.4
- Command:

```
pyftsubset InterludeVariable.ttf --unicodes="U+0020-007E,U+00A0-00FF,U+0131,U+0152-0153,U+02C6,U+02DA,U+02DC,U+2000-206F,U+20A9,U+20AC,U+2122,U+2190-2199,U+2212,U+2215,U+2248,U+2260,U+2264-2265,U+25A0-25FF,U+1100-11FF,U+3000-303F,U+3130-318F,U+AC00-D7A3,U+FF01-FF5E" --layout-features='*' --flavor=woff2 --output-file=Interlude-KoLatin.woff2
```

## D2Coding.woff2

Used for code, JSON, raw model output and file paths. Downloaded by the script (license in `OFL-D2Coding.txt`).
