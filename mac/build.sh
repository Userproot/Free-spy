#!/bin/bash
# Собирает программу «Запуск ботов» для Mac и ставит её в «Программы».
# Нужны Xcode или Command Line Tools (xcode-select --install).
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
NAME="Запуск ботов"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

APP="$WORK/$NAME.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

swiftc -O -swift-version 5 -parse-as-library -target "$(uname -m)-apple-macos13.0" \
    "$PROJECT/mac/BotRunner.swift" -o "$APP/Contents/MacOS/BotRunner" &
MAIN=$!
swiftc "$PROJECT/mac/MakeIcon.swift" -o "$WORK/MakeIcon"
"$WORK/MakeIcon" "$WORK/icon.iconset"
iconutil -c icns "$WORK/icon.iconset" -o "$APP/Contents/Resources/icon.icns"
wait "$MAIN"

PLIST="$APP/Contents/Info.plist"
plutil -create xml1 "$PLIST"
set_key() { plutil -insert "$1" -string "$2" "$PLIST"; }
set_key CFBundleName "$NAME"
set_key CFBundleDisplayName "$NAME"
set_key CFBundleIdentifier "local.botrunner.mac"
set_key CFBundleExecutable "BotRunner"
set_key CFBundleIconFile "icon"
set_key CFBundlePackageType "APPL"
set_key CFBundleShortVersionString "1.0"
set_key CFBundleVersion "1"
set_key CFBundleDevelopmentRegion "ru"
set_key LSMinimumSystemVersion "13.0"
set_key NSDocumentsFolderUsageDescription "Здесь лежит папка с ботом: программа запускает его оттуда."
set_key NSDesktopFolderUsageDescription "Здесь лежит папка с ботом: программа запускает его оттуда."
set_key NSDownloadsFolderUsageDescription "Здесь лежит папка с ботом: программа запускает его оттуда."
set_key DefaultBot "$PROJECT"  # первый бот в списке, остальных добавляют кнопкой
plutil -insert NSHighResolutionCapable -bool true "$PLIST"

codesign --force --sign - "$APP" 2>/dev/null
rm -rf "/Applications/$NAME.app"
mv "$APP" /Applications/
echo "Готово: /Applications/$NAME.app"
