#!/bin/bash
# 取出 config.json 里写的那个 GymGang 提交（overlay 里如果写了文件夹，再盖上还没合并的文件），编译成 Mac 命令行程序 build/engine。
# 只读 GymGang 仓库，不改它，也不用模拟器。
set -euo pipefail
cd "$(dirname "$0")/.."
get() { python3 -c 'import json,os,sys; c=json.load(open("config.json"))["app"]; v=c[sys.argv[1]]; print("\n".join(v) if isinstance(v,list) else os.path.expanduser(v))' "$1"; }
APP="${GYMGANG_PATH:-$(get path)}"; COMMIT="$(get commit)"; OVERLAY="$(get overlay)"
S=build/app; rm -rf "$S"; mkdir -p "$S"
git -C "$APP" archive "$COMMIT" GymGang Shared | tar -x -C "$S"
if [ -n "$OVERLAY" ] && [ -d "$OVERLAY" ]; then cp -R "$OVERLAY"/. "$S"/; fi
cat engine/LoggerAccess.swift.txt >> "$S/GymGang/Features/Voice/VoiceLogger.swift"
# 杠铃杆重量的规则和界面写在同一个文件里，只取规则
{ echo "import Foundation"; sed -n '/^enum BarWeight {/,/^}/p' "$S/GymGang/Features/Training/PlateCalculatorView.swift"; } > "$S/BarWeight.swift"
FILES=("$S/BarWeight.swift"); while IFS= read -r f; do FILES+=("$S/$f"); done < <(get files)
SDK=$(xcrun --sdk macosx --show-sdk-path)
xcrun swiftc -Onone -wmo -D DEBUG -swift-version 5 -suppress-warnings -target arm64-apple-ios26.0-macabi -sdk "$SDK" \
  -Fsystem "$SDK/System/iOSSupport/System/Library/Frameworks" -I "$SDK/System/iOSSupport/usr/lib/swift" -L "$SDK/System/iOSSupport/usr/lib/swift" \
  -module-name Engine -o build/engine engine/main.swift engine/Shims.swift "${FILES[@]}"
# 英文动作名放在程序旁边，App 用 Bundle.main 读
rm -rf build/en.lproj build/zh-Hans.lproj; cp -R "$S/Shared/en.lproj" build/en.lproj
echo "编译好了：build/engine（GymGang ${COMMIT:0:7}）"
