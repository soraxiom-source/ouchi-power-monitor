#!/usr/bin/env python3
"""Nature Remo E の電力を Mac で見る（Python 3.8 以上、追加ライブラリ不要）。

  python3 mac_monitor.py            # ターミナル表示 + http://localhost:8765 でダッシュボード
  python3 mac_monitor.py --once     # 1 回だけ取得して表示（トークンの確認用）

トークンは次の順で探す:
  1. 環境変数 NATURE_REMO_TOKEN
  2. macOS キーチェーン（サービス名 nature-remo-token）
  3. config.py の NATURE_REMO_TOKEN（Git には入れない）

取得するもの（Nature Remo Cloud API、1 トークン 5 分 30 回まで）:
  - /1/appliances           毎分: スマートメーターの値と、家電の状態（エアコンの設定など）
  - /1/devices              5 分ごと: Remo 本体のセンサー（温度・湿度・照度・人感）
  - /1/echonetlite/appliances 毎分: Remo E がつながっている太陽光・蓄電池・分電盤（あれば）
値は log/power_YYYY-MM.csv に追記し、時間別・日別・月別の買電/売電はここから計算する。
判定ロジックは remo_logic.py にまとめてあり、Pico W にそのまま持っていける。
"""
import argparse
import csv
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import battery_insight as bi  # noqa: E402
import echonet_lan as lan  # noqa: E402
import energy_stats as es  # noqa: E402
import home_energy as he  # noqa: E402
import remo_logic as rl  # noqa: E402
import tariffs as tf  # noqa: E402
import weather as wx  # noqa: E402
try:
    import switchbot as sbm  # noqa: E402  iPad 画面用（なくても電力モニターは動く）
except Exception as _e:  # pragma: no cover
    sbm = None
    print("switchbot.py を読み込めません:", _e, flush=True)
SB = None
try:
    import ipad_history as ih  # noqa: E402
except Exception as _e:  # pragma: no cover
    ih = None
    print("ipad_history.py を読み込めません:", _e, flush=True)
try:
    import range_report as rangem  # noqa: E402  patch_range_20261112
except Exception:
    rangem = None
try:
    import bill as billm  # noqa: E402  patch_bill_20261107
except Exception as _e:  # pragma: no cover
    billm = None
    print("bill.py を読み込めません:", _e, flush=True)
try:
    import place as placem  # noqa: E402  patch_settings_20261107
except Exception as _e:  # pragma: no cover
    placem = None
    print("place.py を読み込めません:", _e, flush=True)
try:
    import tv_cast  # noqa: E402  patch_tv_20261107
except Exception as _e:  # pragma: no cover
    tv_cast = None
    print("tv_cast.py を読み込めません:", _e, flush=True)


def _tv_payload():
    try:
        return tv_cast.payload().get("tvs") if tv_cast else None
    except Exception:
        return None
try:
    import aircon_history as ach  # noqa: E402  patch_aircon_20261107
except Exception as _e:  # pragma: no cover
    ach = None
    print("aircon_history.py を読み込めません:", _e, flush=True)
try:
    import appliances as apm  # noqa: E402  patch_appliances_20261112
except Exception:
    apm = None
try:
    import forecast24 as f24  # noqa: E402  patch_forecast24_20261112
except Exception:
    f24 = None
try:
    import pages_api as pam  # noqa: E402  patch_pages_20261107
except Exception as _e:
    pam = None
    print("pages_api.py を読み込めません:", _e, flush=True)

try:
    import config  # noqa: E402
except ImportError:
    config = None

try:
    import nfc_tags as nfcm  # noqa: E402  NFC タグ機能（公開版には含めていない）
    nfcm.setup(lambda: SB, lambda t, m: notify(t, m))
except ModuleNotFoundError:
    nfcm = None
except Exception as _e:
    nfcm = None
    print("nfc_tags.py を読み込めません:", _e, flush=True)

try:
    import house_api as housem  # noqa: E402  patch_house_20261119
except Exception as _e:
    housem = None
    print("house_api.py を読み込めません:", _e, flush=True)

API_BASE = "https://api.nature.global"
API_URL = API_BASE + "/1/appliances"
JST = dt.timezone(dt.timedelta(hours=9))


def cfg(name, default):
    return getattr(config, name, default) if config else default


# ---------------------------------------------------------------- トークン

def load_token():
    tok = os.environ.get("NATURE_REMO_TOKEN")
    if tok:
        return tok.strip()
    if sys.platform == "darwin":
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", "nature-remo-token", "-w"],
                capture_output=True, text=True, timeout=10)
            if out.returncode == 0 and out.stdout.strip():
                return out.stdout.strip()
        except Exception:
            pass
    tok = cfg("NATURE_REMO_TOKEN", None)
    if tok and "YOUR" not in tok:
        return tok.strip()
    sys.exit("トークンが見つかりません。README_ja.md の「トークンの置き方」を見てください。")


# ---------------------------------------------------------------- API

class RateLimited(Exception):
    def __init__(self, retry_after=None):
        super().__init__("API の回数制限にかかりました")
        self.retry_after = retry_after


def api_get(token, url):
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "User-Agent": "power-monitor/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read(), r.headers.get("X-Rate-Limit-Remaining")
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise RateLimited(e.headers.get("Retry-After"))
        if e.code == 401:
            raise RuntimeError("トークンが無効です（401）。home.nature.global で発行し直してください")
        raise


def fetch_reading(token, meter_index=0):
    """/1/appliances を 1 回読み、(MeterReading, 残り回数, 応答全体の JSON) を返す。"""
    raw, remaining = api_get(token, API_URL)
    props = rl.extract_properties(raw, meter_index)
    try:
        full = json.loads(raw)
    except ValueError:
        full = None
    return rl.parse_reading(props), remaining, full


# ---------------------------------------------------------------- 応答の整理

EL_LABELS = {
    "EL_SOLAR_POWER": {0xE0: "瞬時発電電力 W", 0xE1: "積算発電電力量 (0.001kWh)", 0x80: "動作状態"},
    "EL_STORAGE_BATTERY": {0xD3: "瞬時充放電電力 W（+充電/−放電）", 0xE4: "蓄電残量 %", 0xE2: "蓄電残量 Wh",
                           0xA0: "AC実効容量（充電）Wh", 0xA8: "AC積算充電電力量", 0xA9: "AC積算放電電力量",
                           0xCF: "運転動作状態", 0xDA: "運転モード", 0xDB: "系統連系状態", 0x80: "動作状態"},
    "EL_POWER_DIST_METER": {0xC0: "積算電力量（正方向）", 0xC1: "積算電力量（逆方向）", 0xC2: "積算の単位",
                            0xC6: "瞬時電力 W", 0xB3: "チャンネル別積算（正）", 0xB7: "チャンネル別瞬時電力", 0x80: "動作状態"},
    "EL_SMART_METER": {0xE7: "瞬時電力 W", 0xE0: "積算 買電", 0xE3: "積算 売電", 0xD3: "係数", 0xD7: "有効桁数", 0xE1: "積算の単位"},
}

EPC_LABELS = {
    211: ("係数", ""), 215: ("積算の有効桁数", "桁"), 224: ("積算 買電（正方向）", "生値"),
    225: ("積算の単位", ""), 227: ("積算 売電（逆方向）", "生値"), 231: ("瞬時電力", "W"),
    232: ("瞬時電流", "生値"), 234: ("定時積算 買電", "生値"), 235: ("定時積算 売電", "生値"),
}

TYPE_LABELS = {"AC": "エアコン", "TV": "テレビ", "LIGHT": "照明", "IR": "赤外線リモコン",
               "EL_SMART_METER": "スマートメーター", "EL_SOLAR_POWER": "太陽光発電",
               "EL_STORAGE_BATTERY": "蓄電池", "EL_POWER_DIST_METER": "スマート分電盤", "EL_ELECTRIC_WATER_HEATER": "給湯器",
               "MORNING_ALARM": "目覚まし", "QRIO_LOCK": "スマートロック", "BLE_ONOFF_BUTTON": "ボタン"}
AC_MODES = {"cool": "冷房", "warm": "暖房", "dry": "除湿", "blow": "送風", "auto": "自動"}


def meter_details(full, meter_index=0):
    """スマートメーターの全プロパティ（名前・値・更新時刻）。"""
    if not isinstance(full, list):
        return []
    meters = [a for a in full if isinstance(a, dict) and a.get("smart_meter")]
    if len(meters) <= meter_index:
        return []
    out = []
    for p in meters[meter_index]["smart_meter"].get("echonetlite_properties", []):
        epc = p.get("epc")
        label, unit = EPC_LABELS.get(epc, (p.get("name", ""), ""))
        out.append({"epc": epc, "name": p.get("name"), "label": label, "unit": unit,
                    "val": p.get("val"), "updated_at": p.get("updated_at")})
    return out


def appliance_summary(full):
    """家電ごとに、名前・種類・分かる範囲の状態を 1 行にまとめる。"""
    if not isinstance(full, list):
        return []
    out = []
    for a in full:
        if not isinstance(a, dict):
            continue
        typ = a.get("type", "")
        state = ""
        if typ == "AC" and a.get("settings"):
            s = a["settings"]
            if s.get("button") == "power-off":
                state = "停止中"
            else:
                state = "%s %s%s" % (AC_MODES.get(s.get("mode"), s.get("mode") or ""),
                                     s.get("temp") or "", "℃" if s.get("temp") else "")
                if s.get("vol"):
                    state += " 風量%s" % s["vol"]
            if s.get("updated_at"):
                state += "（%s）" % _short_time(s["updated_at"])
        elif typ == "LIGHT" and a.get("light"):
            st = a["light"].get("state") or {}
            state = {"on": "点灯", "off": "消灯"}.get(st.get("power"), st.get("power") or "")
            if st.get("brightness"):
                state += " 明るさ%s" % st["brightness"]
        elif typ == "TV" and a.get("tv"):
            st = a["tv"].get("state") or {}
            if st.get("input"):
                state = "入力 %s" % st["input"]
        elif typ == "EL_SMART_METER":
            state = "このページの主役"
        out.append({"name": a.get("nickname") or "(名前なし)", "type": TYPE_LABELS.get(typ, typ),
                    "state": state.strip(),
                    "device": (a.get("device") or {}).get("name")})
    return out


SENSOR_KEYS = [("te", "温度", "℃"), ("hu", "湿度", "%"), ("il", "照度", "lx"), ("mo", "人感", "")]


def device_summary(devices):
    """Remo 本体ごとのセンサー値。センサーのない機種（Remo E など）は sensors が空。"""
    out = []
    for d in devices or []:
        ev = d.get("newest_events") or {}
        sensors = []
        for k, label, unit in SENSOR_KEYS:
            if k in ev:
                v = ev[k].get("val")
                if k == "mo":
                    disp = "最後に反応 %s" % _short_time(ev[k].get("created_at"))
                else:
                    disp = ("%.1f" % v if isinstance(v, float) else str(v)) + unit
                sensors.append({"key": k, "label": label, "value": v, "display": disp,
                                "at": ev[k].get("created_at")})
        out.append({"name": d.get("name"), "firmware": d.get("firmware_version"),
                    "sensors": sensors})
    return out


def echonet_summary(data):
    """/1/echonetlite/appliances の応答（機器ごとのプロパティ一覧）。"""
    apps = data.get("appliances") if isinstance(data, dict) else data
    out = []
    for a in apps or []:
        if not isinstance(a, dict):
            continue
        labels = EL_LABELS.get(a.get("type"), {})
        props = [{"name": p.get("name") or labels.get(he._epc(p.get("epc")), ""), "epc": p.get("epc"),
                  "val": p.get("val"), "updated_at": p.get("updated_at")} for p in a.get("properties") or []]
        out.append({"name": a.get("nickname") or a.get("type"), "type_code": a.get("type"),
                    "type": TYPE_LABELS.get(a.get("type"), a.get("type")), "properties": props})
    return out


def _short_time(iso):
    try:
        t = dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(JST)
        return t.strftime("%m/%d %H:%M")
    except ValueError:
        return str(iso or "")


# ---------------------------------------------------------------- 記録

LOG_DIR = os.path.join(HERE, "log")
FIELDS = ["time", "power_w", "import_kwh", "export_kwh"]


def append_log(ts, reading):
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, "power_%s.csv" % ts.strftime("%Y-%m"))
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(FIELDS)
        w.writerow([ts.isoformat(timespec="seconds"), reading.power_w,
                    reading.import_kwh, reading.export_kwh])


EFIELDS = ["time", "solar_w", "solar_kwh", "battery_w", "battery_soc",
           "battery_charged_kwh", "battery_discharged_kwh", "home_w"]


FFIELDS = ["time", "home_w", "grid_w", "solar_w", "battery_w"]


def append_fast_log(ts, home_w, grid_w, solar_w, battery_w):
    """LAN で読むたび（約 10 秒ごと）の消費。家電の見分け用（patch_fastlog_20261112）。1 日 1 ファイル。"""
    path = os.path.join(LOG_DIR, "fast_%s.csv" % ts.strftime("%Y-%m-%d"))
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(FFIELDS)
        w.writerow([ts.isoformat(timespec="seconds"), home_w, grid_w, solar_w, battery_w])


def append_energy_log(ts, solar, battery, home_w):
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, "energy_%s.csv" % ts.strftime("%Y-%m"))
    new = not os.path.exists(path)
    s, b = solar or {}, battery or {}
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(EFIELDS)
        w.writerow([ts.isoformat(timespec="seconds"), s.get("power_w"), s.get("total_kwh"),
                    b.get("power_w"), b.get("soc"), b.get("charged_kwh"), b.get("discharged_kwh"), home_w])


def read_energy_logs():
    rows = []
    for path in sorted(glob.glob(os.path.join(LOG_DIR, "energy_*.csv"))):
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                try:
                    t = dt.datetime.fromisoformat(r["time"])
                except (ValueError, KeyError):
                    continue
                rows.append((t, {k: _num(r.get(k)) for k in EFIELDS[1:]}))
    rows.sort(key=lambda x: x[0])
    return rows


def read_logs(since=None, months=None):
    """[(datetime, W, 買電kWh, 売電kWh)]。months で読むファイル数（新しい方から）を絞れる。"""
    rows = []
    paths = sorted(glob.glob(os.path.join(LOG_DIR, "power_*.csv")))
    if months:
        paths = paths[-months:]
    for path in paths:
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                try:
                    t = dt.datetime.fromisoformat(r["time"])
                except (ValueError, KeyError):
                    continue
                if since and t < since:
                    continue
                rows.append((t, _num(r.get("power_w")), _num(r.get("import_kwh")),
                             _num(r.get("export_kwh"))))
    rows.sort(key=lambda x: x[0])
    return rows


def _num(s):
    try:
        return float(s) if s not in (None, "", "None") else None
    except ValueError:
        return None


def daily_usage(rows, wrap=None):
    """ログから日別の買電量 kWh（前日最後の積算値からの差）。rows の 3 番目が買電積算。"""
    first, last = {}, {}
    for r in rows:
        t, kwh = r[0], r[2]
        if kwh is None:
            continue
        d = t.date().isoformat()
        first.setdefault(d, kwh)
        last[d] = kwh
    days = sorted(first)
    out = []
    for i, d in enumerate(days):
        start = last[days[i - 1]] if i > 0 else first[d]
        out.append((d, rl.kwh_delta(start, last[d], wrap)))
    return out


# ---------------------------------------------------------------- 通知

def notify(title, message):
    print("🔔 %s: %s" % (title, message))
    if sys.platform == "darwin":
        script = 'display notification %s with title %s sound name "Glass"' % (
            json.dumps(message), json.dumps(title))
        subprocess.run(["osascript", "-e", script], capture_output=True)
    url = cfg("WEBHOOK_URL", None)  # 例: https://ntfy.sh/トピック名 で iPhone に届く
    if url:
        try:
            text = "%s: %s" % (title, message)
            if "discord.com" in url:
                body, ctype = json.dumps({"content": text}).encode(), "application/json"
            else:  # ntfy など、本文をそのまま送るタイプ
                body, ctype = text.encode(), "text/plain; charset=utf-8"
            req = urllib.request.Request(url, data=body, headers={"Content-Type": ctype})
            urllib.request.urlopen(req, timeout=10).close()
        except Exception as e:
            print("Webhook 失敗:", e)


def fetch_presence():
    """在室センサー（pico_projects/presence）の /status を読む。未設定なら None。"""
    url = cfg("PRESENCE_STATUS_URL", None)
    if not url:
        return None
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return bool(json.loads(r.read()).get("occupied"))
    except Exception:
        return None


# ---------------------------------------------------------------- 状態

LEVEL_NAMES = ["少なめ", "ふつう", "多め", "かなり多い"]


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reading = None
        self.updated = None
        self.error = None
        self.level = None
        self.occupied = None
        self.remaining = None
        self.history = rl.History(bucket_s=60, size=1440)  # 1 分ごと 24 時間分
        self.wrap = None
        self.wrap_export = None
        self.hourly = {}          # {時の先頭epoch: [買電kWh, 売電kWh]}
        self.last_row = None      # (epoch, 買電積算, 売電積算)
        self.meter = []
        self.appliances = []
        self.devices = []
        self.echonet = []
        self.devices_updated = None
        self.solar = None
        self.battery = None
        self.dist = None
        self.home_w = None
        self.grid_w = None         # いまの買電 W（売電はマイナス）。LAN があれば LAN の値
        self.source = None
        self.lan = None            # 蓄電池の装置から LAN で直接読んだ値（外部機器など）
        self.lan_error = None
        self.ext_day = {}          # {日付: 外部機器の積算 kWh（その日の最初）}
        self.hist_solar = rl.History(bucket_s=60, size=1440)
        self.hist_home = rl.History(bucket_s=60, size=1440)
        self.hist_batt = rl.History(bucket_s=60, size=1440)   # +充電 / −放電
        self.hourly_x = {}        # {時の先頭epoch: [発電kWh, 充電kWh, 放電kWh]}
        self.last_ext = None      # 外部機器の発電の積算 kWh（前回の値。差分を hourly_x の発電に足す）
        self.last_x = None        # (epoch, 発電積算, 充電積算, 放電積算)
        self.forecast = []        # 天気予報（日ごと、過去 7 日 + 3 日先）
        self.warnings = []        # 設定した地域に出ている気象警報
        self.weather_updated = None
        self.weather_error = None
        self.batt_detector = bi.EventDetector(confirm=3)
        self.batt_events = []     # 蓄電池の動きが変わった記録（新しいものが後ろ）
        self.batt_now = None
        self.aircons = []         # ECHONET Lite で直接読んだエアコン（patch_features_20261107）
        self.ac_day = None        # {ip: {日付: その日最初の積算 kWh}}（patch_compare_20261107）
        self.notified = {}        # お知らせを送った状態（同じ内容を何度も送らない）

    def gen_by_date(self):
        out = {}
        for h, v in self.hourly_x.items():
            d = dt.datetime.fromtimestamp(h, JST).date().isoformat()
            out[d] = out.get(d, 0.0) + v[0]
        return out

    def coming_day(self, now):
        """次に太陽光で充電する昼の予報（朝 9 時前なら今日、それ以降は明日）と発電の見込み。"""
        d = now.date() if now.hour < 9 else now.date() + dt.timedelta(days=1)
        day = next((x for x in self.forecast if x["date"] == d.isoformat()), None)
        ratio = bi.learn_ratio([x for x in self.forecast if x["date"] < now.date().isoformat()], self.gen_by_date())
        return day, bi.solar_outlook(day, ratio), ratio

    def add_energy(self, epoch, imp, exp):
        row = (epoch, imp, exp)
        if self.last_row is not None:
            for h, (i, e) in es.hourly_energy([self.last_row, row], self.wrap, self.wrap_export).items():
                b = self.hourly.setdefault(h, [0.0, 0.0])
                b[0] = round(b[0] + i, 4)
                b[1] = round(b[1] + e, 4)
        if imp is not None or exp is not None:
            self.last_row = row

    def add_energy_x(self, epoch, gen, chg, dis):
        row = (epoch, gen, chg, dis)
        if self.last_x is not None:
            p = self.last_x
            a = es.hourly_energy([(p[0], p[1], p[2]), (epoch, gen, chg)])
            b = es.hourly_energy([(p[0], p[3], None), (epoch, dis, None)])
            for h in set(a) | set(b):
                v = self.hourly_x.setdefault(h, [0.0, 0.0, 0.0])
                v[0] = round(v[0] + a.get(h, [0, 0])[0], 4)
                v[1] = round(v[1] + a.get(h, [0, 0])[1], 4)
                v[2] = round(v[2] + b.get(h, [0, 0])[0], 4)
        if gen is not None or chg is not None or dis is not None:
            self.last_x = row

    def sum_x(self, start, end):
        g = c = d = 0.0
        for h, v in self.hourly_x.items():
            if start <= h < end:
                g += v[0]
                c += v[1]
                d += v[2]
        return round(g, 3), round(c, 3), round(d, 3)


SETTINGS_PATH = os.path.join(HERE, "settings.json")
_settings_lock = threading.Lock()


def load_tariff_settings():
    s = dict(tf.DEFAULT_SETTINGS)
    try:
        with open(SETTINGS_PATH) as f:
            s.update({k: v for k, v in json.load(f).items() if k in tf.DEFAULT_SETTINGS})
    except (OSError, ValueError):
        pass
    if s.get("plan") not in tf.PLANS:
        s["plan"] = tf.DEFAULT_SETTINGS["plan"]
    if s.get("sell") not in tf.SELL_OPTIONS:
        s["sell"] = tf.DEFAULT_SETTINGS["sell"]
    return s


def save_tariff_settings(new):
    """画面から送られた設定を検証して settings.json に保存する。"""
    s = load_tariff_settings()
    for k, v in (new or {}).items():
        if k not in tf.DEFAULT_SETTINGS:
            continue
        if k in ("plan", "sell"):
            if (k == "plan" and v in tf.PLANS) or (k == "sell" and v in tf.SELL_OPTIONS):
                s[k] = v
        else:
            try:
                s[k] = float(v)
            except (TypeError, ValueError):
                pass
    with _settings_lock:
        tmp = SETTINGS_PATH + ".tmp"
        with open(tmp, "w") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SETTINGS_PATH)
    return s


def alarm_watts():
    return cfg("ALARM_W", None) or rl.contract_alarm_w(cfg("CONTRACT_AMPERE", 30), cfg("ALARM_RATIO", 0.8))


def day_start(now):
    d = now.astimezone(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(d.timestamp())


def dashboard_payload(st):
    now = dt.datetime.now(JST)
    with st.lock:
        rd = st.reading
        today_imp, today_exp = es.sum_range(st.hourly, day_start(now), day_start(now) + 86400)
        month0 = int(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
        month_imp, month_exp = es.sum_range(st.hourly, month0, month0 + 32 * 86400)
        tg, tc, td = st.sum_x(day_start(now), day_start(now) + 86400)
        mg, mc, md = st.sum_x(month0, month0 + 32 * 86400)
        has_x = bool(st.solar or st.battery or st.hourly_x)

        def use(imp, exp, g, c, d):
            return round(max(0.0, imp + g - exp - c + d), 3) if has_x else None
        hours = sorted(set(st.hourly) | set(st.hourly_x))
        ts = load_tariff_settings()
        costs = tf.hourly_costs([(h, st.hourly.get(h, [0.0, 0.0])[0]) for h in hours], ts)
        sp = tf.sell_price(ts)
        hourly = []
        for h in hours:
            i, e = st.hourly.get(h, [0.0, 0.0])
            g, c, d = st.hourly_x.get(h, [0.0, 0.0, 0.0])
            hourly.append([h, i, e, g, c, d, costs.get(h, 0.0), round(e * sp, 2)])

        def yen_sum(start, end):
            b = sum(r[6] for r in hourly if start <= r[0] < end)
            sl = sum(r[7] for r in hourly if start <= r[0] < end)
            return round(b, 1), round(sl, 1)
        t_buy, t_sell = yen_sum(day_start(now), day_start(now) + 86400)
        m_buy, m_sell = yen_sum(month0, month0 + 32 * 86400)
        basic = tf.monthly_basic(ts)
        return {
            "now": {
                "power_w": st.grid_w if st.grid_w is not None else (rd.power_w if rd else None),
                "source": st.source,
                "level": st.level,
                "level_name": LEVEL_NAMES[st.level] if st.level is not None else None,
                "updated": st.updated.isoformat(timespec="seconds") if st.updated else None,
                "error": st.error,
                "api_remaining": st.remaining,
                "occupied": st.occupied,
            },
            "totals": {"import_kwh": rd.import_kwh if rd else None,
                       "export_kwh": rd.export_kwh if rd else None},
            "today": {"buy_yen": t_buy, "sell_yen": t_sell, "import_kwh": today_imp, "export_kwh": today_exp, "gen_kwh": tg if has_x else None,
                      "charge_kwh": tc, "discharge_kwh": td, "use_kwh": use(today_imp, today_exp, tg, tc, td)},
            "month": {"buy_yen": m_buy, "sell_yen": m_sell, "basic_yen": basic,
                      "bill_yen": round(basic + m_buy), "import_kwh": month_imp, "export_kwh": month_exp, "gen_kwh": mg if has_x else None,
                      "charge_kwh": mc, "discharge_kwh": md, "use_kwh": use(month_imp, month_exp, mg, mc, md)},
            "solar": st.solar,
            "battery": st.battery,
            "insight": insight_payload(st, now),
            "dist": st.dist,
            "home_w": st.home_w,
            "external": lan_payload(st, now),
            "recent_solar": st.hist_solar.series(),
            "recent_home": st.hist_home.series(),
            "recent_battery": st.hist_batt.series(),
            "settings": {
                "alarm_w": alarm_watts(),
                "contract_ampere": cfg("CONTRACT_AMPERE", 30),
                "tariff": ts,
                "plan_name": tf.PLANS[ts["plan"]]["name"],
                "sell_price": sp,
                "catalog": tf.plan_catalog(),
                "level_thresholds": cfg("LEVEL_THRESHOLDS", [500, 1500, 3000]),
                "poll_s": cfg("POLL_INTERVAL", 60),
            },
            "recent": st.history.series(),
            "hourly": hourly,
            "meter": st.meter,
            "appliances": st.appliances,
            "devices": st.devices,
            "echonet": st.echonet,
            "devices_updated": st.devices_updated.isoformat(timespec="seconds") if st.devices_updated else None,
            "log_started": _log_started(),
            "compare": compare_payload(st, now),
            "aircons": aircon_payload(st),
            "switchbot": SB.payload() if SB else None,
            "tv": _tv_payload(),
            "page_v": _page_v("dashboard.html"),
            "night": {"from": cfg("NIGHT_FROM", 23), "to": cfg("NIGHT_TO", 6)},
        }


def _page_v(name):
    try:
        return int(os.path.getmtime(os.path.join(HERE, name)))
    except OSError:
        return 0


def _sum_until(st, start, end):
    """start〜end の買電・売電・発電・充放電 kWh。最後の 1 時間は経過した分だけ按分する。記録が無ければ None。"""
    if end <= start:
        return None
    imp = exp = g = c = d = 0.0
    hours = []
    for h, (i, e) in st.hourly.items():
        if start <= h < end:
            f = min(1.0, (end - h) / 3600.0)
            imp += i * f
            exp += e * f
            hours.append(h)
    for h, v in st.hourly_x.items():
        if start <= h < end:
            f = min(1.0, (end - h) / 3600.0)
            g += v[0] * f
            c += v[1] * f
            d += v[2] * f
    if not hours:
        return None
    has_x = bool(st.hourly_x)
    r2 = lambda v: round(v, 3)
    return {"import_kwh": r2(imp), "export_kwh": r2(exp), "gen_kwh": r2(g) if has_x else None,
            "charge_kwh": r2(c) if has_x else None, "discharge_kwh": r2(d) if has_x else None,
            "use_kwh": r2(max(0.0, imp + g - exp - c + d)) if has_x else None,
            "partial": min(hours) > start + 3600}


def compare_payload(st, now):
    """昨日の同じ時刻まで・先月の同じ日時までの量（今日・今月と比べる用）。st.lock を持った状態で呼ぶ。"""
    t = int(now.timestamp())
    ds = day_start(now)
    m0 = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    pm0 = (m0 - dt.timedelta(days=1)).replace(day=1)
    days_prev = (m0 - pm0).days
    same = pm0.replace(day=min(now.day, days_prev)) + dt.timedelta(hours=now.hour, minutes=now.minute)
    return {"yesterday": _sum_until(st, ds - 86400, t - 86400),
            "last_month": _sum_until(st, int(pm0.timestamp()), int(same.timestamp())),
            "last_month_label": "%d月%d日 %d時まで" % (same.month, same.day, same.hour)}


def aircon_payload(st):
    """エアコンの状態。ECHONET Lite で読めたもの（いまの本当の状態）を優先し、
    無ければ Remo の最後の操作（本体リモコンで変えた分は入らない）を出す。st.lock を持った状態で呼ぶ。"""
    remo = [a for a in st.appliances if a.get("type") == "エアコン"]
    names = cfg("AIRCON_NAMES", {}) or {}
    out = []
    pair = len(st.aircons) == len(remo)   # 台数が同じなら Remo の名前と部屋を借りる
    for i, a in enumerate(st.aircons):
        r = remo[i] if pair else {}
        out.append(dict(a, name=r.get("name") or "エアコン", room=names.get(a.get("ip")) or r.get("device"), source="LAN"))
    if not out:
        for a in remo:
            out.append({"name": a["name"], "room": a.get("device"), "remo_state": a.get("state"), "source": "Remo"})
    return out


def insight_payload(st, now):
    day, outlook, ratio = st.coming_day(now)
    days = []
    for x in st.forecast:
        if x["date"] >= now.date().isoformat():
            o = bi.solar_outlook(x, ratio) or {}
            days.append(dict(x, gen_kwh=o.get("kwh"), grade=o.get("grade"), grade_name=bi.GRADE_JA.get(o.get("grade"))))
    return {
        "now": st.batt_now,
        "events": list(reversed(st.batt_events[-40:])),
        "coming_day": day and dict(day, gen_kwh=(outlook or {}).get("kwh"), grade=(outlook or {}).get("grade"),
                                   grade_name=bi.GRADE_JA.get((outlook or {}).get("grade"))),
        "forecast": days,
        "warnings": st.warnings,
        "weather_updated": st.weather_updated.isoformat(timespec="seconds") if st.weather_updated else None,
        "weather_error": st.weather_error,
    }


def _log_started():
    paths = sorted(glob.glob(os.path.join(LOG_DIR, "power_*.csv")))
    if not paths:
        return None
    with open(paths[0], newline="") as f:
        for r in csv.DictReader(f):
            return r.get("time")
    return None


def display_payload(st, points=48):
    """電子ペーパーなど小さな表示機向けの軽い JSON（/api/display）。

    将来ほかのデータ（室温・天気など）を足すときは "sources" に同じ形で追加する。
    表示側はこの 1 本を 1 分ごとに読めばよい（Remo API を直接叩かないので回数制限に影響しない）。
    """
    d = dashboard_payload(st)
    pts = d["recent"]
    step = max(1, len(pts) // points)
    sources = {
        "power": {
            "watts": d["now"]["power_w"],
            "level": d["now"]["level"],
            "level_name": d["now"]["level_name"],
            "today_kwh": d["today"]["import_kwh"],
            "today_export_kwh": d["today"]["export_kwh"],
            "home_w": d["home_w"],
            "solar_w": None if not d["solar"] else (d["solar"].get("power_w") or 0) + max(0, (d.get("external") or {}).get("power_w") or 0),
            "today_use_kwh": d["today"]["use_kwh"],
            "self_rate": None if not d["today"]["use_kwh"] else round(max(0.0, 1 - d["today"]["import_kwh"] / d["today"]["use_kwh"]) * 100),
            "source": d["now"].get("source"),
            "today_gen_kwh": d["today"]["gen_kwh"],
            "battery_soc": (d["battery"] or {}).get("soc"),
            "battery_w": (d["battery"] or {}).get("power_w"),
            "series_w": [w for _, w in pts[::step]][-points:],
        },
    }
    cd = (d.get("insight") or {}).get("coming_day") or {}
    if cd:
        sources["weather"] = {"date": cd.get("date"), "weather": cd.get("weather"), "rain_pct": cd.get("rain_pct"),
                              "tmax": cd.get("tmax"), "tmin": cd.get("tmin")}
    bn = (d.get("insight") or {}).get("now") or {}
    if bn:
        sources["battery_state"] = {"name": bn.get("name"), "state": bn.get("state")}
    for dev in d["devices"]:
        for s in dev["sensors"]:
            if s["key"] in ("te", "hu"):
                sources.setdefault("room", {})[{"te": "temp_c", "hu": "humidity"}[s["key"]]] = s["value"]
    try:  # 玄関の鍵（SwitchBot、全部施錠/一部/開）。e-paper の家の絵で使う
        locks = [l for l in ((SB.payload().get("locks") if SB else None) or []) if l.get("state")]
        if locks:
            n = sum(1 for l in locks if l["state"] == "locked")
            sources["lock"] = {"state": "locked" if n == len(locks) else ("unlocked" if n == 0 else "partial")}
    except Exception:
        pass
    return {"updated": d["now"]["updated"], "error": d["now"]["error"], "sources": sources}


def _buckets(pts, start, step=600):
    """1 分ごとの [(epoch, W)] を step 秒ごとの平均にする（iPad のグラフ用）。"""
    acc = {}
    for t, w in pts:
        if t >= start and w is not None:
            k = int(t // step * step)
            a = acc.setdefault(k, [0, 0])
            a[0] += w
            a[1] += 1
    return [[k, round(a[0] / a[1])] for k, a in sorted(acc.items())]


def ipad_payload(st):
    """iPad の常時表示画面（/ipad）用の JSON。電力は dashboard_payload の値をそのまま使う。"""
    d = dashboard_payload(st)
    now = dt.datetime.now(JST)
    ext = max(0, (d.get("external") or {}).get("power_w") or 0)
    solar_w = None if not d["solar"] else (d["solar"].get("power_w") or 0) + ext
    batt = d["battery"] or {}
    ins = d.get("insight") or {}
    start = int(now.timestamp()) - 24 * 3600
    rooms = []
    for dev in d["devices"]:
        vals = {s["key"]: s["value"] for s in dev.get("sensors", [])}
        if "te" in vals:
            rooms.append({"room": dev["name"], "name": dev["name"], "type": "Remo", "temp_c": vals.get("te"),
                          "humidity": vals.get("hu"), "at": d.get("devices_updated")})
    sb = SB.payload() if SB else {"configured": False, "error": "switchbot.py がありません", "rooms": [], "locks": []}
    try:
        page_v = int(os.path.getmtime(os.path.join(HERE, "ipad.html")))
    except OSError:
        page_v = 0
    return {
        "updated": d["now"]["updated"],
        "error": d["now"]["error"],
        "page_v": page_v,
        "power": {"home_w": d["home_w"] if d["home_w"] is not None else d["now"]["power_w"],
                  "grid_w": d["now"]["power_w"], "solar_w": solar_w,
                  "batt_w": batt.get("power_w"), "soc": batt.get("soc"),
                  "remaining_wh": batt.get("remaining_wh"), "capacity_wh": batt.get("capacity_wh"),
                  "batt_state": (ins.get("now") or {}).get("name")},
        "today": d["today"],
        "month": {k: d["month"][k] for k in ("export_kwh", "sell_yen", "import_kwh", "buy_yen", "bill_yen")},
        "sell_price": d["settings"]["sell_price"],
        "series": {"start": start, "home": _buckets(d["recent_home"] or d["recent"], start),
                   "solar": _buckets(d["recent_solar"], start), "grid": _buckets(d["recent"], start),
                   "batt": _buckets(d["recent_battery"], start)},
        "forecast": (ins.get("forecast") or [])[:3],
        "warnings": ins.get("warnings") or [],
        "remo_rooms": rooms,
        "switchbot": sb,
        "alarm_w": d["settings"]["alarm_w"],
        "insight": {k: (ins.get("now") or {}).get(k) for k in ("state", "name", "reason", "since")},
        "external": d.get("external"),
        "aircons": d.get("aircons") or [],
        "tv": d.get("tv"),
        "compare": d.get("compare"),
        "night": d.get("night"),
        "page_v_iphone": _page_v("iphone.html"),
        "page_v_mac": _page_v("mac.html"),
    }


_aircon_ips = None


def aircon_ips():
    """config.py の AIRCON_IPS、無ければ log/echonet_scan.json で見つかったエアコン（0130）。"""
    global _aircon_ips
    ips = cfg("AIRCON_IPS", None)
    if ips is not None:
        return list(ips)
    if _aircon_ips is None:
        try:
            with open(os.path.join(LOG_DIR, "echonet_scan.json")) as f:
                _aircon_ips = [x["ip"] for x in json.load(f) if str(x.get("eoj", "")).upper().startswith("0130")]
        except (OSError, ValueError, KeyError, TypeError):
            _aircon_ips = []
    return _aircon_ips


def read_aircons(st, now):
    """1 分ごと: エアコンの電源・モード・温度を LAN で読む（読むだけ。操作はしない）。"""
    if _lan_reader is None or not hasattr(_lan_reader, "read_aircon"):
        return
    out = []
    for ip in aircon_ips():
        try:
            v = _lan_reader.read_aircon(ip)
            v.update(ip=ip, at=now.isoformat(timespec="seconds"))
            k = v.get("total_kwh")
            if k is not None:   # 今日の使用量 = いまの積算 - 今日最初の積算（log/aircon_day.json に残して再起動しても続ける）
                path = os.path.join(LOG_DIR, "aircon_day.json")
                if st.ac_day is None:
                    try:
                        with open(path) as f:
                            st.ac_day = json.load(f)
                    except (OSError, ValueError):
                        st.ac_day = {}
                days = st.ac_day.setdefault(ip, {})
                today = now.date().isoformat()
                if today not in days:
                    days[today] = k
                    for old in sorted(days)[:-3]:
                        days.pop(old, None)
                    try:
                        with open(path, "w") as f:
                            json.dump(st.ac_day, f)
                    except OSError:
                        pass
                v["today_kwh"] = round(max(0.0, k - days[today]), 2)
        except Exception as e:
            v = {"ip": ip, "error": str(e), "at": now.isoformat(timespec="seconds")}
        out.append(v)
        if ach:
            try:
                ach.append(LOG_DIR, now, v)
            except Exception as e:  # 記録に失敗しても表示は続ける
                print("エアコンの記録に失敗:", e, flush=True)
    with st.lock:
        st.aircons = out


def _is_night(h, a, b):
    return (h >= a or h < b) if a > b else (a <= h < b)


def notify_watch(st, now):
    """お知らせ: 夜に玄関の鍵が開いたまま／蓄電池が少ない。同じ状態のあいだは 1 回だけ。
    使いすぎは poll_loop の Alarm が送る。iPhone に届けるには config.py の WEBHOOK_URL（ntfy）を設定。"""
    t = now.timestamp()
    sent = st.notified
    # 玄関の鍵
    lf, lt = cfg("NOTIFY_LOCK_FROM", 22), cfg("NOTIFY_LOCK_TO", 6)
    locks = (SB.payload().get("locks") if SB else None) or []
    open_ = [l for l in locks if l.get("state") and l.get("state") != "locked"]
    if lf is not None and open_ and _is_night(now.hour, lf, lt):
        since = sent.setdefault("lock_open_since", t)
        if not sent.get("lock") and t - since >= cfg("NOTIFY_LOCK_MINUTES", 10) * 60:
            sent["lock"] = True
            notify("玄関の鍵が開いています", "%s が解錠のままです。iPad の画面から施錠できます" %
                   "・".join(l.get("name") or "鍵" for l in open_))
    elif not open_:
        sent.pop("lock_open_since", None)
        sent.pop("lock", None)
    # 蓄電池
    th = cfg("NOTIFY_SOC", 20)
    soc = (st.battery or {}).get("soc")
    if th is not None and soc is not None:
        if soc <= th and not sent.get("soc"):
            sent["soc"] = True
            rem = (st.battery or {}).get("remaining_wh")
            notify("蓄電池の残りが少なくなりました", "残り %s%%%s" % (soc, "（約 %.1f kWh）" % (rem / 1000.0) if rem else ""))
        elif soc >= th + 5:
            sent.pop("soc", None)


PAGES = {"mac": "mac.html", "old": "dashboard.html", "ipad": "ipad.html", "iphone": "iphone.html"}   # patch_macnew_20261112: 前の Mac 画面は old


def pick_page(ua, raw_path):
    """/ で出す画面を選ぶ（patch_unify_20261107）。?view=mac|ipad|iphone が最優先。
    iPad の Safari は Mac と名乗ることが多いので、その場合は dashboard.html の先頭のスクリプトが /ipad へ送る。"""
    from urllib.parse import parse_qs, urlsplit
    view = (parse_qs(urlsplit(raw_path).query).get("view") or [""])[0]
    if view in PAGES:
        return PAGES[view]
    if "iPhone" in ua or "iPod" in ua or ("Android" in ua and "Mobile" in ua):
        return PAGES["iphone"]
    if "iPad" in ua or "Android" in ua:
        return PAGES["ipad"]
    return PAGES["mac"]


def forecast24_payload(st):
    """今後 24 時間の予想（patch_forecast24_20261112）。発電の見込みは /api/forecast/hourly と同じ計算。"""
    pl = placem.load() if placem else {"lat": wx.LAT, "lon": wx.LON}
    with st.lock:
        sol = dict(st.solar or {})
        bat = dict(st.battery or {})
        hourly = {k: list(v) for k, v in st.hourly.items()}
        hourly_x = {k: list(v) for k, v in st.hourly_x.items()}
    panel = float(cfg("SOLAR_PANEL_KW", None) or (sol.get("rated_w") or 5900) / 1000)
    act = {}
    if ih:
        hh = ih.history(LOG_DIR, "3d")
        for t, v in zip(hh["t"], hh["solar"]):
            if v is not None:
                a = act.setdefault(t - t % 3600, [0.0, 0])
                a[0] += v; a[1] += 1
    act = {k: round(a[0] / a[1] / 1000, 2) for k, a in act.items()}
    fc = pam.forecast_hourly(pam.fetch_hourly(pl["lat"], pl["lon"]), panel, act)
    now = dt.datetime.now(JST)
    prof = f24.usage_profile(hourly, hourly_x, now)
    out = f24.predict(fc["hours"], prof, bat, tf.sell_price(load_tariff_settings()), now)
    return out


def make_handler(st):
    page_path = os.path.join(HERE, "dashboard.html")

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            if nfcm and nfcm.handle_post(self):   # patch_tags_20261114
                return
            if housem and housem.handle_post(self, nfcm.where if nfcm else None):   # patch_house_20261119
                return
            if self.path.split("?")[0] == "/api/ipad/lock":
                # iPad 画面の「施錠」ボタン。施錠だけ受け付ける。JSON 以外は断る（他のサイトから送らせないため）
                try:
                    if "application/json" not in (self.headers.get("Content-Type") or ""):
                        raise ValueError("bad request")
                    n = min(int(self.headers.get("Content-Length") or 0), 2000)
                    req = json.loads(self.rfile.read(n) or b"{}")
                    if not SB:
                        raise RuntimeError("SwitchBot が使えません")
                    body = json.dumps(SB.lock_now(req.get("id")), ensure_ascii=False).encode()
                    self.send_response(200)
                except Exception as e:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] == "/api/place" and placem:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 2000:
                        raise ValueError("too large")
                    body = json.dumps(placem.save(json.loads(self.rfile.read(n) or b"{}")), ensure_ascii=False).encode()
                    self.send_response(200)
                except Exception as e:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] == "/api/homedays" and apm:   # 誰かが休みで家にいる日
                try:
                    if "application/json" not in (self.headers.get("Content-Type") or ""):
                        raise ValueError("bad request")
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 500:
                        raise ValueError("too large")
                    req = json.loads(self.rfile.read(n) or b"{}")
                    body = json.dumps({"days": apm.toggle_home_day(os.path.join(HERE, "home_days.json"), str(req.get("date")), bool(req.get("on")))}).encode()
                    self.send_response(200)
                except Exception as e:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] == "/api/appliances/note" and apm:   # 「いま○○を使い始めた」
                try:
                    if "application/json" not in (self.headers.get("Content-Type") or ""):
                        raise ValueError("bad request")
                    n = int(self.headers.get("Content-Type") and self.headers.get("Content-Length") or 0)
                    if n > 500:
                        raise ValueError("too large")
                    req = json.loads(self.rfile.read(n) or b"{}")
                    if not (req.get("name") or "").strip():
                        raise ValueError("名前がありません")
                    body = json.dumps(apm.add_note(os.path.join(HERE, "appliances_notes.json"), req.get("name")), ensure_ascii=False).encode()
                    self.send_response(200)
                except Exception as e:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] == "/api/appliances/tag" and apm:
                try:
                    if "application/json" not in (self.headers.get("Content-Type") or ""):
                        raise ValueError("bad request")
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 2000:
                        raise ValueError("too large")
                    req = json.loads(self.rfile.read(n) or b"{}")
                    ev = req.get("event") or {}
                    if not isinstance(ev, dict) or not ev.get("start") or ev.get("power_w") is None:
                        raise ValueError("どの動きか分かりません")
                    body = json.dumps(apm.save_tag(os.path.join(HERE, "appliances_tags.json"), ev, req.get("name")), ensure_ascii=False).encode()
                    self.send_response(200)
                except Exception as e:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] == "/api/bill/meter" and billm:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 2000:
                        raise ValueError("too large")
                    body = json.dumps(billm.save_meter(json.loads(self.rfile.read(n) or b"{}")), ensure_ascii=False).encode()
                    self.send_response(200)
                except Exception as e:
                    body = json.dumps({"error": str(e)}, ensure_ascii=False).encode()
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.split("?")[0] != "/api/settings":
                self.send_error(404)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > 10000:
                    raise ValueError("too large")
                saved = save_tariff_settings(json.loads(self.rfile.read(n) or b"{}"))
                body = json.dumps(saved, ensure_ascii=False).encode()
                self.send_response(200)
            except Exception as e:
                body = json.dumps({"error": str(e)}).encode()
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = self.path.split("?")[0]
            if nfcm and nfcm.handle_get(self):   # patch_tags_20261114
                return
            if housem and housem.handle_get(self):   # patch_house_20261119
                return
            if path == "/api/dashboard":
                body, ctype = json.dumps(dashboard_payload(st), ensure_ascii=False).encode(), "application/json"
            elif path == "/api/ipad/history" and ih:
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                span = (q.get("span") or ["24h"])[0]
                try:
                    end = min(int(float((q.get("end") or [0])[0])), int(time.time())) or None
                except ValueError:
                    end = None
                h = ih.history(LOG_DIR, span, now=end)
                try:
                    ts = load_tariff_settings()
                    with st.lock:
                        hrs = [(k, v[0]) for k, v in st.hourly.items() if h["start"] - 3599 <= k < h["end"]]
                    h["totals"]["buy_yen"] = round(sum(tf.hourly_costs(hrs, ts).values()))
                    h["totals"]["sell_yen"] = round((h["totals"]["export_kwh"] or 0) * tf.sell_price(ts))
                except Exception as e:
                    h["totals"]["yen_error"] = str(e)
                body, ctype = json.dumps(h, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/aircon/history" and ach:
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                try:
                    end = min(int(float((q.get("end") or [0])[0])), int(time.time())) or None
                except ValueError:
                    end = None
                ip = (q.get("ip") or [None])[0]
                if not ip:
                    with st.lock:
                        ip = next((a.get("ip") for a in (st.aircons or []) if a.get("ip")), None)
                h = ach.history(LOG_DIR, (q.get("span") or ["24h"])[0], now=end, ip=ip)
                h["ip"] = ip
                try:
                    h["buy_price"] = float(getattr(config, "BUY_PRICE_YEN", 31))
                except Exception:
                    h["buy_price"] = 31
                body, ctype = json.dumps(h, ensure_ascii=False).encode(), "application/json"
            elif path in ("/aircon", "/aircon/"):
                with open(os.path.join(HERE, "aircon.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/place" and placem:
                body, ctype = json.dumps(placem.load(), ensure_ascii=False).encode(), "application/json"
            elif path == "/api/place/search" and placem:
                from urllib.parse import parse_qs, urlsplit
                try:
                    r = placem.search((parse_qs(urlsplit(self.path).query).get("q") or [""])[0][:30])
                except Exception as e:
                    r = {"error": str(e)}
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path in ("/settings", "/settings/"):
                with open(os.path.join(HERE, "settings.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/bill" and billm:
                from urllib.parse import parse_qs, urlsplit
                which = (parse_qs(urlsplit(self.path).query).get("which") or ["current"])[0]
                try:
                    with st.lock:
                        hourly = {k: list(v) for k, v in st.hourly.items()}
                    r = billm.bill(hourly, load_tariff_settings(), which="prev" if which == "prev" else "current")
                except Exception as e:
                    r = {"error": str(e)}
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/bill/meter" and billm:
                body, ctype = json.dumps(billm.load_meter(), ensure_ascii=False).encode(), "application/json"
            elif path == "/api/appliances" and apm:   # patch_appliances_20261112
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                try:
                    ds = (q.get("date") or [""])[0]
                    day = dt.date.fromisoformat(ds) if ds else dt.datetime.now(JST).date()
                    try:
                        price = float(getattr(config, "BUY_PRICE_YEN", 31))
                    except Exception:
                        price = 31.0
                    r = apm.report(LOG_DIR, os.path.join(HERE, "appliances_tags.json"), day,
                                   int((q.get("days") or ["1"])[0]), price)
                except Exception as e:
                    r = {"error": str(e)}
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/homedays" and apm:
                body, ctype = json.dumps({"days": apm.load_home_days(os.path.join(HERE, "home_days.json"))}).encode(), "application/json"
            elif path == "/api/plugs":   # patch_plugs_20261114
                body, ctype = json.dumps({"plugs": SB.plugs_payload() if SB and hasattr(SB, "plugs_payload") else []},
                                         ensure_ascii=False).encode(), "application/json"
            elif path == "/api/appliances/now" and apm:
                try:
                    r = apm.now_report(LOG_DIR, os.path.join(HERE, "appliances_tags.json"))
                except Exception as e:
                    r = {"error": str(e), "items": []}
                r = merge_plugs(r)   # patch_plugs_20261114
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path in ("/appliances", "/appliances/"):
                with open(os.path.join(HERE, "appliances.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/forecast24" and f24 and pam:
                try:
                    r = forecast24_payload(st)
                except Exception as e:
                    r = {"error": str(e)}
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/range" and rangem:   # patch_range_20261112
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                try:
                    kind = (q.get("kind") or ["buy"])[0]
                    if kind not in ("buy", "sell"):
                        raise ValueError("kind は buy か sell")
                    a0 = dt.date.fromisoformat((q.get("start") or [""])[0])
                    a1 = dt.date.fromisoformat((q.get("end") or [""])[0])
                    with st.lock:
                        hourly = {k: list(v) for k, v in st.hourly.items()}
                    r = rangem.report(hourly, load_tariff_settings(), kind, a0, a1, bill_mod=billm)
                    if billm:
                        r["meter"] = billm.load_meter()
                except Exception as e:
                    r = {"error": str(e)}
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path in ("/range", "/range/"):
                with open(os.path.join(HERE, "range.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/grid", "/grid/"):
                with open(os.path.join(HERE, "grid.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/use", "/use/"):
                with open(os.path.join(HERE, "use.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/plugs", "/plugs/"):   # patch_plug_graph_20261115
                with open(os.path.join(HERE, "plugs.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/plugs/history" and pam and hasattr(pam, "plugs_history"):
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                try:
                    end = min(int(float((q.get("end") or [0])[0])), int(time.time())) or None
                except ValueError:
                    end = None
                body, ctype = json.dumps(pam.plugs_history(LOG_DIR, (q.get("span") or ["24h"])[0], now=end), ensure_ascii=False).encode(), "application/json"
            elif path in ("/rooms", "/rooms/"):
                with open(os.path.join(HERE, "rooms.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/forecast", "/forecast/"):
                with open(os.path.join(HERE, "forecast.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/days" and pam:   # patch_pages_20261107
                ts = load_tariff_settings()
                kind = tf.PLANS[ts["plan"]]["kind"]
                with st.lock:
                    hr = dict(st.hourly)
                rows = pam.days(hr, ts, 62, band=lambda t: tf._band(t, kind), sell_price=tf.sell_price(ts))
                body, ctype = json.dumps({"plan_kind": kind, "days": rows}, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/rooms/history" and pam:
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(self.path).query)
                try:
                    end = min(int(float((q.get("end") or [0])[0])), int(time.time())) or None
                except ValueError:
                    end = None
                rh = pam.rooms_history(LOG_DIR, (q.get("span") or ["24h"])[0], now=end)
                try:   # 外の気温・湿度（予報）も重ねる。今を見ているときは、これから 1 日分の予報まで
                    pl = placem.load() if placem else {"lat": wx.LAT, "lon": wx.LON, "name": "設定した地域"}
                    rh["outdoor"] = pam.outdoor(pl["lat"], pl["lon"], rh["start"], rh["end"] + (86400 if not end else 0))
                    rh["outdoor"]["place"] = pl.get("name")
                except Exception as e:
                    rh["outdoor"] = {"error": str(e)}
                body, ctype = json.dumps(rh, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/forecast/hourly" and pam:
                out = {"error": None}
                try:
                    pl = placem.load() if placem else {"lat": wx.LAT, "lon": wx.LON, "name": "設定した地域"}
                    sol = st.solar or {}
                    panel = float(cfg("SOLAR_PANEL_KW", None) or (sol.get("rated_w") or 5900) / 1000)
                    act = {}
                    if ih:
                        hh = ih.history(LOG_DIR, "3d")
                        for t, v in zip(hh["t"], hh["solar"]):
                            if v is not None:
                                a = act.setdefault(t - t % 3600, [0.0, 0])
                                a[0] += v; a[1] += 1
                    act = {k: round(a[0] / a[1] / 1000, 2) for k, a in act.items()}
                    out = pam.forecast_hourly(pam.fetch_hourly(pl["lat"], pl["lon"]), panel, act)
                    out["place"] = pl.get("name")
                except Exception as e:
                    out["error"] = str(e)
                with st.lock:
                    out["days"] = [dict(x) for x in (st.forecast or [])]
                    out["warnings"] = st.warnings
                d = dashboard_payload(st)
                ins = d.get("insight") or {}
                out["insight"] = {k: (ins.get("now") or {}).get(k) for k in ("state", "name", "reason", "since")}
                out["coming_day"] = ins.get("coming_day")
                out["battery"] = {k: (d.get("battery") or {}).get(k) for k in ("soc", "remaining_wh", "capacity_wh")}
                body, ctype = json.dumps(out, ensure_ascii=False).encode(), "application/json"
            elif path in ("/battery", "/battery/"):   # patch_battery_20261107
                with open(os.path.join(HERE, "battery.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/solar", "/solar/"):   # patch_solar_20261107
                with open(os.path.join(HERE, "solar.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/bill", "/bill/"):
                with open(os.path.join(HERE, "bill.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/money/day":   # patch_money_day_20261114
                from urllib.parse import parse_qs, urlsplit
                try:
                    r = money_day(st, (parse_qs(urlsplit(self.path).query).get("date") or [""])[0][:10])
                except Exception as e:  # noqa: BLE001
                    r = {"error": str(e)}
                body, ctype = json.dumps(r, ensure_ascii=False).encode(), "application/json"
            elif path == "/api/ipad":
                body, ctype = json.dumps(ipad_payload(st), ensure_ascii=False).encode(), "application/json"
            elif path in ("/old", "/old/", "/mac", "/mac/"):   # patch_macnew_20261112
                with open(os.path.join(HERE, "dashboard.html" if path.startswith("/old") else "mac.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/iphone", "/iphone/"):   # patch_iphone_20261107
                with open(os.path.join(HERE, "iphone.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path in ("/ipad", "/ipad/"):
                with open(os.path.join(HERE, "ipad.html"), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            elif path == "/api/display":
                body, ctype = json.dumps(display_payload(st), ensure_ascii=False).encode(), "application/json"
            elif path == "/api/status":
                with st.lock:
                    body = json.dumps({
                        "reading": st.reading.as_dict() if st.reading else None,
                        "level": st.level,
                        "updated": st.updated.isoformat() if st.updated else None,
                        "error": st.error,
                    }, ensure_ascii=False).encode()
                ctype = "application/json"
            elif path in ("/", "/index.html"):
                with open(os.path.join(HERE, pick_page(self.headers.get("User-Agent") or "", self.path)), "rb") as f:
                    body = f.read()
                ctype = "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    return H


# ---------------------------------------------------------------- メイン

def restore(st):
    """起動時にログから 24 時間グラフと時間別 kWh を復元する。"""
    rows = read_logs()
    since = time.time() - 86400
    for t, p, imp, exp in rows:
        ep = int(t.timestamp())
        if p is not None and ep >= since:
            st.history.add(ep, int(p))
        st.add_energy(ep, imp, exp)
    for t, r in read_energy_logs():
        ep = int(t.timestamp())
        if ep >= since:
            if r["solar_w"] is not None:
                st.hist_solar.add(ep, int(r["solar_w"]))
            if r["home_w"] is not None:
                st.hist_home.add(ep, int(r["home_w"]))
            if r.get("battery_w") is not None:
                st.hist_batt.add(ep, int(r["battery_w"]))
        st.add_energy_x(ep, r["solar_kwh"], r["battery_charged_kwh"], r["battery_discharged_kwh"])


def fetch_echonet(st, token):
    """毎分: 太陽光・蓄電池・分電盤。ない家・失敗したときは None のまま。"""
    try:
        raw, _ = api_get(token, API_BASE + "/1/echonetlite/appliances")
    except RateLimited:
        raise
    except Exception:
        return None
    data = json.loads(raw)
    parsed = he.parse_echonet(data)
    with st.lock:
        st.echonet = echonet_summary(data)
        st.solar, st.battery, st.dist = parsed["solar"], parsed["battery"], parsed["dist"]
    return parsed


def refresh_extras(st, token):
    """5 分ごと: Remo 本体のセンサー。失敗しても電力の取得は続ける。"""
    try:
        raw, _ = api_get(token, API_BASE + "/1/devices")
        devs = device_summary(json.loads(raw))
        with st.lock:
            st.devices = devs
            st.devices_updated = dt.datetime.now(JST)
    except RateLimited:
        raise
    except Exception as e:
        print("センサー取得失敗:", e)


_lan_reader = None


def read_lan_all(st, now):
    """蓄電池の装置（LAN_PCS_IP）から太陽光・蓄電池・買電/売電・外部機器を読む。失敗なら None。"""
    global _lan_reader
    ip = cfg("LAN_PCS_IP", "192.168.1.30")
    if not ip:
        return None
    cache = os.path.join(LOG_DIR, "pcs_ip.txt")  # 前に見つけた装置の IP（DHCP で変わることがあるので設定より優先）
    try:
        if _lan_reader is None:
            try:
                with open(cache) as f:
                    ip = f.read().strip() or ip
            except OSError:
                pass
            _lan_reader = lan.Reader(ip)
        before = _lan_reader.ip
        try:
            x = _lan_reader.read_all()
        finally:
            if _lan_reader.ip != before:
                print("蓄電池の装置の IP が変わりました: %s → %s" % (before, _lan_reader.ip), flush=True)
                with open(cache, "w") as f:
                    f.write(_lan_reader.ip)
        v = {"external_w": x["external_w"], "external_gen_kwh": x["external_gen_kwh"],
             "time": now.isoformat(timespec="seconds")}
        with st.lock:
            st.lan, st.lan_error = v, None
            if v["external_gen_kwh"] is not None:
                st.ext_day.setdefault(now.date().isoformat(), v["external_gen_kwh"])
        return x
    except Exception as e:
        with st.lock:
            st.lan_error = str(e)
        return None


def log_external(st, now, x):
    path = os.path.join(LOG_DIR, "external_%s.csv" % now.strftime("%Y-%m"))
    new = not os.path.exists(path)
    sol, bat, dist = x.get("solar") or {}, x.get("battery") or {}, x.get("dist") or {}
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["time", "external_w", "external_gen_kwh", "pcs_solar_w", "pcs_battery_w", "pcs_soc"])
        w.writerow([now.isoformat(timespec="seconds"), x.get("external_w"), x.get("external_gen_kwh"),
                    sol.get("power_w"), bat.get("power_w"), bat.get("soc")])


EXT_MAX_STEP_KWH = 30  # これより大きい増え方は積算値の飛び（装置の交換など）とみなして足さない


def add_external(st, epoch, kwh):
    """外部機器の発電の積算 kWh の増えた分を、その時間の発電に足す"""
    if kwh is None:
        return
    if st.last_ext is not None and 0 <= kwh - st.last_ext < EXT_MAX_STEP_KWH:
        h = int(epoch) - int(epoch) % 3600
        v = st.hourly_x.setdefault(h, [0.0, 0.0, 0.0])
        v[0] = round(v[0] + kwh - st.last_ext, 4)
    st.last_ext = kwh


def restore_external(st):
    """external_*.csv から外部機器の発電を戻す（restore() は太陽光だけで hourly_x を作るので二重には数えない）"""
    for path in sorted(glob.glob(os.path.join(LOG_DIR, "external_*.csv"))):
        try:
            with open(path, newline="") as f:
                for r in csv.DictReader(f):
                    k = _num(r.get("external_gen_kwh"))
                    if k is not None:
                        st.ext_day.setdefault(r["time"][:10], k)
                        try:
                            ep = dt.datetime.fromisoformat(r["time"]).timestamp()
                        except (ValueError, TypeError):
                            continue
                        add_external(st, ep, k)
        except OSError:
            pass


def lan_payload(st, now):
    v = st.lan or {}
    day = now.date().isoformat()
    k = v.get("external_gen_kwh")
    first = st.ext_day.get(day)
    return {"power_w": v.get("external_w"), "today_kwh": None if k is None or first is None else round(k - first, 3),
            "total_kwh": k, "error": st.lan_error, "time": v.get("time")}


BATT_EVENTS = os.path.join(LOG_DIR, "battery_events.jsonl")


def restore_battery_events(st):
    try:
        with open(BATT_EVENTS) as f:
            evs = [json.loads(line) for line in f if line.strip()]
    except (OSError, ValueError):
        return
    st.batt_events = evs[-200:]
    if evs:
        st.batt_detector.state = evs[-1].get("to")


def update_battery_insight(st, now, grid_w, sol, bat, home):
    """毎分: 蓄電池の状態を判定し、変わったら理由の推定と一緒に記録する。"""
    if not bat or bat.get("power_w") is None:
        return
    with st.lock:
        day, outlook, _ = st.coming_day(now)
        ctx = {"t": now, "soc": bat.get("soc"), "solar_w": sol.get("power_w"), "home_w": home,
               "grid_w": grid_w, "batt_w": bat.get("power_w"), "settings": load_tariff_settings(),
               "tomorrow": day, "outlook": outlook, "warnings": list(st.warnings)}
        state = bi.classify(ctx["solar_w"], ctx["batt_w"], ctx["soc"])
        changed = st.batt_detector.update(state)
        cur = st.batt_detector.state or state
        st.batt_now = {"state": cur, "name": bi.STATE_NAMES.get(cur), "band": bi.price_band(now, ctx["settings"])[0],
                       "reason": bi.explain(cur, ctx), "since": st.batt_events[-1]["time"] if st.batt_events else None}
        ev = None
        if changed:
            ev = bi.make_event(changed[0], changed[1], ctx)
            st.batt_events.append(ev)
            st.batt_events = st.batt_events[-200:]
            st.batt_now["since"] = ev["time"]
    if ev:
        try:
            with open(BATT_EVENTS, "a") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except OSError as e:
            print("蓄電池の記録に失敗:", e)
        print("          蓄電池: %s → %s  %s" % (ev["from_name"], ev["to_name"], ev["reason"]), flush=True)


def weather_loop(st):
    """1 時間ごと: 設定した地域の天気予報と気象警報（Remo の API 回数には影響しない）。"""
    while True:
        err = []
        try:
            pl = placem.load() if placem else {"lat": wx.LAT, "lon": wx.LON, "office": wx.JMA_PREF, "area": wx.JMA_AREA}
            days = bi.summarize_forecast(wx.fetch_forecast(pl["lat"], pl["lon"]))
            with st.lock:
                st.forecast = days
        except Exception as e:
            err.append("天気予報: %s" % e)
        try:
            w = wx.fetch_warnings(pl["office"], pl["area"])
            with st.lock:
                st.warnings = w
        except Exception as e:
            err.append("気象警報: %s" % e)
        with st.lock:
            st.weather_updated = dt.datetime.now(JST)
            st.weather_error = " / ".join(err) or None
        if err:
            print("天気の取得失敗:", st.weather_error, flush=True)
        if placem:   # 地域を変えたらすぐ取り直す
            placem.WAKE.wait(3600 if not err else 600)
            placem.WAKE.clear()
        else:
            time.sleep(3600 if not err else 600)


def rooms_loop(st):
    """5 分ごと: 部屋の温度・湿度（SwitchBot と Remo）を log/rooms_YYYY-MM.csv に記録。"""
    time.sleep(60)
    while True:
        try:
            p = ipad_payload(st)
            rooms = [{"room": r.get("room") or r.get("name"), "temp_c": r.get("temp_c"), "humidity": r.get("humidity")}
                     for r in (p.get("remo_rooms") or []) + ((p.get("switchbot") or {}).get("rooms") or [])]
            pam.append_rooms(LOG_DIR, dt.datetime.now(JST), rooms)
        except Exception as e:
            print("部屋の記録に失敗:", e, flush=True)
        time.sleep(300 - time.time() % 300)


WATCH_FILES = ["mac_monitor.py", "remo_logic.py", "energy_stats.py", "home_energy.py", "tariffs.py", "echonet_lan.py",
               "battery_insight.py", "weather.py", "config.py", "switchbot.py", "ipad_history.py",
               "aircon_history.py", "tv_cast.py", "place.py", "bill.py", "pages_api.py", "nfc_tags.py", "house_api.py"]


def _mtimes():
    out = {}
    for f in WATCH_FILES:
        try:
            out[f] = os.path.getmtime(os.path.join(HERE, f))
        except OSError:
            out[f] = None
    return out


def write_snapshot(st):
    """log/latest.json に最新の状態（グラフ用の長い配列は除く）を書く。電子ペーパーや確認用。"""
    try:
        d = dashboard_payload(st)
        d.pop("hourly", None)
        d.pop("recent", None)
        tmp = os.path.join(LOG_DIR, "latest.json.tmp")
        with open(tmp, "w") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, os.path.join(LOG_DIR, "latest.json"))
    except Exception as e:
        print("latest.json 書き込み失敗:", e)


def poll_loop(st, token, once=False):
    """家の LAN（蓄電池の装置）から LAN_INTERVAL 秒ごとに読み、Nature の API はメーターの積算と
    家電・センサーのために CLOUD_INTERVAL 秒ごとに読む。LAN が読めないときは API だけで毎分動く。"""
    lan_every = max(5, cfg("LAN_INTERVAL", 10))
    cloud_every = max(60, cfg("CLOUD_INTERVAL", 300))
    log_every = 60
    pacer = rl.PollPacer(cfg("POLL_INTERVAL", 60))
    levels = rl.LevelClassifier(cfg("LEVEL_THRESHOLDS", [500, 1500, 3000]), cfg("LEVEL_HYSTERESIS", 50))
    alarm_w = alarm_watts()
    alarm = rl.Alarm(alarm_w, confirm=cfg("ALARM_CONFIRM", 2), cooldown_s=cfg("ALARM_COOLDOWN_S", 600))
    away = rl.AwayUsageWatch(cfg("AWAY_ALERT_W", 800), cfg("AWAY_ALERT_MINUTES", 15))
    extras_every = cfg("EXTRAS_INTERVAL", 300)
    next_extras = next_cloud = next_log = 0
    started_mtimes = _mtimes()
    while True:
        if not once and _mtimes() != started_mtimes:
            # プログラムや設定が更新されたら、自分自身を起動し直して新しい版で続ける
            print("プログラムが更新されたので再起動します", flush=True)
            os.execv(sys.executable, [sys.executable, "-u"] + sys.argv)
        now = dt.datetime.now(JST)
        t = int(now.timestamp())
        x = None if once else read_lan_all(st, now)
        lan_ok = x is not None and x["dist"] and x["dist"].get("power_w") is not None
        try:
            # ---- Nature の API（メーターの積算・家電）: 5 分ごと。LAN が読めないときは毎分
            if once or t >= next_cloud:
                reading, remaining, full = fetch_reading(token, cfg("METER_INDEX", 0))
                occupied = fetch_presence()
                with st.lock:
                    st.reading, st.error = reading, None
                    st.occupied, st.remaining = occupied, remaining
                    st.wrap = st.wrap_export = reading.wrap_kwh
                    st.add_energy(t, reading.import_kwh, reading.export_kwh)
                    st.meter = meter_details(full, cfg("METER_INDEX", 0))
                    st.appliances = appliance_summary(full)
                if not lan_ok and not once:
                    x = fetch_echonet(st, token)
                    if x is not None:
                        x = dict(x, external_w=None, external_gen_kwh=None)
                next_cloud = t + (cloud_every if lan_ok else pacer.on_success())
                if not once and t >= next_extras:
                    next_extras = t + extras_every
                    refresh_extras(st, token)
        except RateLimited as e:
            wait = pacer.on_failure(rate_limited=True, retry_after=e.retry_after)
            next_cloud = t + wait
            with st.lock:
                st.error = None if lan_ok else "API の回数制限中。%d 秒待ちます" % wait
            print("API の回数制限中。%d 秒待ちます" % wait, flush=True)
        except rl.NoSmartMeter as e:
            sys.exit(str(e) + "。Remo アプリでスマートメーターがつながっているか確認してください")
        except Exception as e:
            wait = pacer.on_failure()
            next_cloud = t + wait
            with st.lock:
                st.error = None if lan_ok else "取得失敗: %s（%d 秒後に再試行）" % (e, wait)
            print("API 取得失敗: %s" % e, flush=True)
            if once:
                raise

        rd = st.reading
        grid_w = x["dist"]["power_w"] if lan_ok else (rd.power_w if rd else None)
        if grid_w is None:
            if once:
                return
            time.sleep(lan_every)
            continue
        sol = (x or {}).get("solar") or {}
        bat = (x or {}).get("battery") or {}
        ext = (x or {}).get("external_w")
        ext_pos = max(0, ext) if ext is not None else 0
        home = he.home_power(grid_w, (sol.get("power_w") or 0) + ext_pos, bat.get("power_w")) if (sol or bat) else None
        occupied = st.occupied
        with st.lock:
            st.grid_w, st.updated, st.source = grid_w, now, ("LAN" if lan_ok else "API")
            st.level = levels.update(grid_w)
            if x and (x.get("solar") or x.get("battery")):
                st.solar, st.battery, st.home_w = x.get("solar"), x.get("battery"), home
                if lan_ok:
                    st.dist = x.get("dist")

        if lan_ok and home is not None and not once:
            try:
                append_fast_log(now, home, grid_w, (sol.get("power_w") or 0) + ext_pos, bat.get("power_w"))
            except Exception as e:
                print("細かい記録に失敗:", e, flush=True)

        # ---- 1 分ごと: 記録・グラフ・蓄電池の判定
        if once or t >= next_log:
            next_log = t + log_every
            mr = rl.MeterReading(grid_w, rd.import_kwh if rd else None, rd.export_kwh if rd else None,
                                 rd.wrap_kwh if rd else None)
            with st.lock:
                st.history.add(t, grid_w)
                if sol or bat:
                    if sol.get("power_w") is not None:
                        st.hist_solar.add(t, sol["power_w"] + ext_pos)
                    if home is not None:
                        st.hist_home.add(t, home)
                    if bat.get("power_w") is not None:
                        st.hist_batt.add(t, bat["power_w"])
                    st.add_energy_x(t, sol.get("total_kwh"), bat.get("charged_kwh"), bat.get("discharged_kwh"))
                add_external(st, t, (x or {}).get("external_gen_kwh"))
            if not once:
                append_log(now, mr)
                if sol or bat:
                    append_energy_log(now, x.get("solar"), x.get("battery"), home)
                    log_external(st, now, x)
                    try:
                        update_battery_insight(st, now, grid_w, dict(sol, power_w=(sol.get("power_w") or 0) + ext_pos), bat, home)
                    except Exception as e:
                        print("蓄電池の判定に失敗:", e, flush=True)
            lvl = st.level
            print("%s [%s] 買電 %6s W  %-6s 発電 %s W%s  消費 %s W  蓄電池 %s%% %s W  買電積算 %s kWh  売電積算 %s kWh" % (
                now.strftime("%H:%M:%S"), "LAN" if lan_ok else "API", grid_w, LEVEL_NAMES[lvl] if lvl is not None else "",
                sol.get("power_w"), "(+外部 %s)" % ext if ext else "", home, bat.get("soc"), bat.get("power_w"),
                rd.import_kwh if rd else None, rd.export_kwh if rd else None), flush=True)
            if alarm.update(grid_w, t):
                notify("電気の使いすぎ注意", "いま %s W（警告ライン %s W）。ブレーカーに注意" % (grid_w, alarm_w))
            if away.update(grid_w, occupied, t):
                notify("消し忘れかも", "不在なのに %s W 使っています" % grid_w)
            if not once:
                try:
                    read_aircons(st, now)
                except Exception as e:
                    print("エアコンの読み取りに失敗:", e, flush=True)
                try:
                    notify_watch(st, now)
                except Exception as e:
                    print("お知らせの判定に失敗:", e, flush=True)
                write_snapshot(st)
        if once:
            return
        time.sleep(lan_every if lan_ok else max(5, next_cloud - int(time.time())))


def main():
    ap = argparse.ArgumentParser(description="Nature Remo E の電力を Mac で見る")
    ap.add_argument("--once", action="store_true", help="1 回だけ取得して終了")
    ap.add_argument("--port", type=int, default=cfg("WEB_PORT", 8765))
    ap.add_argument("--no-web", action="store_true", help="Web ページを出さない")
    args = ap.parse_args()

    token = load_token()
    st = State()
    if args.once:
        poll_loop(st, token, once=True)
        return
    restore(st)
    restore_battery_events(st)
    restore_external(st)
    # 調査: log/echonet_scan.request があれば、家の LAN の ECHONET Lite 機器を 1 回だけ読む（読むだけ）
    if os.path.exists(os.path.join(LOG_DIR, "echonet_scan.request")):
        def _scan():
            try:
                sys.path.insert(0, os.path.join(HERE, "tools"))
                import echonet_scan
                echonet_scan.main()
            except Exception as e:
                print("ECHONET 調査に失敗:", e, flush=True)
            try:
                os.replace(os.path.join(LOG_DIR, "echonet_scan.request"), os.path.join(LOG_DIR, "echonet_scan.done"))
            except OSError:
                pass
        threading.Thread(target=_scan, daemon=True).start()
    threading.Thread(target=weather_loop, args=(st,), daemon=True).start()
    if pam:
        threading.Thread(target=rooms_loop, args=(st,), daemon=True).start()
    if tv_cast:
        tv_cast.start(LOG_DIR)
    try:   # patch_lanscan_20261107
        import lan_scan
        threading.Thread(target=lan_scan.watch, args=(LOG_DIR,), daemon=True).start()
    except Exception as e:
        print("lan_scan.py を読み込めません:", e, flush=True)
    global SB
    if sbm:
        SB = sbm.SwitchBot().start()
    if not args.no_web:
        # 既定は 127.0.0.1（この Mac からだけ）。家の他の端末からも見るなら WEB_HOST = "0.0.0.0"
        host = cfg("WEB_HOST", "127.0.0.1")
        srv = ThreadingHTTPServer((host, args.port), make_handler(st))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        print("ブラウザで http://localhost:%d を開いてください（Ctrl-C で終了）" % args.port)
    try:
        poll_loop(st, token)
    except KeyboardInterrupt:
        print("\n終了します")


# ---- patch_rated_20261107: 太陽光の最大と今の割合・今日の最高、蓄電池の最大
def solar_stats(d):
    sol = d.get("solar") or {}
    if not sol:
        return None
    panel = cfg("SOLAR_PANEL_KW", None)
    rated = round(float(panel) * 1000) if panel else sol.get("rated_w")
    ext = max(0, (d.get("external") or {}).get("power_w") or 0)
    now_w = (sol.get("power_w") or 0) + ext
    day0 = int(dt.datetime.now(JST).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    pts = [(t, w) for t, w in (d.get("recent_solar") or []) if t >= day0 and w is not None]
    pk = max(pts, key=lambda p: p[1]) if pts else None
    pct = lambda w: None if not rated else round(w / rated * 100)
    return {"rated_w": rated, "rated_from": "panel" if panel else ("pcs" if rated else None),
            "pcs_rated_w": sol.get("rated_w"), "now_w": now_w, "pct": pct(now_w),
            "peak_w": pk[1] if pk else None, "peak_pct": pct(pk[1]) if pk else None,
            "peak_at": dt.datetime.fromtimestamp(pk[0], JST).strftime("%H:%M") if pk else None}


_dash_rated0 = dashboard_payload


def dashboard_payload(st):
    d = _dash_rated0(st)
    d["solar_stats"] = solar_stats(d)
    return d


_ipad_rated0 = ipad_payload


def ipad_payload(st):
    p = _ipad_rated0(st)
    b = st.battery or {}
    p["power"]["solar_stats"] = solar_stats(dashboard_payload(st))
    p["power"]["battery_max"] = {k: b.get(k) for k in ("rated_wh", "soh", "charge_max_w", "discharge_max_w", "discharge_capacity_wh")}
    return p


# ---------------------------------------------------------------- patch_money_20261114
# 売電・買電の収支（いまの W × 単価、今日・今回の検針期間の合計）
def _money_price(ts, t):
    """その時間に 1kWh 買ったときの単純な単価（円/kWh）と時間帯の名前・キー。"""
    p = tf.PLANS[ts["plan"]]
    kind = p["kind"]
    adj = float(ts.get("fuel_adj") or 0) + float(ts.get("renewable") or 0)
    if kind == "denka_e":
        b = tf._band(t, kind)
        disc = 1 - float(ts.get("denka_discount") or 0) / 100
        return p["day" if b == "day" else "night"] * disc + adj, ("平日昼間" if b == "day" else "夜間・休日"), b
    if kind == "tier":
        return p["tiers"][0][1] + adj, "", "all"
    h = int(t.timestamp())
    b = tf._band(t, kind)
    names = {"day": "昼間", "me": "朝夕", "night": "夜間", "holiday_day": "休日昼間", "day_summer": "平日昼間（夏）", "day_other": "平日昼間"}
    return tf.hourly_costs([(h, 1.0)], ts).get(h, 0.0), names.get(b, ""), b


def _money_sum(st, ts, t0, t1):
    bk = bkwh = sk = 0.0
    for h, v in list(st.hourly.items()):
        if t0 <= h < t1:
            i = max(0.0, v[0] or 0.0)
            bkwh += i
            bk += i * _money_price(ts, dt.datetime.fromtimestamp(h, JST))[0]
            sk += max(0.0, (v[1] if len(v) > 1 else 0) or 0.0)
    sp = tf.sell_price(ts)
    return {"buy_kwh": round(bkwh, 2), "buy_yen": round(bk), "sell_kwh": round(sk, 2), "sell_yen": round(sk * sp),
            "net": round(sk * sp) - round(bk)}


def money_payload(st):
    now = dt.datetime.now(JST)
    ts = load_tariff_settings()
    p = tf.PLANS[ts["plan"]]
    gw = st.grid_w or 0
    bp, band, bkey = _money_price(ts, now)
    sp = tf.sell_price(ts)
    state = "sell" if gw < -5 else ("buy" if gw > 5 else "none")
    yen_h = (-gw / 1000.0 * sp) if gw < 0 else (-gw / 1000.0 * bp)
    out = {"grid_w": gw, "state": state, "buy_price": round(bp, 2), "band": band, "sell_price": sp,
           "yen_h": round(yen_h, 1), "plan_name": p["name"], "discount": ts.get("denka_discount") if p["kind"] == "denka_e" else 0,
           "incl": None, "period": None}
    d0 = int(dt.datetime.combine(now.date(), dt.time(), JST).timestamp())
    out["today"] = _money_sum(st, ts, d0, d0 + 86400)
    try:
        if billm:
            m = billm.load_meter(now.date())
            p0 = int(dt.datetime.combine(dt.date.fromisoformat(m["last"]), dt.time(), JST).timestamp())
            p1 = int(dt.datetime.combine(dt.date.fromisoformat(m["next"]), dt.time(), JST).timestamp())
            out["period"] = dict(_money_sum(st, ts, p0, p1), start=m["last"])
            if p["kind"] == "denka_e":
                used = sum(max(0.0, v[0] or 0.0) for h, v in list(st.hourly.items())
                           if p0 <= h < p1 and tf._band(dt.datetime.fromtimestamp(h, JST), "denka_e") == bkey)
                incl = p["incl_day_kwh"] if bkey == "day" else p["incl_night_kwh"]
                out["incl"] = {"band": band, "kwh": incl, "used": round(used, 1), "left": round(max(0.0, incl - used), 1)}
    except Exception as e:  # noqa: BLE001  収支の計算で画面全体を止めない
        out["error"] = str(e)
    return out


_ipad_money0 = ipad_payload


def ipad_payload(st):
    p = _ipad_money0(st)
    try:
        p["money"] = money_payload(st)
    except Exception as e:  # noqa: BLE001
        p["money"] = None
        p["money_error"] = str(e)
    return p


# ---------------------------------------------------------------- patch_money_day_20261114
def money_day(st, date_s):
    """その日（JST 0 時〜24 時）の売電・買電の円と収支。"""
    d = dt.date.fromisoformat(date_s)
    t0 = int(dt.datetime.combine(d, dt.time(), JST).timestamp())
    ts = load_tariff_settings()
    with st.lock:
        hours = sum(1 for h in st.hourly if t0 <= h < t0 + 86400)
    r = _money_sum(st, ts, t0, t0 + 86400)
    r.update(date=d.isoformat(), hours=hours)
    return r


# ---------------------------------------------------------------- patch_plugs_20261114
def merge_plugs(r):
    """家電の内訳に SwitchBot プラグミニの実測を足す。加湿器を実測しているときは推測の加湿器を外す。"""
    try:
        plugs = SB.plugs_payload() if SB and hasattr(SB, "plugs_payload") else []
    except Exception:  # noqa: BLE001
        plugs = []
    fresh = [p for p in plugs if p.get("power_w") is not None and p.get("at")
             and time.time() - dt.datetime.fromisoformat(p["at"]).timestamp() < 600]
    if not fresh:
        return r
    items = list(r.get("items") or [])
    removed = 0.0
    labels = " ".join(p["label"] for p in fresh)
    keep = []
    for i in items:
        if "加湿器" in labels and "加湿器" in i.get("name", ""):
            if not i.get("cycle") or i.get("on_now"):
                removed += i.get("power_w") or 0
            continue
        keep.append(i)
    meas = 0.0
    for p in fresh:
        w = p["power_w"] or 0.0
        meas += w
        keep.append({"name": p["label"], "power_w": round(w), "source": "plug", "on": p["on"], "cycle": False,
                     "today_kwh": p.get("today_kwh"), "at": p["at"], "since": None, "min": None, "conf": 1.0})
    r = dict(r)
    r["items"] = sorted(keep, key=lambda i: -(i.get("power_w") or 0))
    if "rest_w" in r:
        r["rest_w"] = round(max(0.0, (r.get("rest_w") or 0) + removed - meas))
    r["plugs"] = fresh
    return r


# ---------------------------------------------------------------- patch_plugs_ipad_20261114
_ipad_plugs0 = ipad_payload


def ipad_payload(st):
    p = _ipad_plugs0(st)
    try:
        p["plugs"] = SB.plugs_payload() if SB and hasattr(SB, "plugs_payload") else []
    except Exception:  # noqa: BLE001
        p["plugs"] = []
    return p


if __name__ == "__main__":
    main()
