# lan_source.py: Mac なしで、家の LAN の蓄電池の装置（オムロン PCS-RP1A）から ECHONET Lite で直接読む（読むだけ）
# Nature の API は使わないので回数制限は関係ない。/api/display と同じ形の dict を作り、main.py の build_ops にそのまま渡す。
# 中身は ../echonet_lan.py と ../home_energy.py を MicroPython 向けに移したもの。
import json
import socket
import time

PORT = 3610
SEOJ = b"\x05\xff\x01"
SOLAR = b"\x02\x79\x1f"
BATTERY = b"\x02\x7d\x1f"
METERING = b"\x02\x87\x01"
UNITS = {0: 1.0, 1: 0.1, 2: 0.01, 3: 0.001, 4: 0.0001, 10: 10.0, 11: 100.0, 12: 1000.0, 13: 10000.0}
DAY_FILE = "day.json"  # その日 0 時の積算値（1 日 1 回だけ書く）
# 天気コード（WMO）→ 日本語（../battery_insight.py と同じ）
WEATHER_JA = (
    ((0,), "快晴"), ((1,), "晴れ"), ((2,), "晴れ時々くもり"), ((3,), "くもり"),
    ((45, 48), "霧"), ((51, 53, 55, 56, 57), "霧雨"), ((61, 63, 80, 81), "雨"),
    ((65, 82), "強い雨"), ((66, 67), "着氷性の雨"), ((71, 73, 75, 77, 85, 86), "雪"),
    ((95, 96, 99), "雷雨"),
)
OPEN_METEO = ("https://api.open-meteo.com/v1/forecast?latitude=35.69&longitude=139.75"
              "&timezone=Asia%2FTokyo&forecast_days=2&daily=weather_code")


def uint(b):
    n = 0
    for c in b:
        n = (n << 8) | c
    return n


def value(b, signed=False):
    """ECHONET の数値。「計測できない」(0x7FFFFFFE など) は None"""
    if not b:
        return None
    n, bits = uint(b), len(b) * 8
    if signed:
        if n >= 1 << (bits - 1):
            n -= 1 << bits
        if len(b) >= 2 and n in ((1 << (bits - 1)) - 1, (1 << (bits - 1)) - 2, -(1 << (bits - 1)), -(1 << (bits - 1)) + 1):
            return None
    elif len(b) >= 2 and n >= (1 << bits) - 2:
        return None
    return n


def channels(v, size):
    """BE / BA の「開始ch, ch数, 値…」→ ch ごとの bytes"""
    if not v or len(v) < 2:
        return []
    return [v[2 + i * size:2 + (i + 1) * size] for i in range(v[1]) if len(v) >= 2 + (i + 1) * size]


MCAST = "224.0.23.0"


class Reader:
    """装置への問い合わせはマルチキャスト（224.0.23.0）で送る。この装置は Pico からの個別あて（ユニキャスト）には
    最初の 1 回しか答えないが、マルチキャストには毎回答える。太陽光・蓄電池・分電盤メータリングは家に 1 台ずつなので、
    答えた機器の IP をそのまま使えばよく、装置の IP が DHCP で変わっても何もしなくてよい"""

    def __init__(self, timeout=2.0):
        self.ip = None  # 最後に答えた装置の IP（表示・確認用）
        self.timeout = timeout
        self.tid = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("0.0.0.0", PORT))
        try:
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, bytes((224, 0, 23, 0, 0, 0, 0, 0)))
        except Exception as e:
            print("マルチキャスト参加失敗:", e)
        self.day = None
        try:
            with open(DAY_FILE) as f:
                self.day = json.load(f)
        except Exception:
            pass
        self.weather = None
        self.weather_at = None

    def get(self, eoj, epcs):
        """装置はときどき答えないので 3 回まで聞き直す"""
        for n in range(3):
            try:
                return self.get1(eoj, epcs)
            except OSError:
                if n == 2:
                    raise

    def get1(self, eoj, epcs):
        self.tid = (self.tid + 1) & 0xFFFF
        tid = bytes((self.tid >> 8, self.tid & 0xFF))
        req = bytearray(b"\x10\x81" + tid + SEOJ + eoj + bytes((0x62, len(epcs))))
        for e in epcs:
            req += bytes((e, 0))
        self.sock.sendto(req, (MCAST, PORT))
        end = time.ticks_add(time.ticks_ms(), int(self.timeout * 1000))
        while True:
            left = time.ticks_diff(end, time.ticks_ms())
            if left <= 0:
                break
            self.sock.settimeout(max(0.05, left / 1000))
            try:
                data, frm = self.sock.recvfrom(1024)
            except OSError:
                break
            # 自分あての応答（Get_Res 0x72 / 一部だけ答えた Get_SNA 0x52）で、TID と機器が合うものだけ
            if len(data) < 12 or data[2:4] != tid or data[4:7] != eoj or data[10] not in (0x72, 0x52):
                continue
            if frm[0] != self.ip:
                print("蓄電池の装置:", frm[0])
                self.ip = frm[0]
            props, i = {}, 12
            for _ in range(data[11]):
                epc, pdc = data[i], data[i + 1]
                props[epc] = data[i + 2:i + 2 + pdc]
                i += 2 + pdc
            return props
        raise OSError("蓄電池の装置から応答がありません")

    def read(self):
        """装置の生の値（W と積算 kWh）"""
        m = self.get(METERING, [0xC6, 0xC0, 0xC1, 0xC2, 0xBE, 0xBA])
        s = self.get(SOLAR, [0xE0, 0xE1])
        b = self.get(BATTERY, [0xD3, 0xE4, 0xA8, 0xA9])
        unit = UNITS.get(value(m.get(0xC2)) or 0, 1.0)

        def kwh(v, u):
            return None if v is None else round(v * u, 3)
        be = channels(m.get(0xBE), 4)
        ba = channels(m.get(0xBA), 8)
        ext = value(be[0], True) if be else None
        return {
            "grid_w": value(m.get(0xC6), True),           # + 買電 / − 売電
            "imp_kwh": kwh(value(m.get(0xC0)), unit),
            "exp_kwh": kwh(value(m.get(0xC1)), unit),
            "ext_w": None if ext is None else -ext,       # ch1 は外部機器（マイナスが発電）。発電をプラスにする
            "ext_kwh": kwh(value(ba[0][4:]), unit) if ba else None,
            "solar_w": value(s.get(0xE0)),
            "solar_kwh": kwh(value(s.get(0xE1)), 0.001),
            "batt_w": value(b.get(0xD3), True),           # + 充電 / − 放電
            "soc": value(b.get(0xE4)),
            "chg_kwh": kwh(value(b.get(0xA8)), 0.001),
            "dis_kwh": kwh(value(b.get(0xA9)), 0.001),
        }

    def today(self, r, date):
        """0 時の積算値との差で今日の kWh を出す。日が変わったら（またはファイルが無ければ）今の値を記録する"""
        keys = ("imp_kwh", "exp_kwh", "solar_kwh", "ext_kwh", "chg_kwh", "dis_kwh")
        if not self.day or self.day.get("date") != date:
            self.day = {"date": date}
            for k in keys:
                self.day[k] = r[k]
            try:
                with open(DAY_FILE, "w") as f:
                    json.dump(self.day, f)
            except Exception as e:
                print("day.json 書き込み失敗:", e)
        out = {}
        for k in keys:
            a, b = self.day.get(k), r[k]
            if a is None and b is not None:
                self.day[k] = a = b  # 途中から読めるようになった値はそこから数える（ファイルは書き直さない）
            out[k] = None if a is None or b is None or b < a else round(b - a, 3)
        return out

    def fetch_weather(self, urequests, hour):
        """Open-Meteo（キー不要）から 1 時間に 1 回だけ。9 時前は今日、それ以降は明日の天気（Mac 版と同じ）"""
        if self.weather_at is not None and time.ticks_diff(time.ticks_ms(), self.weather_at) < 3600000:
            return self.weather
        self.weather_at = time.ticks_ms()
        try:
            r = urequests.get(OPEN_METEO, timeout=15)
            try:
                codes = r.json()["daily"]["weather_code"]
            finally:
                r.close()
            code = codes[0 if hour < 9 else 1]
            self.weather = None
            for cs, name in WEATHER_JA:  # MicroPython の next() は既定値を取れないのでループで
                if code in cs:
                    self.weather = name
        except Exception as e:
            print("天気の取得失敗:", e)
            self.weather = None
            self.weather_at = time.ticks_add(time.ticks_ms(), -3000000)  # 失敗したら 10 分後にもう一度
        return self.weather

    def display_data(self, t, urequests=None):
        """t = JST の time.localtime()。/api/display と同じ形で返す"""
        r = self.read()
        date = "%04d-%02d-%02d" % (t[0], t[1], t[2])
        d = self.today(r, date)
        ext_pos = max(0, r["ext_w"]) if r["ext_w"] is not None else 0
        gen_w = None if r["solar_w"] is None else r["solar_w"] + ext_pos
        home = None
        if r["grid_w"] is not None:
            home = r["grid_w"] + (gen_w or 0) - (r["batt_w"] or 0)
            home = None if home < -150 else max(0, home)  # 食い違いは「不明」（Mac 版と同じ）
        gen = None
        if d["solar_kwh"] is not None or d["ext_kwh"] is not None:
            gen = round((d["solar_kwh"] or 0) + (d["ext_kwh"] or 0), 3)
        use = None
        if d["imp_kwh"] is not None and d["exp_kwh"] is not None:
            use = round(max(0.0, d["imp_kwh"] + (gen or 0) - d["exp_kwh"] - (d["chg_kwh"] or 0) + (d["dis_kwh"] or 0)), 3)
        power = {
            "watts": r["grid_w"], "home_w": home, "solar_w": gen_w,
            "battery_soc": r["soc"], "battery_w": r["batt_w"],
            "today_kwh": d["imp_kwh"], "today_export_kwh": d["exp_kwh"], "today_gen_kwh": gen,
            "today_use_kwh": use,
            "self_rate": None if not use else round(max(0.0, 1 - d["imp_kwh"] / use) * 100),
        }
        src = {"power": power}
        if urequests:
            w = self.fetch_weather(urequests, t[3])
            if w:
                src["weather"] = {"weather": w}
        updated = "%sT%02d:%02d:%02d+09:00" % (date, t[3], t[4], t[5])
        return {"updated": updated, "error": None, "sources": src}
