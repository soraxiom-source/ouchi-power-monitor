#!/bin/bash
# 電力モニターの自動起動を止める。記録（~/PowerMonitor/log）とトークンは聞いてから消す。
LABEL="com.example.powermonitor"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
APP="$HOME/PowerMonitor"

launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1
rm -f "$PLIST"
echo "自動起動を止めました（もう一度使うときは「セットアップ.command」）。"

read -r -p "キーチェーンのトークンも消しますか？ [y/N] " a
[[ "$a" =~ ^[Yy] ]] && security delete-generic-password -s nature-remo-token >/dev/null 2>&1 && echo "トークンを消しました。"

read -r -p "${APP}（プログラムと電力の記録）も消しますか？ [y/N] " a
if [[ "$a" =~ ^[Yy] ]]; then
  mv "$APP" "$HOME/.Trash/PowerMonitor-$(date +%Y%m%d%H%M%S)" && echo "ゴミ箱に移しました。"
fi
echo; read -r -p "Enter で閉じます" _
