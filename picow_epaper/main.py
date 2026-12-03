# main.py: Pico W + 2.13インチ3色電子ペーパーで家の電力を表示する
# DATA_SOURCE = "lan"（既定）: Mac なしで、家の LAN の蓄電池の装置から直接読む（lan_source.py。Nature の API は使わない。装置の IP は不要）
# DATA_SOURCE = "mac": Mac の電力モニター（/api/display）から取る
# LAYOUT = "house"（既定）: 家の絵と矢印で電気の流れ（太陽→家→蓄電池／電柱）を表示。"A": 前の「家で使用」を大きく表示。
# UPDATE_MIN 分ごとに取得し、表示内容が変わったときだけ書き換える。
import gc
import math
import time

try:
    import config
except ImportError:
    config = None

DEFAULT_URL = "http://your-mac.local:8765/api/display"
FALLBACK_URL = "http://192.168.1.10:8765/api/display"
DASH = "―"  # font16 に「—」が無いので代用
WEEK = "月火水木金土日"
FONT_FILE = "font16.bin"
W, H = 250, 128  # 横長の論理座標（下 6 行は表示されないので y=0..121 に収める）
VISIBLE_H = 122


def cfg(name, default=None):
    v = getattr(config, name, default) if config else default
    return default if v is None or v == "" else v


# ---------- 表示内容（描画命令の一覧）を組み立てる。ハードに依存しない ----------

def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def comma(n):
    s = str(abs(int(round(n))))
    out = ""
    while len(s) > 3:
        out = "," + s[-3:] + out
        s = s[:-3]
    return ("-" if n < 0 else "") + s + out


def f1(v):
    return "{:.1f}".format(v) if num(v) else DASH


def kw(w):
    return "{:.1f}kW".format(abs(w) / 1000) if num(w) else DASH


def char_width(c):
    # "%" は前の数字（グリフが 8px からはみ出す）とくっつかないよう 2px 余分に取り、形は右へ 2px ずらして描く
    return 10 if c == "%" else 8 if ord(c) < 128 else 16


def text_width(s, scale=1):
    return sum((char_width(c) + 2) * scale for c in s) - (2 * scale if s else 0)


def build_ops_a(data, now, comm_err=False):
    """now = (月, 日, 曜日0=月, 時, 分) または None。戻り値は描画命令のリスト。
    ("t", x, y, 文字列, 赤?, 倍率) / ("hl", x0, x1, y) / ("box", x, y, w, h, 塗り?)"""
    src = (data or {}).get("sources") or {}
    p = src.get("power") or {}
    wx = src.get("weather") or {}
    ops = []

    # 1行目: 日時と天気
    if now:
        mo, d, wd, hh, mm = now
        ops.append(("t", 2, 0, "{}/{}({}) {:02d}:{:02d}".format(mo, d, WEEK[wd], hh, mm), False, 1))
    else:
        ops.append(("t", 2, 0, DASH, False, 1))
    if comm_err:
        s = "通信エラー"
        ops.append(("t", W - 2 - text_width(s), 0, s, True, 1))
    elif wx.get("weather"):
        ops.append(("t", 170, 0, str(wx["weather"]), False, 1))
    ops.append(("hl", 0, W - 1, 17))

    # 左: 家で使用（大）
    ops.append(("t", 2, 20, "家で使用", False, 1))
    hw = p.get("home_w")
    big, unit = (comma(hw), "W") if num(hw) else (DASH, "W")
    if num(hw) and abs(hw) >= 10000:  # 5桁は右列にかかるので kW で
        big, unit = "{:.1f}".format(hw / 1000), "kW"
    ops.append(("t", 2, 37, big, False, 2))
    ops.append(("t", max(86, 2 + text_width(big, 2) + 4), 53, unit, False, 1))

    # 右: 発電・売買電・電池
    x = 128
    sw = p.get("solar_w")
    ops.append(("t", x, 20, "発電 " + kw(sw), False, 1))
    w = p.get("watts")
    if num(w) and w < 0:
        ops.append(("t", x, 37, "売電 " + kw(w), True, 1))
    else:
        ops.append(("t", x, 37, "買電 " + kw(w), num(w) and w > 3000, 1))
    soc = p.get("battery_soc")
    bw = p.get("battery_w")
    s = "電池 " + ("{}%".format(int(round(soc))) if num(soc) else DASH)
    if num(bw) and bw > 60:
        s += " 充"
    elif num(bw) and bw < -60:
        s += " 放"
    ops.append(("t", x, 54, s, False, 1))
    ops.append(("box", 128, 71, 120, 8, False))
    if num(soc):
        fw = int(116 * max(0, min(100, soc)) / 100)
        if fw > 0:
            ops.append(("box", 130, 73, fw, 4, True))

    # 下: 今日の合計
    ops.append(("hl", 0, W - 1, 86))
    ops.append(("t", 2, 89, "今日 発電{} 買{}".format(f1(p.get("today_gen_kwh")), f1(p.get("today_kwh"))), False, 1))
    sr = p.get("self_rate")
    ops.append(("t", 2, 105, "売{}kWh 自給率 {}".format(
        f1(p.get("today_export_kwh")), "{}%".format(sr) if num(sr) else DASH), False, 1))
    return ops


# ---------- レイアウト「家の絵」 ----------
# 追加の描画命令: ("ln", x0, y0, x1, y1, 赤?, 太さ) / ("tri", x0, y0, x1, y1, x2, y2, 赤?) 塗りつぶし三角形
#                 ("disk", cx, cy, r, 赤?, 欠け) 塗りつぶし円。欠け=(cx2, cy2, r2) の円の中は塗らない（月の形）

FLOW_MIN_W = 50  # これより小さい流れは矢印を出さない


def kw_short(w):
    """W → 1.2kW の形。10kW 以上は 12kW"""
    if not num(w):
        return DASH
    k = abs(w) / 1000
    return ("{:.0f}kW" if k >= 9.95 else "{:.1f}kW").format(k)


def arrow(ops, x0, y0, x1, y1, red=False):
    """(x0,y0) から (x1,y1) へ矢印。先は塗った三角"""
    a = math.atan2(y1 - y0, x1 - x0)
    L, hw = 8, 0.5
    bx, by = x1 - L * math.cos(a), y1 - L * math.sin(a)
    ops.append(("ln", x0, y0, int(bx), int(by), red, 2))
    ops.append(("tri", x1, y1,
                int(x1 - L * math.cos(a - hw)), int(y1 - L * math.sin(a - hw)),
                int(x1 - L * math.cos(a + hw)), int(y1 - L * math.sin(a + hw)), red))


def icon_sun(ops, cx, cy, r):
    ops.append(("disk", cx, cy, r, False, None))
    for i in range(8):
        a = i * math.pi / 4
        ops.append(("ln", int(cx + math.cos(a) * (r + 3)), int(cy + math.sin(a) * (r + 3)),
                    int(cx + math.cos(a) * (r + 7)), int(cy + math.sin(a) * (r + 7)), False, 2))


def icon_moon(ops, cx, cy, r):
    ops.append(("disk", cx, cy, r, False, (cx + r // 2 + 2, cy - r // 3, r - 1)))


def icon_pylon(ops, x, y, h):
    ops.append(("ln", x, y + h, x + 8, y, False, 2))
    ops.append(("ln", x + 16, y + h, x + 8, y, False, 2))
    ops.append(("ln", x + 2, y + h // 3, x + 14, y + h // 3, False, 2))
    ops.append(("ln", x + 4, y + h * 2 // 3, x + 12, y + h * 2 // 3, False, 1))


def icon_lock(ops, x, y, locked, red=False):
    """14x17。locked=False は掛け金の右側が外れて上に開いた形"""
    if locked:
        ops.append(("box", x + 2, y + 1, 2, 7, True))   # 左の柱
        ops.append(("box", x + 10, y + 1, 2, 7, True))  # 右の柱
        ops.append(("box", x + 2, y + 1, 10, 2, True))  # 上
    else:  # 掛け金が上に外れた形（左の柱が本体から浮く）
        ops.append(("box", x + 2, y, 2, 4, True))
        ops.append(("box", x + 10, y, 2, 8, True))
        ops.append(("box", x + 2, y, 10, 2, True))
    if red:  # 開いているときは本体を赤で
        ops.append(("tri", x, y + 8, x + 13, y + 8, x + 13, y + 15, True))
        ops.append(("tri", x, y + 8, x, y + 15, x + 13, y + 15, True))
    else:
        ops.append(("box", x, y + 8, 14, 8, True))


def icon_house(ops, x, y, w, h):
    rh = h * 2 // 5
    m = x + w // 2
    ops.append(("ln", x - 4, y + rh, m, y, False, 2))
    ops.append(("ln", m, y, x + w + 4, y + rh, False, 2))
    ops.append(("box", x, y + rh, w, h - rh, False))
    ops.append(("box", x + 1, y + rh + 1, w - 2, h - rh - 2, False))  # 2px の壁
    # 屋根の右側に太陽光パネル（平行四辺形＝三角 2 つ）
    p0, p1 = (m + 4, y + 4), (x + w - 3, y + rh - 3)
    q0, q1 = (p0[0] - 5, p0[1] + 4), (p1[0] - 5, p1[1] + 4)
    ops.append(("tri", p0[0], p0[1], p1[0], p1[1], q1[0], q1[1], False))
    ops.append(("tri", p0[0], p0[1], q0[0], q0[1], q1[0], q1[1], False))


def icon_battery(ops, x, y, w, h, soc, red):
    ops.append(("box", x + w // 3, y, w - 2 * (w // 3), 4, True))      # 頭
    ops.append(("box", x, y + 4, w, h - 4, False))
    ops.append(("box", x + 1, y + 5, w - 2, h - 6, False))
    if num(soc):
        inner = h - 10
        fh = int(inner * max(0, min(100, soc)) / 100)
        if fh > 0:
            if red:
                ops.append(("tri", x + 4, y + h - 4 - fh, x + w - 4, y + h - 4 - fh, x + w - 4, y + h - 4, True))
                ops.append(("tri", x + 4, y + h - 4 - fh, x + 4, y + h - 4, x + w - 4, y + h - 4, True))
            else:
                ops.append(("box", x + 4, y + h - 3 - fh, w - 8, fh, True))


def build_ops_house(data, now, comm_err=False):
    src = (data or {}).get("sources") or {}
    p = src.get("power") or {}
    wx = src.get("weather") or {}
    lock = src.get("lock") or {}
    ops = []

    # 1 行目: 時刻・天気（9 時前は今日、以降は明日）・右に鍵（Mac から取るときだけ）
    hh = now[3] if now else 12
    if now:
        ops.append(("t", 2, 0, "{:02d}:{:02d}".format(now[3], now[4]), False, 1))
    else:
        ops.append(("t", 2, 0, DASH, False, 1))
    if wx.get("weather"):
        w = str(wx["weather"]).replace("時々", "/").replace("晴れ/", "晴/").replace("くもり", "曇")
        s = ("明日" if hh >= 9 else "今日") + w
        ops.append(("t", 60, 0, s[:6], False, 1))
    if comm_err:
        s = "通信エラー"
        ops.append(("t", W - 2 - text_width(s), 0, s, True, 1))
    elif lock.get("state") in ("locked", "unlocked", "partial"):
        locked = lock["state"] == "locked"
        s = "施錠" if locked else ("一部" if lock["state"] == "partial" else "開")
        x = W - 2 - text_width(s)
        icon_lock(ops, x - 17, 0, locked, not locked)
        ops.append(("t", x, 0, s, not locked, 1))
    else:
        sr = p.get("self_rate")
        if num(sr):
            s = "自給{}%".format(sr)
            ops.append(("t", W - 6 - text_width(s), 0, s, False, 1))
    ops.append(("hl", 0, W - 1, 17))

    sw, gw, bw, hw, soc = p.get("solar_w"), p.get("watts"), p.get("battery_w"), p.get("home_w"), p.get("battery_soc")
    day = num(sw) and sw >= FLOW_MIN_W

    # 左上: 太陽（夜は月）と発電
    if day:
        icon_sun(ops, 22, 36, 8)
        s = "{:.1f}".format(sw / 1000) if sw < 9950 else "{:.0f}".format(sw / 1000)
        ops.append(("t", 2, 52, s, False, 2))
        ops.append(("t", 4 + text_width(s, 2), 68, "kW", False, 1))
    else:
        icon_moon(ops, 22, 36, 9)
        ops.append(("t", 2, 54, "発電なし", False, 1))

    # 中央: 家と家で使う電気
    hx, hy, hwid, hh_ = 92, 24, 64, 52
    icon_house(ops, hx, hy, hwid, hh_)
    s = kw_short(hw)
    ops.append(("t", hx + (hwid - text_width(s)) // 2 - 2, hy + 27, s, False, 1))
    ops.append(("t", 88, 80, "家で使用", False, 1))

    # 右: 蓄電池
    low = num(soc) and soc <= 20
    icon_battery(ops, 206, 20, 32, 50, soc, low)
    s = "{}%".format(int(round(soc))) if num(soc) else DASH + "%"
    ops.append(("t", 222 - text_width(s) // 2, 72, s, low, 1))
    if num(bw) and bw > FLOW_MIN_W:
        s = "充電" + kw_short(bw)
    elif num(bw) and bw < -FLOW_MIN_W:
        s = "放電" + kw_short(bw)
    else:
        s = "待機"
    ops.append(("t", W - 8 - text_width(s), 104, s, False, 1))

    # 左下: 電柱と買電・売電
    icon_pylon(ops, 6, 92, 26)
    if num(gw) and gw <= -FLOW_MIN_W:
        ops.append(("t", 28, 104, "売" + kw_short(gw), True, 1))
    elif num(gw) and gw >= FLOW_MIN_W:
        ops.append(("t", 28, 104, "買" + kw_short(gw), gw > 3000, 1))
    else:
        ops.append(("t", 28, 104, "売買なし", False, 1))

    # 矢印（電気の向き）
    if day:
        arrow(ops, 44, 34, 84, 46)                       # 太陽 → 家
    if num(bw) and bw > FLOW_MIN_W:
        arrow(ops, 160, 54, 201, 54)                     # 家 → 蓄電池
    elif num(bw) and bw < -FLOW_MIN_W:
        arrow(ops, 201, 54, 160, 54)                     # 蓄電池 → 家
    if num(gw) and gw <= -FLOW_MIN_W:
        arrow(ops, 90, 76, 62, 98, True)                 # 家 → 電柱（売電は赤）
    elif num(gw) and gw >= FLOW_MIN_W:
        arrow(ops, 62, 98, 90, 76, gw > 3000)            # 電柱 → 家
    return ops


def build_ops(data, now, comm_err=False):
    if cfg("LAYOUT", "house") == "A":
        return build_ops_a(data, now, comm_err)
    return build_ops_house(data, now, comm_err)


# font16.bin の "%" は線が細く電子ペーパーで右下の丸が見えにくいので、太い 8x16 の形を手で用意する
_PCT = (
    "", "", "",
    ".##...##",
    "####..##",
    "####.##.",
    ".##..##.",
    "....##..",
    "...##...",
    "..##....",
    ".##..##.",
    ".##.####",
    "##..####",
    "##...##.",
    "", "",
)
PCT = bytes(b for r in _PCT for b in divmod(int((".." + r + "." * (14 - len(r))).replace(".", "0").replace("#", "1"), 2), 256))


def glyphs(f):
    """font16.bin から 1 文字の 32 バイトを返す関数を作る（無い文字は '?'）"""
    f.seek(0)
    h = f.read(2)
    n = (h[0] << 8) | h[1]

    def get(ch):
        code = ord(ch)
        lo, hi = 0, n - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            f.seek(2 + mid * 4)
            e = f.read(4)
            c = (e[0] << 8) | e[1]
            if c == code:
                f.seek(2 + n * 4 + ((e[2] << 8) | e[3]) * 32)
                return f.read(32)
            if c < code:
                lo = mid + 1
            else:
                hi = mid - 1
        return None if ch == "?" else get("?")
    return get


def render(ops, rect):
    """rect(層, x, y, w, h) で論理座標の黒/赤の矩形を塗る関数を受け取り、命令を描く。層 0=黒 1=赤"""
    with open(FONT_FILE, "rb") as f:
        get = glyphs(f)
        for op in ops:
            if op[0] == "hl":
                rect(0, op[1], op[3], op[2] - op[1] + 1, 1)
            elif op[0] == "ln":
                _, x0, y0, x1, y1, red, wd = op
                n = max(abs(x1 - x0), abs(y1 - y0), 1)
                o = wd // 2
                for i in range(n + 1):
                    rect(1 if red else 0, x0 + (x1 - x0) * i // n - o, y0 + (y1 - y0) * i // n - o, wd, wd)
            elif op[0] == "tri":
                _, ax, ay, bx, by, cx, cy, red = op
                pts = sorted(((ax, ay), (bx, by), (cx, cy)), key=lambda q: q[1])
                for y in range(pts[0][1], pts[2][1] + 1):
                    xs = []
                    for (px, py), (qx, qy) in ((pts[0], pts[1]), (pts[1], pts[2]), (pts[0], pts[2])):
                        if py != qy and min(py, qy) <= y <= max(py, qy):
                            xs.append(px + (qx - px) * (y - py) // (qy - py))
                    if xs:
                        rect(1 if red else 0, min(xs), y, max(xs) - min(xs) + 1, 1)
            elif op[0] == "disk":
                _, cx, cy, r, red, cut = op
                for dy in range(-r, r + 1):
                    for dx in range(-r, r + 1):
                        if dx * dx + dy * dy <= r * r + r:
                            if cut and (cx + dx - cut[0]) ** 2 + (cy + dy - cut[1]) ** 2 <= cut[2] ** 2:
                                continue
                            rect(1 if red else 0, cx + dx, cy + dy, 1, 1)
            elif op[0] == "box":
                _, x, y, w, h, fill = op
                if fill:
                    rect(0, x, y, w, h)
                else:
                    rect(0, x, y, w, 1)
                    rect(0, x, y + h - 1, w, 1)
                    rect(0, x, y, 1, h)
                    rect(0, x + w - 1, y, 1, h)
            else:
                _, x, y, s, red, sc = op
                layer = 1 if red else 0
                for ch in s:
                    cw = char_width(ch)
                    if x + cw * sc > W:
                        break
                    g = PCT if ch == "%" else get(ch)
                    if g:
                        for row in range(16):
                            bits = (g[row * 2] << 8) | g[row * 2 + 1]
                            if bits:
                                for col in range(16):
                                    if bits & (0x8000 >> col):
                                        rect(layer, x + col * sc, y + row * sc, sc, sc)
                    x += (cw + 2) * sc


# ---------- ここから実機 ----------

def parse_updated(s):
    """"2026-11-06T22:35:13+09:00" → (月, 日, 曜日, 時, 分)"""
    try:
        y, mo, d = int(s[0:4]), int(s[5:7]), int(s[8:10])
        wd = time.localtime(time.mktime((y, mo, d, 0, 0, 0, 0, 0)))[6]
        return (mo, d, wd, int(s[11:13]), int(s[14:16]))
    except Exception:
        return None


def run():
    import machine
    import network
    import framebuf
    import urequests
    from machine import Pin
    from epd2in13b import EPD, EPD_WIDTH, EPD_HEIGHT

    # SPI 共有の TFT / RFID が反応しないよう CS とリセットを High に保持
    Pin(17, Pin.OUT, value=1)
    Pin(20, Pin.OUT, value=1)
    epd_cs = Pin(10, Pin.OUT, value=1)
    Pin(9, Pin.OUT, value=1)
    Pin(21, Pin.OUT, value=1)
    time.sleep(1.0)
    print("=== 電力モニター表示を起動します ===")

    spi = machine.SPI(0, baudrate=2000000, polarity=0, phase=0, sck=Pin(18), mosi=Pin(19))
    epd = EPD(spi, epd_cs, Pin(11, Pin.OUT, value=1), Pin(12, Pin.OUT, value=1), Pin(22, Pin.IN))
    epd.init()
    buf_k = bytearray(EPD_WIDTH * EPD_HEIGHT // 8)
    buf_r = bytearray(EPD_WIDTH * EPD_HEIGHT // 8)
    fbs = (framebuf.FrameBuffer(buf_k, EPD_WIDTH, EPD_HEIGHT, framebuf.MONO_HLSB),
           framebuf.FrameBuffer(buf_r, EPD_WIDTH, EPD_HEIGHT, framebuf.MONO_HLSB))

    def rect(layer, x, y, w, h):
        # 論理(横長) (x, y) → 物理 (y, 249 - x)。旧 main.py の rotation=1 と同じ向き
        fbs[layer].fill_rect(y, EPD_HEIGHT - x - w, h, w, 0)

    led = Pin("LED", Pin.OUT)
    led.off()

    def show(ops):
        for b in (buf_k, buf_r):
            for i in range(len(b)):
                b[i] = 0xFF
        render(ops, rect)
        print("画面を書き換えています...")
        led.on()  # 書き換え中は基板の LED を点ける
        try:
            # パネルが途中で初期化前の状態に戻っても立ち直れるよう、毎回 init してから送る。
            # ディープスリープに入れると戻らなくなるので使わない
            def send():
                epd.init()
                t = time.ticks_ms()
                epd.display(buf_k, buf_r)
                return time.ticks_diff(time.ticks_ms(), t)

            # 書き換え（約24秒）中は BUSY=1 なので、すぐ戻ってきたらパネルが反応していない
            if send() < 2000:
                print("BUSY が 1 にならないので、パネルを初期化し直して再送します")
                if send() < 2000:
                    print("警告: パネル無反応（BUSY が 1 にならない）。配線・コネクタを確認")
                    # BUSY の線だけ外れていて書き換え自体は動いている場合に備え、終わるまで待つ
                    time.sleep(25)
        finally:
            led.off()
        print("書き換え完了")

    wlan = network.WLAN(network.STA_IF)

    def wifi():
        if wlan.isconnected():
            return True
        wlan.active(True)
        ip = cfg("WIFI_IP")
        if ip:
            try:
                wlan.ifconfig((ip, cfg("WIFI_NETMASK", "255.255.255.0"),
                               cfg("WIFI_GATEWAY", "192.168.1.1"), cfg("WIFI_DNS", "192.168.1.1")))
            except Exception as e:
                print("固定IP設定エラー:", e)
        ssid = cfg("WIFI_SSID", "")
        print("Wi-Fi接続中:", ssid)
        try:
            wlan.connect(ssid, cfg("WIFI_PASSWORD", ""))
        except Exception as e:
            print("Wi-Fi接続エラー:", e)
            return False
        for _ in range(20):
            if wlan.isconnected():
                print("Wi-Fi接続成功 IP:", wlan.ifconfig()[0])
                return True
            time.sleep(1)
        print("Wi-Fi接続失敗 status:", wlan.status())
        return False

    ntp_at = None

    def sync_ntp():
        nonlocal ntp_at
        try:
            import ntptime
            ntptime.settime()
            ntp_at = time.time()
            print("NTP同期OK")
        except Exception as e:
            print("NTP失敗:", e)

    def now_jst():
        if ntp_at is None:
            return None
        t = time.localtime(time.time() + 9 * 3600)
        return (t[1], t[2], t[6], t[3], t[4])

    url = cfg("SERVER_URL", DEFAULT_URL)
    host = url.split("/")[2].split(":")[0]
    lan = None
    if cfg("DATA_SOURCE", "lan") == "lan":
        import lan_source
        lan = lan_source.Reader()
        print("データ: 家の LAN から直接（ECHONET Lite）")
    else:
        print("データ: Mac から", url)

    def fetch():
        nonlocal url
        if lan:
            if ntp_at is None:
                raise OSError("時刻が未取得（NTP）")
            d = lan.display_data(time.localtime(time.time() + 9 * 3600), urequests)
            if cfg("LOCK_FROM_MAC", True):  # 玄関の鍵だけ Mac から（取れなくても電力の表示はそのまま）
                gc.collect()
                try:
                    r = urequests.get(FALLBACK_URL, timeout=5)
                    try:
                        lk = (r.json().get("sources") or {}).get("lock") if r.status_code == 200 else None
                    finally:
                        r.close()
                    if lk:
                        d["sources"]["lock"] = lk
                except Exception as e:
                    print("鍵の取得失敗（Mac）:", e)
            return d
        gc.collect()
        if host.endswith(".local") and url != FALLBACK_URL:
            import socket
            try:
                socket.getaddrinfo(host, 80)
            except Exception:
                print("mDNS で", host, "が見つからないので", FALLBACK_URL, "を使います")
                url = FALLBACK_URL
        r = urequests.get(url, timeout=10)
        try:
            if r.status_code != 200:
                raise OSError("HTTP %d" % r.status_code)
            return r.json()
        finally:
            r.close()

    interval = max(1, int(cfg("UPDATE_MIN", 5))) * 60
    data = None
    fails = 0
    last = None
    while True:
        try:
            ok = wifi()
            if ok and (ntp_at is None or time.time() - ntp_at > 6 * 3600):
                sync_ntp()
            if not ok:
                raise OSError("Wi-Fi未接続")
            data = fetch()
            fails = 0
            print("取得OK", data.get("updated"))
        except Exception as e:
            fails += 1
            print("取得失敗 (%d回連続):" % fails, e)
        gc.collect()
        if data is not None or fails >= 3:
            now = now_jst() or parse_updated((data or {}).get("updated") or "")
            ops = build_ops(data, now, fails >= 3)
            key = repr(ops)
            if key != last:
                try:
                    show(ops)
                    last = key
                except Exception as e:
                    print("描画エラー:", e)
            ops = None
        gc.collect()
        # 書き換え（約20秒）の分ずれないよう、次の区切り（1分ごとなら毎分 2 秒）まで待つ
        time.sleep(interval - (time.time() - 2) % interval)


if __name__ == "__main__":
    run()
