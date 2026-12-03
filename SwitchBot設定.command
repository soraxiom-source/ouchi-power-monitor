#!/bin/bash
# SwitchBot のトークンとシークレットを Mac のキーチェーンに保存して、iPad 画面に温湿度計とロックを出す。
# 値はクリップボードから読み取り、保存したらクリップボードを消します（画面やファイルには残しません）。
cd "$(dirname "$0")" || exit 1
DIR="${HOME}/PowerMonitor"

echo "=============================================="
echo " SwitchBot をおうちボード（iPad 画面）につなぐ"
echo "=============================================="
echo
echo "iPhone の SwitchBot アプリで次を開いてください。"
echo "  プロフィール → 設定 → 「アプリバージョン」を 10 回タップ"
echo "  → 「開発者向けオプション」が出るので開く"
echo "  → 「トークン」と「クライアントシークレット」が表示されます"
echo
echo "（iPhone でコピーすると、同じ Apple アカウントの Mac にもユニバーサルクリップボードで届きます）"
echo

read_clip () {
  local label="$1"
  local v=""
  while true; do
    read -r -p "${label} をコピーしたら Enter を押してください: " _
    v="$(pbpaste | tr -d '[:space:]')"
    if [ ${#v} -ge 16 ]; then
      echo "  読み取りました（${#v} 文字、先頭 ${v:0:4}…）"
      CLIP="${v}"
      return 0
    fi
    echo "  クリップボードに値がないようです。もう一度コピーしてください。"
  done
}

read_clip "トークン"
TOKEN="${CLIP}"
read_clip "クライアントシークレット"
SECRET="${CLIP}"
if [ "${TOKEN}" = "${SECRET}" ]; then
  echo "トークンとシークレットが同じ値です。最初からやり直してください。"; exit 1
fi

security add-generic-password -U -a "${USER}" -s switchbot-token -w "${TOKEN}" || { echo "キーチェーンに保存できませんでした"; exit 1; }
security add-generic-password -U -a "${USER}" -s switchbot-secret -w "${SECRET}" || { echo "キーチェーンに保存できませんでした"; exit 1; }
printf "" | pbcopy
unset TOKEN SECRET CLIP
echo
echo "キーチェーンに保存し、クリップボードを消しました。"
echo
echo "SwitchBot につないで機器を確認します…"
cd "${DIR}" && /usr/bin/python3 - <<'PY'
import switchbot as s
tok, sec = s.load_keys()
try:
    body = s._get("/devices", tok, sec)
except Exception as e:
    print("つながりませんでした:", e)
    raise SystemExit(1)
devs = body.get("deviceList", [])
print("見つかった機器:")
for d in devs:
    t = d.get("deviceType")
    mark = "温湿度 → 画面に表示" if s.is_sensor(t) else ("ロック → 画面に表示" if s.is_lock(t) else "")
    print("  - %s（%s）%s" % (d.get("deviceName"), t, ("  … " + mark) if mark else ""))
if not devs:
    print("  （なし）ハブがない場合や、アプリでクラウドサービスがオフの場合は出ません")
PY
echo
echo "1〜2 分で iPad 画面に出ます。 http://your-mac.local:8765/ipad"
echo "部屋の名前を変えたいときは、SwitchBot アプリで機器の名前を変えるか、config.py に SWITCHBOT_ROOMS を書きます。"
echo
read -r -p "Enter で閉じます" _
