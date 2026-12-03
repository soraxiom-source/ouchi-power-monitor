#!/bin/bash
# おうちボード（iPad 画面）を Tailscale の https アドレスで開けるようにする。
# https で開くと、iPad の Safari が「見ている間は画面を消さない」機能を使えるようになる。
# 公開されるのは自分の Tailscale につないだ端末だけ（インターネットには出ない）。
# 元に戻すとき: tailscale serve reset

TS="$(command -v tailscale)"
if [ -z "${TS}" ]; then
  TS="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
fi
if [ ! -x "${TS}" ]; then
  echo "Tailscale のコマンドが見つかりません。Mac の Tailscale アプリが入っているか確認してください。"
  read -r -p "Enter で閉じます" _; exit 1
fi

echo "Tailscale で https のアドレスを作ります…"
echo "（初めてのときは「HTTPS を有効にする」ためのリンクが出ることがあります。"
echo "  そのときはリンクを開いて有効にしてから、もう一度このファイルを開いてください）"
echo
"${TS}" serve --bg 8765
RC=$?
echo
NAME="$("${TS}" status --json 2>/dev/null | /usr/bin/python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null)"
if [ ${RC} -eq 0 ] && [ -n "${NAME}" ]; then
  URL="https://${NAME}/ipad"
  echo "=============================================="
  echo " iPad の Safari でこのアドレスを開いてください"
  echo "   ${URL}"
  echo "=============================================="
  printf "%s" "${URL}" | pbcopy
  echo "（アドレスはクリップボードにコピーしました。iPad でペーストできます）"
  echo
  echo "Mac を再起動してもこの設定は残ります。"
else
  echo "うまく設定できませんでした。上のメッセージを確認してください。"
fi
echo
read -r -p "Enter で閉じます" _
