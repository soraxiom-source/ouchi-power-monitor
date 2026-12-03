#!/bin/bash
# 電力モニターのセットアップ（ダブルクリックで実行）
#  1. Nature Remo のトークンをキーチェーンに保存（未保存のときだけ）
#  2. 1 回取得して動作確認
#  3. 契約アンペア・iPhone 通知・家の他の端末から見るか を聞いて config.py を作成
#  4. ~/PowerMonitor にインストールし、ログイン時に自動起動（launchd）
#  5. ブラウザでグラフを開く
# 何度実行しても大丈夫です（設定のやり直しにも使えます）。

set -u
SRC="$(cd "$(dirname "$0")" && pwd)"
APP="$HOME/PowerMonitor"          # デスクトップは macOS の保護対象で自動起動から読めないため、ホーム直下に置く
LABEL="com.example.powermonitor"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SERVICE="nature-remo-token"
PORT=8765

say()  { printf '\n\033[1m%s\033[0m\n' "$*"; }
fail() { printf '\n\033[31m%s\033[0m\n' "$*"; echo; read -r -p "Enter で閉じます" _; exit 1; }
ask_yn() { # ask_yn "質問" デフォルト(y/n)。y/n/はい/いいえ 以外はもう一度聞く
  local a
  while :; do
    read -r -p "$1 [$( [ "$2" = y ] && echo Y/n || echo y/N )] " a
    a="${a:-$2}"
    case "$a" in
      [Yy]*|はい|ｙ*|Ｙ*) return 0 ;;
      [Nn]*|いいえ|ｎ*|Ｎ*) return 1 ;;
      *) echo "  y（はい）か n（いいえ）で答えてください。Enter だけなら $2 です。" ;;
    esac
  done
}

say "電力モニターのセットアップを始めます"

# ---- Python
if ! xcode-select -p >/dev/null 2>&1 && [ ! -x /opt/homebrew/bin/python3 ] && [ ! -x /usr/local/bin/python3 ]; then
  echo "python3 を使うために「コマンドライン・デベロッパ・ツール」が必要です。インストール画面を出します。"
  xcode-select --install >/dev/null 2>&1
  fail "インストールが終わったら、もう一度このファイルをダブルクリックしてください。"
fi
PY="$(command -v python3)"
[ -n "$PY" ] || fail "python3 が見つかりません。"
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' || fail "Python 3.8 以上が必要です（今: $("$PY" -V)）。"
echo "Python: $PY ($("$PY" -V 2>&1))"

# ---- トークン
have_token() { security find-generic-password -s "$SERVICE" -w >/dev/null 2>&1; }
save_token() {
  say "Nature Remo のアクセストークンを作って登録します"
  cat <<'GUIDE'
トークンは「この Mac のプログラムが、あなたの Remo の情報を読むための合い言葉」です。
これから開くページで、次の順に操作してください。

  ① 「Sign in」→ Remo アプリと同じ方法（メール / Google / Apple）でログイン
     メールの場合は、届いた確認コードやリンクで進みます
  ② ログイン後の画面で「Generate access token」（またはアクセストークンの発行）を押す
  ③ 表示された長い英数字の右の「コピー」を押す（または全部選んで ⌘C）
     ※ この画面を閉じると二度と表示されません。コピーしてから閉じてください
  ④ このウィンドウに戻って Enter を押す（貼り付けは不要。コピーした値を自動で読みます）

うまくいかないときは、何が表示されているかを Claude に教えてください。
トークン自体は Claude にもチャットにも貼らないでください。
GUIDE
  read -r -p "準備ができたら Enter でページを開きます " _
  open "https://home.nature.global" 2>/dev/null
  local t=""
  while :; do
    read -r -p "トークンをコピーしたら Enter（手で貼るなら p、やめるなら q）: " a
    case "$a" in
      q|Q) fail "中止しました。" ;;
      p|P) read -r -s -p "トークンを貼り付けて Enter（画面には出ません）: " t; echo ;;
      *)   t="$(pbpaste 2>/dev/null)" ;;
    esac
    t="$(printf '%s' "$t" | tr -d '[:space:]')"
    # トークンは英数字と記号 . _ - からなる長い文字列。短すぎる・日本語が混じるならコピー失敗とみなす
    if [ "${#t}" -ge 40 ] && printf '%s' "$t" | LC_ALL=C grep -Eq '^[A-Za-z0-9._-]+$'; then
      echo "トークンを読み取りました（先頭: ${t:0:4}…、${#t} 文字）。"
      break
    fi
    echo "コピーされた内容がトークンに見えません（${#t} 文字）。③ のコピーをやり直してください。"
    t=""
  done
  # クリップボードにトークンを残さない
  printf '' | pbcopy 2>/dev/null
  security delete-generic-password -s "$SERVICE" >/dev/null 2>&1
  # -w の値はこのプロセスの引数として一瞬だけ見えるが、同じ Mac の自分のユーザー内なので許容
  security add-generic-password -a "$USER" -s "$SERVICE" -w "$t" -U || fail "キーチェーンに保存できませんでした。"
  unset t
  echo "キーチェーンに保存しました（名前: ${SERVICE}）。"
}
if have_token; then
  echo "トークン: キーチェーンに保存済み"
else
  save_token
fi

# ---- 動作確認
say "Remo E から 1 回取得してみます"
for try in 1 2; do
  if (cd "$SRC" && "$PY" mac_monitor.py --once); then
    break
  fi
  [ "$try" = 2 ] && fail "取得できませんでした。上のメッセージを Claude に見せてください。"
  if ask_yn "トークンを登録し直しますか？" y; then save_token; else fail "中止しました。"; fi
done

# ---- 設定
say "いくつか質問します（Enter だけならカッコ内の値）"
OLD_TOPIC=""
[ -f "$APP/config.py" ] && OLD_TOPIC="$(sed -n 's#^WEBHOOK_URL = "https://ntfy.sh/\(.*\)"#\1#p' "$APP/config.py")"
read -r -p "契約アンペア（電気料金の明細に書いてある数字）(30): " AMP
AMP="${AMP:-30}"; [[ "$AMP" =~ ^[0-9]+$ ]] || AMP=30

WEBHOOK="None"; TOPIC=""
if ask_yn "使いすぎのとき iPhone にも通知しますか？（無料アプリ ntfy を使います）" y; then
  TOPIC="${OLD_TOPIC:-power-$(LC_ALL=C tr -dc 'a-z0-9' </dev/urandom | head -c 12)}"
  WEBHOOK="\"https://ntfy.sh/$TOPIC\""
fi

WEBHOST="127.0.0.1"
if ask_yn "同じ Wi-Fi の iPhone などからもグラフを見られるようにしますか？" y; then
  WEBHOST="0.0.0.0"
fi

# ---- インストール
say "$APP にインストールします"
mkdir -p "$APP/log"
cp "$SRC/mac_monitor.py" "$SRC/remo_logic.py" "$SRC/energy_stats.py" "$SRC/home_energy.py" "$SRC/tariffs.py" "$SRC/battery_insight.py" "$SRC/weather.py" "$SRC/echonet_lan.py" "$SRC/dashboard.html" "$SRC/config.example.py" "$SRC/README_ja.md" "$APP/"
# デスクトップ側に以前の記録があれば引き継ぐ
[ -d "$SRC/log" ] && cp -n "$SRC"/log/*.csv "$APP/log/" 2>/dev/null
cat > "$APP/config.py" <<EOF
# セットアップ.command が作った設定（Git には入れない）。書き換えたら「再起動」してください。
POLL_INTERVAL = 60
CONTRACT_AMPERE = $AMP
ALARM_RATIO = 0.8
ALARM_W = None
ALARM_CONFIRM = 2
ALARM_COOLDOWN_S = 600
LEVEL_THRESHOLDS = [500, 1500, 3000]
LEVEL_HYSTERESIS = 50
WEBHOOK_URL = $WEBHOOK
BUY_PRICE_YEN = 31.0     # 買電の単価（円/kWh）。明細の「電力量料金」の単価に合わせると金額が正確になる
SELL_PRICE_YEN = 16.0    # 売電の単価（円/kWh）
WEB_PORT = $PORT
WEB_HOST = "$WEBHOST"
PRESENCE_STATUS_URL = None
AWAY_ALERT_W = 800
AWAY_ALERT_MINUTES = 15
EOF

# ---- 自動起動
say "ログイン時に自動で動くように登録します"
mkdir -p "$HOME/Library/LaunchAgents"
launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>$PY</string><string>-u</string><string>$APP/mac_monitor.py</string>
  </array>
  <key>WorkingDirectory</key><string>$APP</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>60</integer>
  <key>StandardOutPath</key><string>$APP/log/monitor.log</string>
  <key>StandardErrorPath</key><string>$APP/log/monitor.log</string>
</dict></plist>
EOF
launchctl bootstrap "gui/$(id -u)" "$PLIST" || fail "自動起動の登録に失敗しました。"

# 起動待ち
for i in $(seq 1 20); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/api/display" && break
  sleep 1
done
curl -s -o /dev/null "http://127.0.0.1:$PORT/api/display" || fail "起動を確認できませんでした。$APP/log/monitor.log を Claude に見せてください。"

# ---- 完了
say "完了しました"
echo "・グラフ:   http://localhost:$PORT （このあと開きます）"
if [ "$WEBHOST" = "0.0.0.0" ]; then
  IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null)"
  [ -n "$IP" ] && echo "・iPhone から: http://$IP:$PORT （同じ Wi-Fi で。macOS が受信接続の許可を聞いてきたら「許可」）"
fi
if [ -n "$TOPIC" ]; then
  echo "・iPhone 通知: App Store で「ntfy」を入れ、＋ でトピック「${TOPIC}」を購読してください"
  echo "              （トピック名を知っている人は誰でも読めるので、人に教えないでください）"
  if ask_yn "  テスト通知を送りますか？" y; then
    curl -s -d "電力モニターのテスト通知です" "https://ntfy.sh/$TOPIC" >/dev/null && echo "  送りました。"
  fi
fi
echo "・記録:     $APP/log/"
echo "・止める/消す: 「アンインストール.command」をダブルクリック"
echo "・Mac がスリープ中は止まります（起きると自動で再開）"
open "http://localhost:$PORT"
echo; read -r -p "Enter で閉じます" _
