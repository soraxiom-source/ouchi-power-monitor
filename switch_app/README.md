# おうちモニター（Switch版） v0.1 表示のみ

Mac の電力画面サーバー（/api/ipad）を10秒ごとに読んで、Switch の画面やテレビに出します。操作はしません。

## SDカードへの入れ方
1. SDカードに `switch/ouchi-monitor/` というフォルダを作る
2. そこに `ouchi-monitor.nro` と `config.txt` を入れる
   - `config.txt` の `host=` は Mac のIPアドレス（今は 192.168.1.10）。Switch は「your-mac.local」の名前を引けないので IP で書きます
3. Switch で hbmenu を開いて「おうちモニター」を起動
   - アルバムから開いても動きます。ゲームを R 押しながら起動する開き方なら、メモリに余裕があってより安定します

## ボタン
- L / R（ZL / ZR、スティック左右でも可）: 画面切り替え（電気 / グラフ / 部屋）
- Y: すぐ読み直す
- ＋: 終了

## つくり
- libnx + SDL2 + SDL2_ttf + jansson。文字は Switch 本体のフォントを使用
- 起動中は自動で画面が暗くならないようにしている（テレビ常時表示用）。焼き付き防止に1分ごと数ピクセルずらす
- Mac 側の変更は不要（既存の /api/ipad をそのまま読む）
- ビルド: `docker run --rm -v $PWD:/src -w /src devkitpro/devkita64 make`
