## 설치

사용하는 Mac에 맞는 파일을 받습니다. Apple 메뉴 > 이 Mac에 관하여에서 Apple silicon Mac은 "칩", Intel Mac은 "프로세서"가 표시됩니다.

- Apple 칩(M1, M2 등): `Klassify-{{VERSION}}-arm64.dmg`
- Intel 프로세서: `Klassify-{{VERSION}}-x64.dmg`

macOS 13 이상이 필요합니다.

## 처음 실행

dmg를 열고 Klassify를 응용 프로그램 폴더로 끌어다 놓은 뒤, 응용 프로그램에서 엽니다.

## 파일 확인

`SHA256SUMS.txt`에 두 dmg의 SHA-256 값이 있습니다. 받은 dmg와 같은 폴더에 두고 `shasum -a 256 -c --ignore-missing SHA256SUMS.txt`로 확인합니다.

## English

Klassify runs the fixed KLASS prompt-injection benchmark on your own models, with your own keys. Download `arm64` for Apple silicon Macs and `x64` for Intel Macs; macOS 13 or newer is required. The app is signed by the developer and notarized by Apple. Drag it to Applications and open it. Verify the download with `shasum -a 256 -c --ignore-missing SHA256SUMS.txt`.
