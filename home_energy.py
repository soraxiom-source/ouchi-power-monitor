"""Remo E がつながっている ECHONET Lite 機器（太陽光・蓄電池・分電盤）の値を読む。

GET /1/echonetlite/appliances の各機器の properties は {"epc": "e0", "val": "0000"} のように
16 進の文字列で返る（epc が数値のこともあるので両方受け付ける）。
MicroPython でも動くよう標準機能だけで書いている。
"""

SOLAR = "EL_SOLAR_POWER"
BATTERY = "EL_STORAGE_BATTERY"
DIST = "EL_POWER_DIST_METER"
METER = "EL_SMART_METER"

# 蓄電池の運転モード / 動作状態（EPC 0xDA / 0xCF）
BATTERY_MODES = {
    0x40: "その他", 0x41: "急速充電", 0x42: "充電", 0x43: "放電", 0x44: "待機",
    0x45: "テスト", 0x46: "自動", 0x48: "再起動", 0x49: "実効容量再計算",
}
# 積算電力量の単位（分電盤 0xC2 / メーター 0xE1）
UNIT_TABLE = {0: 1.0, 1: 0.1, 2: 0.01, 3: 0.001, 4: 0.0001,
              10: 10.0, 11: 100.0, 12: 1000.0, 13: 10000.0}


def _epc(v):
    if isinstance(v, int):
        return v
    s = str(v).strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    try:
        return int(s, 16)
    except ValueError:
        return None


def props_map(props):
    """[{"epc": "e0", "val": "0000"}, ...] → {0xE0: "0000"}"""
    out = {}
    for p in props or []:
        e = _epc(p.get("epc"))
        if e is not None and p.get("val") not in (None, ""):
            out[e] = str(p.get("val"))
    return out


def hexint(m, epc, signed=False):
    v = m.get(epc)
    if v is None:
        return None
    s = v.strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    try:
        n = int(s, 16)
    except ValueError:
        return None
    if signed:
        bits = len(s) * 4
        if n >= 1 << (bits - 1):
            n -= 1 << bits
    # 0x7FFFFFFE / 0xFFFFFFFE などは「計測できない」を表す
    if not signed and len(s) >= 4 and n >= (1 << (len(s) * 4)) - 2:
        return None
    if signed and len(s) >= 4 and n in ((1 << (len(s) * 4 - 1)) - 1, (1 << (len(s) * 4 - 1)) - 2,
                                        -(1 << (len(s) * 4 - 1)), -(1 << (len(s) * 4 - 1)) + 1):
        return None
    return n


def parse_solar(m):
    w = hexint(m, 0xE0)
    total = hexint(m, 0xE1)
    return {"power_w": w, "total_kwh": None if total is None else round(total * 0.001, 3)}


def parse_battery(m):
    mode = hexint(m, 0xDA)
    status = hexint(m, 0xCF)
    chg = hexint(m, 0xA8)
    dis = hexint(m, 0xA9)
    return {
        "power_w": hexint(m, 0xD3, signed=True),  # + 充電 / − 放電
        "soc": hexint(m, 0xE4),                   # 残量 %
        "remaining_wh": hexint(m, 0xE2),
        "capacity_wh": hexint(m, 0xA0),
        "mode": BATTERY_MODES.get(mode, None if mode is None else "0x%02X" % mode),
        "status": BATTERY_MODES.get(status, None if status is None else "0x%02X" % status),
        "charged_kwh": None if chg is None else round(chg * 0.001, 3),
        "discharged_kwh": None if dis is None else round(dis * 0.001, 3),
    }


def parse_dist(m):
    unit = UNIT_TABLE.get(hexint(m, 0xC2) or 0, 1.0)
    fwd = hexint(m, 0xC0)
    rev = hexint(m, 0xC1)
    return {
        "power_w": hexint(m, 0xC6, signed=True),
        "import_kwh": None if fwd is None else round(fwd * unit, 3),
        "export_kwh": None if rev is None else round(rev * unit, 3),
    }


def parse_echonet(appliances):
    """/1/echonetlite/appliances の応答から、太陽光・蓄電池・分電盤を取り出す（1 台目）。"""
    if isinstance(appliances, dict):
        appliances = appliances.get("appliances")
    out = {"solar": None, "battery": None, "dist": None}
    for a in appliances or []:
        if not isinstance(a, dict):
            continue
        t = a.get("type")
        m = props_map(a.get("properties"))
        if t == SOLAR and out["solar"] is None:
            out["solar"] = parse_solar(m)
        elif t == BATTERY and out["battery"] is None:
            out["battery"] = parse_battery(m)
        elif t == DIST and out["dist"] is None:
            out["dist"] = parse_dist(m)
    return out


def home_power(grid_w, solar_w=None, battery_w=None):
    """家で使っている電力 W = 発電 + 買電(売電はマイナス) − 蓄電池の充電(放電はマイナス)。"""
    if grid_w is None:
        return None
    w = grid_w + (solar_w or 0) - (battery_w or 0)
    if w < -150:
        # 充電が「発電 + 買電」より大きい = 測定値どうしが食い違っている。0 と出すと誤解されるので「不明」にする
        return None
    return max(0, w)
