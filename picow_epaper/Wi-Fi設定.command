#!/bin/bash
# Wi-Fi設定.command: Pico W に家の Wi-Fi を書き込む（ダブルクリックで実行）
# パスワードは画面に表示せず、一時ファイルも最後に消します。

SERVER_URL="http://your-mac.local:8765/api/display"

if command -v mpremote >/dev/null 2>&1; then
  MP="mpremote"
elif python3 -m mpremote --help >/dev/null 2>&1; then
  MP="python3 -m mpremote"
else
  echo "mpremote が見つかりません。ターミナルで  pip3 install mpremote  を実行してください。"
  read -r -p "Enter で閉じます" _
  exit 1
fi

echo "=== Pico W の Wi-Fi 設定 ==="
echo "※ Pico W は 2.4GHz の Wi-Fi にしかつながりません（5GHz の SSID は不可）。"
echo

CUR=$(networksetup -getairportnetwork en0 2>/dev/null | sed -n 's/^Current Wi-Fi Network: //p')
if [ -z "${CUR}" ]; then
  CUR=$(ipconfig getsummary en0 2>/dev/null | awk -F ' SSID : ' '/ SSID : / {print $2; exit}')
fi

if [ -n "${CUR}" ]; then
  echo "この Mac は今「${CUR}」につながっています。"
  read -r -p "この SSID でよければ Enter、別の SSID ならその名前を入力: " ANS
  SSID="${ANS:-${CUR}}"
else
  read -r -p "Wi-Fi の SSID（ネットワーク名）を入力: " SSID
fi
if [ -z "${SSID}" ]; then
  echo "SSID が空なので中止します。"
  read -r -p "Enter で閉じます" _
  exit 1
fi

read -r -s -p "「${SSID}」のパスワード（表示されません）: " PASS
echo
if [ -z "${PASS}" ]; then
  echo "パスワードが空なので中止します。"
  read -r -p "Enter で閉じます" _
  exit 1
fi

TMP=$(mktemp -t picow_config)
chmod 600 "${TMP}"
trap 'rm -f "${TMP}"' EXIT

# Python の文字列として安全に書けるよう、\ と " をエスケープ
esc() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }
{
  echo "WIFI_SSID = \"$(esc "${SSID}")\""
  echo "WIFI_PASSWORD = \"$(esc "${PASS}")\""
  echo "WIFI_IP = None"
  echo "SERVER_URL = \"${SERVER_URL}\""
  echo "UPDATE_MIN = 5"
} > "${TMP}"
unset PASS

echo "Pico W に書き込み中..."
if ${MP} connect auto fs cp "${TMP}" :config.py >/dev/null; then
  rm -f "${TMP}"
  echo "書き込みました。Pico W を再起動します。"
  ${MP} connect auto reset >/dev/null 2>&1
  echo "完了。30秒〜1分ほどで電子ペーパーが更新されます。"
else
  rm -f "${TMP}"
  echo "書き込みに失敗しました。USB でつながっているか、他のアプリ（Thonny など）が使っていないか確認してください。"
fi
read -r -p "Enter で閉じます" _
