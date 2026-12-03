"""Nature Remo E（スマートメーター）の値を扱う純粋ロジック。

MicroPython と PC の Python の両方で動くように、標準機能だけで書いている。
ネットワークや LED には触らないので、PC 上の pytest でテストできる。

Nature Remo Cloud API の GET /1/appliances は、スマートメーターについて
  {"type": "EL_SMART_METER", "smart_meter": {"echonetlite_properties": [
      {"name": "measured_instantaneous", "epc": 231, "val": "512", "updated_at": "..."}, ...]}}
のような形で ECHONET Lite のプロパティを返す。val は 10 進の文字列。
"""
try:
    import ujson as json
except ImportError:
    import json

# ECHONET Lite 低圧スマート電力量メータの EPC
EPC_COEFFICIENT = 211        # 0xD3 係数
EPC_DIGITS = 215             # 0xD7 積算電力量の有効桁数
EPC_NORMAL_CUMULATIVE = 224  # 0xE0 積算電力量（正方向＝買電）
EPC_UNIT = 225               # 0xE1 積算電力量の単位
EPC_REVERSE_CUMULATIVE = 227 # 0xE3 積算電力量（逆方向＝売電）
EPC_INSTANT_POWER = 231      # 0xE7 瞬時電力 [W]

# 0xE1 の値 → kWh への倍率
UNIT_TABLE = {
    0: 1.0, 1: 0.1, 2: 0.01, 3: 0.001, 4: 0.0001,
    10: 10.0, 11: 100.0, 12: 1000.0, 13: 10000.0,
}

_MARKER = b'"echonetlite_properties"'


class NoSmartMeter(Exception):
    pass


def extract_properties(raw, index=0):
    """/1/appliances の応答（bytes）から、スマートメーターのプロパティを {epc: val文字列} で返す。

    応答全体を json.loads するとメモリを食う（家電が多いと数十KB）ので、
    "echonetlite_properties": [ ... ] の部分だけを切り出して読む。
    index でスマートメーターが複数あるときの何台目かを選ぶ（通常 0）。
    """
    if isinstance(raw, str):
        raw = raw.encode()
    pos = -1
    for _ in range(index + 1):
        pos = raw.find(_MARKER, pos + 1)
        if pos < 0:
            raise NoSmartMeter("スマートメーター（Remo E）の情報が応答にありません")
    start = raw.find(b"[", pos)
    end = raw.find(b"]", start)  # プロパティ内に [ ] は出てこない
    if start < 0 or end < 0:
        raise ValueError("応答が途中で切れています")
    items = json.loads(raw[start:end + 1])
    props = {}
    for it in items:
        try:
            props[int(it["epc"])] = str(it["val"])
        except (KeyError, ValueError, TypeError):
            pass
    return props


def _int(props, epc, default=None):
    v = props.get(epc)
    if v is None or v == "":
        return default
    try:
        return int(v)
    except ValueError:
        try:
            return int(v, 16)
        except ValueError:
            return default


def to_signed32(v):
    if v is not None and v >= 0x80000000:
        v -= 0x100000000
    return v


class MeterReading:
    """1 回分の読み取り結果。"""

    def __init__(self, power_w, import_kwh, export_kwh, wrap_kwh):
        self.power_w = power_w        # 瞬時電力 W（売電中はマイナスのことがある）
        self.import_kwh = import_kwh  # 買電の積算 kWh
        self.export_kwh = export_kwh  # 売電の積算 kWh（なければ None）
        self.wrap_kwh = wrap_kwh      # 積算値が一周する量 kWh（桁あふれ補正用）

    def as_dict(self):
        return {"power_w": self.power_w, "import_kwh": self.import_kwh,
                "export_kwh": self.export_kwh}


def parse_reading(props):
    power = to_signed32(_int(props, EPC_INSTANT_POWER))
    coef = _int(props, EPC_COEFFICIENT, 1) or 1
    unit = UNIT_TABLE.get(_int(props, EPC_UNIT, 0), 1.0)
    scale = coef * unit

    def kwh(epc):
        raw = _int(props, epc)
        return None if raw is None else round(raw * scale, 4)

    digits = _int(props, EPC_DIGITS)
    wrap = (10 ** digits) * scale if digits else None
    return MeterReading(power, kwh(EPC_NORMAL_CUMULATIVE), kwh(EPC_REVERSE_CUMULATIVE), wrap)


def kwh_delta(start, now, wrap=None):
    """積算値の差分。メーターの桁あふれ（一周して 0 に戻る）を補正する。"""
    if start is None or now is None:
        return None
    d = now - start
    if d < 0 and wrap:
        d += wrap
    return max(0.0, round(d, 4))


class LevelClassifier:
    """消費電力を段階に分ける。境目でパタパタしないようヒステリシスを持つ。

    thresholds=[500, 1500, 3000] なら 0:〜500W 1:〜1500W 2:〜3000W 3:3000W〜
    """

    def __init__(self, thresholds, hysteresis=50):
        self.thresholds = sorted(thresholds)
        self.hyst = hysteresis
        self.level = None

    def update(self, power_w):
        if power_w is None:
            return self.level
        raw = 0
        for t in self.thresholds:
            if power_w >= t:
                raw += 1
        if self.level is None or raw == self.level:
            self.level = raw
            return self.level
        if raw > self.level:
            # 上がるときは境目を hyst 分超えてから
            if power_w >= self.thresholds[raw - 1] + self.hyst:
                self.level = raw
            elif raw - 1 > self.level:
                self.level = raw - 1
        else:
            # 下がるときは境目を hyst 分下回ってから
            if power_w < self.thresholds[self.level - 1] - self.hyst:
                self.level = raw
        return self.level


class Alarm:
    """しきい値を超えた状態が続いたら 1 回だけ知らせる。

    - on_w 以上が confirm 回連続 → 発報（True を返す）
    - off_w 未満に下がったら解除。解除後 cooldown_s 秒は再発報しない
    """

    def __init__(self, on_w, off_w=None, confirm=2, cooldown_s=600):
        self.on_w = on_w
        self.off_w = on_w * 0.9 if off_w is None else off_w
        self.confirm = confirm
        self.cooldown_s = cooldown_s
        self.active = False
        self._count = 0
        self._last_fire = None

    def update(self, power_w, now):
        if power_w is None:
            return False
        if self.active:
            if power_w < self.off_w:
                self.active = False
                self._count = 0
            return False
        if power_w >= self.on_w:
            self._count += 1
        else:
            self._count = 0
        if self._count >= self.confirm:
            if self._last_fire is not None and now - self._last_fire < self.cooldown_s:
                return False
            self.active = True
            self._last_fire = now
            return True
        return False


class AwayUsageWatch:
    """（在室センサー連携用）不在なのに電力が多い状態が続いたら知らせる。

    occupied が None（在室センサー未設定・取得失敗）のときは何もしない。
    """

    def __init__(self, threshold_w, minutes=15):
        self.threshold_w = threshold_w
        self.hold_s = minutes * 60
        self._since = None
        self.fired = False

    def update(self, power_w, occupied, now):
        if occupied is None or power_w is None:
            return False
        if occupied or power_w < self.threshold_w:
            self._since = None
            self.fired = False
            return False
        if self._since is None:
            self._since = now
        if not self.fired and now - self._since >= self.hold_s:
            self.fired = True
            return True
        return False


class History:
    """一定間隔（既定 5 分）ごとの平均電力をリングバッファで持つ（既定 24 時間分）。"""

    def __init__(self, bucket_s=300, size=288):
        self.bucket_s = bucket_s
        self.size = size
        self.points = []  # [(バケット開始時刻, 平均W)]
        self._bucket = None
        self._sum = 0
        self._n = 0

    def add(self, now, power_w):
        if power_w is None:
            return
        b = now - now % self.bucket_s
        if self._bucket is not None and b != self._bucket:
            self._flush()
        self._bucket = b
        self._sum += power_w
        self._n += 1

    def _flush(self):
        if self._n:
            self.points.append((self._bucket, int(self._sum / self._n)))
            if len(self.points) > self.size:
                self.points = self.points[-self.size:]
        self._sum = 0
        self._n = 0

    def series(self):
        """確定済みの点＋集計中の点。"""
        pts = list(self.points)
        if self._n:
            pts.append((self._bucket, int(self._sum / self._n)))
        return pts


class DailyEnergy:
    """その日の使用量 kWh（日付が変わった時点の積算値との差）。"""

    def __init__(self, day=None, start_kwh=None):
        self.day = day
        self.start_kwh = start_kwh

    def update(self, day, kwh):
        """日付が変わったら True（保存のきっかけ用）。"""
        if kwh is None:
            return False
        if self.day != day or self.start_kwh is None:
            self.day = day
            self.start_kwh = kwh
            return True
        return False

    def today(self, kwh, wrap=None):
        return kwh_delta(self.start_kwh, kwh, wrap)


class PollPacer:
    """API の呼び出し間隔を決める。

    Nature Remo Cloud API は 1 トークンあたり 5 分で 30 回まで（同じトークンを使う
    他のアプリ・スクリプトと共有）。既定は 60 秒ごと。失敗やレート超過(429)のときは
    間隔を倍々に伸ばし（最大 max_s）、成功したら元に戻す。
    """

    MIN_INTERVAL = 15  # 5 分 20 回。ほかの利用分を残すため、これより短くはしない

    def __init__(self, interval_s=60, max_s=900):
        self.base = max(self.MIN_INTERVAL, interval_s)
        self.max_s = max_s
        self.current = self.base

    def on_success(self):
        self.current = self.base
        return self.current

    def on_failure(self, rate_limited=False, retry_after=None):
        if retry_after:
            self.current = min(self.max_s, max(self.base, int(retry_after)))
        else:
            factor = 4 if rate_limited else 2
            self.current = min(self.max_s, self.current * factor)
        return self.current


def contract_alarm_w(contract_ampere, ratio=0.8, volts=100):
    """契約アンペアからアラームの W を出す（日本の従量電灯: 1A ≒ 100W）。"""
    return int(contract_ampere * volts * ratio)


def sparkline_svg(points, width=600, height=180, color="#e8590c",
                  left_label="", right_label="", empty_msg=None, zero_based=True):
    """[(t, W), ...] から折れ線グラフの SVG を作る（Web ページ用）。

    縦軸は 0W（売電でマイナスがあればその最小値）から最大値まで。
    最大・最小の値と、左右の端に時刻ラベルを描く。マイナス（売電）は青で塗る。
    zero_based=False なら縦軸を値の範囲に合わせて拡大する（小さな変化が見える）。
    """
    if len(points) < 2:
        return "<p>%s</p>" % (empty_msg or "グラフはデータがたまると表示されます")
    t0 = points[0][0]
    t1 = points[-1][0]
    span = (t1 - t0) or 1
    ws = [p[1] for p in points]
    if zero_based:
        hi = max(max(ws), 100)
        lo = min(min(ws), 0)
    else:
        hi, lo = max(ws), min(ws)
        if hi - lo < 100:  # 最低 100W の幅を持たせる
            mid = (hi + lo) // 2
            hi, lo = mid + 50, mid - 50
    rng = (hi - lo) or 1
    pl, pr, pt, pb = 4, 4, 18, 20  # 余白（上に最大値、下に時刻）
    ih = height - pt - pb

    def y(w):
        return pt + (hi - w) * ih / rng

    coords = []
    for t, w in points:
        x = pl + (t - t0) * (width - pl - pr) / span
        coords.append("%d,%d" % (x, y(w)))
    y0 = y(0) if lo <= 0 <= hi else None
    parts = ["<svg viewBox='0 0 %d %d' width='100%%' style='max-width:%dpx;background:#fafafa;border:1px solid #ddd'>"
             % (width, height, width)]
    if y0 is not None:
        parts.append("<line x1='%d' x2='%d' y1='%d' y2='%d' stroke='#bbb' stroke-dasharray='3 3'/>"
                     % (pl, width - pr, y0, y0))
    if lo < 0 and y0 is not None:
        parts.append("<rect x='%d' y='%d' width='%d' height='%d' fill='#1971c2' opacity='0.06'/>"
                     % (pl, y0, width - pl - pr, pt + ih - y0))
    parts.append("<polyline fill='none' stroke='%s' stroke-width='2' stroke-linejoin='round' points='%s'/>"
                 % (color, " ".join(coords)))
    parts.append("<text x='6' y='13' font-size='12' fill='#666'>%dW</text>" % hi)
    if lo < 0 and y0 is not None:
        parts.append("<text x='6' y='%d' font-size='12' fill='#666'>0W</text>" % (y0 - 3))
    elif lo > 0:
        parts.append("<text x='6' y='%d' font-size='12' fill='#666'>%dW</text>" % (pt + ih - 3, lo))
    if lo < 0:
        parts.append("<text x='6' y='%d' font-size='12' fill='#1971c2'>%dW（売電）</text>" % (pt + ih - 3, lo))
    parts.append("<text x='%d' y='%d' font-size='12' fill='#666'>%s</text>" % (pl, height - 5, left_label))
    parts.append("<text x='%d' y='%d' font-size='12' fill='#666' text-anchor='end'>%s</text>"
                 % (width - pr, height - 5, right_label))
    parts.append("</svg>")
    return "".join(parts)
