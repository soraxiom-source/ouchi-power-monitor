# config.py のひな形。必要なら config.py にコピーして書き換えてください（なくても動きます）。
# config.py は Git に入れません（.gitignore 済み）。

# トークンはキーチェーンか環境変数に置くのがおすすめ（README 参照）。
# どうしてもファイルに書くときだけここに入れる。
NATURE_REMO_TOKEN = "YOUR_TOKEN"

# 取得間隔（秒）。API は 1 トークンあたり 5 分で 30 回まで。60 秒なら 5 回で余裕あり。
# 15 秒より短くはなりません。
POLL_INTERVAL = 60

# スマートメーターが複数あるときだけ 1, 2… に変える
METER_INDEX = 0

# 使いすぎアラーム。契約アンペア × 100W × 割合 を超えた状態が ALARM_CONFIRM 回続くと通知
CONTRACT_AMPERE = 30
ALARM_RATIO = 0.8          # 30A なら 2400W
ALARM_W = None             # W を直接決めたいときはここに数字（例 2500）
ALARM_CONFIRM = 2          # 連続何回で知らせるか（一瞬の電子レンジで鳴らないように）
ALARM_COOLDOWN_S = 600     # 一度知らせたら、この秒数は再通知しない

# 表示の色分け（W）: 〜500 少なめ / 〜1500 ふつう / 〜3000 多め / それ以上 かなり多い
LEVEL_THRESHOLDS = [500, 1500, 3000]
LEVEL_HYSTERESIS = 50

# 金額の目安に使う単価（円/kWh）。明細の電力量料金・売電単価に合わせる
BUY_PRICE_YEN = 31.0
SELL_PRICE_YEN = 16.0

# Mac の通知に加えて iPhone にも送りたいとき（任意）
#   ntfy:    "https://ntfy.sh/推測されにくいトピック名"（iPhone に ntfy アプリを入れて購読）
#   Discord: "https://discord.com/api/webhooks/..."
WEBHOOK_URL = None

# Web ページ
WEB_PORT = 8765
WEB_HOST = "127.0.0.1"     # 家の他の端末からも見るなら "0.0.0.0"

# 在室センサー連携（将来用）。pico_projects/presence の Pico W の /status を指定すると、
# 不在なのに AWAY_ALERT_W 以上が AWAY_ALERT_MINUTES 分続いたら「消し忘れかも」と通知
PRESENCE_STATUS_URL = None   # 例 "http://192.168.1.60/status"
AWAY_ALERT_W = 800
AWAY_ALERT_MINUTES = 15
