"""詳しいグラフ画面（買電・売電 /grid、家で使った電気 /use、部屋の温湿度 /rooms、天気と発電の見込み /forecast）用の集計（標準ライブラリだけ）。

  log/rooms_YYYY-MM.csv   time, room, temp_c, humidity   （mac_monitor の rooms_loop が 5 分ごとに追記）
"""
import csv
import datetime as dt
import json
import os
import threading
import time
import urllib.request

JST = dt.timezone(dt.timedelta(hours=9))


# ---------------------------------------------------------------- 日ごとの買電・売電（st.hourly から）
def days(hourly, settings, n=31, now=None, band=None, sell_price=None):
    """[{date, import_kwh, import_day_kwh, import_night_kwh, export_kwh, sell_yen}] 新しい日が先。

    band(t) は時間帯名を返す関数（tariffs._band）。でんかeなら day = 平日昼間、それ以外は夜間・休日。
    """
    now = now or dt.datetime.now(JST)
    first = (now - dt.timedelta(days=n - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    acc = {}
    for h, v in hourly.items():
        t = dt.datetime.fromtimestamp(h, JST)
        if t < first:
            continue
        d = acc.setdefault(t.date().isoformat(), {"import_kwh": 0.0, "import_day_kwh": 0.0, "import_night_kwh": 0.0,
                                                   "export_kwh": 0.0, "hours": 0})
        imp, exp = (v[0] or 0), (v[1] or 0)
        d["import_kwh"] += imp
        d["export_kwh"] += exp
        d["hours"] += 1
        if band:
            d["import_day_kwh" if band(t) == "day" else "import_night_kwh"] += imp
    out = []
    for k in sorted(acc, reverse=True):
        d = acc[k]
        row = {"date": k, "hours": d["hours"]}
        for f in ("import_kwh", "import_day_kwh", "import_night_kwh", "export_kwh"):
            row[f] = round(d[f], 2)
        row["sell_yen"] = None if sell_price is None else round(d["export_kwh"] * sell_price)
        out.append(row)
    return out


# ---------------------------------------------------------------- 部屋の温度・湿度の記録
ROOM_FIELDS = ["time", "room", "temp_c", "humidity"]
ROOM_SPANS = {"24h": (86400, 900), "3d": (3 * 86400, 1800), "7d": (7 * 86400, 3600), "30d": (30 * 86400, 6 * 3600)}


def append_rooms(log_dir, now, rooms):
    """rooms: [{"room": 名前, "temp_c": 20.1, "humidity": 55}]"""
    path = os.path.join(log_dir, "rooms_%s.csv" % now.strftime("%Y-%m"))
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(ROOM_FIELDS)
        for r in rooms:
            if r.get("temp_c") is None and r.get("humidity") is None:
                continue
            w.writerow([now.isoformat(timespec="seconds"), r.get("room"), r.get("temp_c"), r.get("humidity")])


def _f(s):
    try:
        return float(s) if s not in (None, "", "None") else None
    except ValueError:
        return None


def rooms_history(log_dir, span="24h", now=None):
    span_s, step = ROOM_SPANS.get(span, ROOM_SPANS["24h"])
    end = int(now if now is not None else time.time())
    end = end - end % 60 + 60
    start = end - span_s
    start -= start % step
    n = (end - start + step - 1) // step
    acc, order = {}, []
    d = dt.datetime.fromtimestamp(start, JST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = dt.datetime.fromtimestamp(end, JST)
    while d <= last:
        try:
            with open(os.path.join(log_dir, "rooms_%s.csv" % d.strftime("%Y-%m")), newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        t = dt.datetime.fromisoformat(r["time"]).timestamp()
                    except (KeyError, ValueError, TypeError):
                        continue
                    if not (start <= t < end):
                        continue
                    name = r.get("room") or "?"
                    if name not in acc:
                        acc[name] = [[0.0, 0, 0.0, 0] for _ in range(n)]
                        order.append(name)
                    a = acc[name][int((t - start) // step)]
                    tc, hu = _f(r.get("temp_c")), _f(r.get("humidity"))
                    if tc is not None:
                        a[0] += tc; a[1] += 1
                    if hu is not None:
                        a[2] += hu; a[3] += 1
        except OSError:
            pass
        d = (d + dt.timedelta(days=32)).replace(day=1)
    rooms = []
    for name in order:
        a = acc[name]
        rooms.append({"room": name,
                      "temp": [None if x[1] == 0 else round(x[0] / x[1], 1) for x in a],
                      "hum": [None if x[3] == 0 else round(x[2] / x[3]) for x in a]})
    return {"span": span, "start": start, "end": end, "step": step,
            "t": [start + i * step for i in range(n)], "rooms": rooms}



# ---------------------------------------------------------------- プラグミニごとの消費電力（log/plugs_YYYY-MM.csv）patch_plug_graph_20261115
PLUG_SPANS = {"6h": (6 * 3600, 300), "24h": (86400, 600), "3d": (3 * 86400, 1800), "7d": (7 * 86400, 3600), "30d": (30 * 86400, 6 * 3600)}


def plugs_history(log_dir, span="24h", now=None):
    """プラグごとに、区切りごとの平均 W と kWh、期間の合計 kWh・最大 W・使っていた時間。"""
    span_s, step = PLUG_SPANS.get(span, PLUG_SPANS["24h"])
    end = int(now if now is not None else time.time())
    end = end - end % 60 + 60
    start = end - span_s
    start -= start % step
    n = (end - start + step - 1) // step
    rows = {}   # id -> [(t, w, on)]
    label = {}
    d = dt.datetime.fromtimestamp(start - 3600, JST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = dt.datetime.fromtimestamp(end, JST)
    while d <= last:
        try:
            with open(os.path.join(log_dir, "plugs_%s.csv" % d.strftime("%Y-%m")), newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        t = dt.datetime.fromisoformat(r["time"]).timestamp()
                    except (KeyError, ValueError, TypeError):
                        continue
                    if not (start - 600 <= t < end):
                        continue
                    pid = r.get("id") or r.get("name") or "?"
                    w = _f(r.get("power_w"))
                    if w is None:
                        continue
                    rows.setdefault(pid, []).append((t, w, r.get("on") == "1"))
                    label[pid] = r.get("label") or r.get("name") or pid
        except OSError:
            pass
        d = (d + dt.timedelta(days=32)).replace(day=1)
    plugs = []
    for pid, a in rows.items():
        a.sort()
        sw, cnt, kwh = [0.0] * n, [0] * n, [0.0] * n
        tot, peak, on_s = 0.0, None, 0.0
        for i, (t, w, on) in enumerate(a):
            nxt = a[i + 1][0] if i + 1 < len(a) else min(end, time.time())
            dur = max(0.0, min(nxt - t, 300.0))   # 間が空いたら 5 分までしか数えない
            t0 = max(t, start)
            if t0 >= t + dur:
                continue
            k = int((t0 - start) // step)
            if 0 <= k < n:
                sw[k] += w; cnt[k] += 1
                e = w * (t + dur - t0) / 3600000.0
                kwh[k] += e; tot += e
                peak = w if peak is None or w > peak else peak
                if w >= 3:
                    on_s += t + dur - t0
        plugs.append({"id": pid, "label": label[pid],
                      "w": [None if c == 0 else round(x / c, 1) for x, c in zip(sw, cnt)],
                      "kwh": [round(x, 4) for x in kwh],
                      "total_kwh": round(tot, 3), "peak_w": peak, "on_h": round(on_s / 3600, 2),
                      "first": a[0][0] if a else None})
    plugs.sort(key=lambda p: p["label"])
    return {"span": span, "start": start, "end": end, "step": step,
            "t": [start + i * step for i in range(n)], "plugs": plugs}

# ---------------------------------------------------------------- 外の気温・湿度（部屋の画面に重ねる。Open-Meteo の 1 時間ごと）
OUT_URL = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&timezone=Asia%%2FTokyo"
           "&past_days=%d&forecast_days=2&hourly=temperature_2m,relative_humidity_2m")
_out_cache = {}
_out_fail = {}


def outdoor(lat, lon, start, end, now=None, max_age=1800):
    """start〜end（epoch）の外の気温・湿度。過去は実況に近い値、これからは予報。{t, temp, hum, now}"""
    now = now or time.time()
    past = max(1, min(92, int((now - start) // 86400) + 2))
    past = next(p for p in (3, 8, 32, 92) if p >= past)   # キャッシュが効くように段階に丸める
    key = (round(lat, 3), round(lon, 3), past)
    with _lock:
        c = _out_cache.get(key)
    if not c or now - c[0] > max_age:
        # つながらないときに部屋のグラフ全体を待たせないよう、短く待って、失敗はしばらく覚えておく
        with _lock:
            fail = _out_fail.get(key)
        if fail and now - fail[0] < 600:
            if not c:
                raise RuntimeError(fail[1])
        else:
            try:
                req = urllib.request.Request(OUT_URL % (lat, lon, past), headers={"User-Agent": "PowerMonitor/1.0"})
                with urllib.request.urlopen(req, timeout=4) as r:
                    data = json.loads(r.read().decode("utf-8"))
                c = (now, data)
                with _lock:
                    _out_cache[key] = c
                    _out_fail.pop(key, None)
            except Exception as e:
                with _lock:
                    _out_fail[key] = (now, str(e))
                if not c:   # 古いキャッシュがあればそれを使う
                    raise
    h = c[1].get("hourly") or {}
    out = {"t": [], "temp": [], "hum": [], "now": int(now)}
    for i, x in enumerate(h.get("time") or []):
        t = int(dt.datetime.fromisoformat(x).replace(tzinfo=JST).timestamp())
        if start - 3600 <= t <= end + 3600:
            out["t"].append(t)
            out["temp"].append((h.get("temperature_2m") or [None] * (i + 1))[i])
            out["hum"].append((h.get("relative_humidity_2m") or [None] * (i + 1))[i])
    return out


# ---------------------------------------------------------------- 1 時間ごとの発電の見込み（Open-Meteo の日射量から）
HOURLY_URL = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&timezone=Asia%%2FTokyo"
              "&past_days=2&forecast_days=3&hourly=shortwave_radiation,cloud_cover,temperature_2m,"
              "precipitation_probability,weather_code")
_cache = {"at": 0, "key": None, "data": None, "error": None}
_lock = threading.Lock()


def fetch_hourly(lat, lon, max_age=1800):
    key = (round(lat, 3), round(lon, 3))
    with _lock:
        if _cache["data"] and _cache["key"] == key and time.time() - _cache["at"] < max_age:
            return _cache["data"]
    req = urllib.request.Request(HOURLY_URL % (lat, lon), headers={"User-Agent": "PowerMonitor/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    with _lock:
        _cache.update(at=time.time(), key=key, data=data)
    return data


def forecast_hourly(data, panel_kw, actual_kw, now=None):
    """data: Open-Meteo の hourly。actual_kw: {時の先頭epoch: 実際の平均kW}。

    発電の見込み kW = パネル容量 × 日射量(W/m²)/1000 × k。k は過去 2 日の実績と日射量から合わせる（0.4〜1.6、傾いたパネルは水平の日射量より多く受けるので 1 を超えることがある。なければ 0.75）。
    """
    now = now or dt.datetime.now(JST)
    h = data.get("hourly") or {}
    ts = [int(dt.datetime.fromisoformat(x).replace(tzinfo=JST).timestamp()) for x in h.get("time", [])]
    rad = h.get("shortwave_radiation") or [None] * len(ts)
    num = den = 0.0
    for t, r in zip(ts, rad):
        a = actual_kw.get(t)
        if a is not None and r and r > 80 and t < now.timestamp() - 3600:
            num += a
            den += panel_kw * r / 1000
    k = max(0.4, min(1.6, num / den)) if den > 3 else 0.75
    out = []
    for i, t in enumerate(ts):
        r = rad[i]
        est = None if r is None else round(panel_kw * r / 1000 * k, 2)
        out.append({"t": t, "rad": r, "est_kw": est, "actual_kw": actual_kw.get(t),
                    "cloud": (h.get("cloud_cover") or [None] * len(ts))[i],
                    "temp": (h.get("temperature_2m") or [None] * len(ts))[i],
                    "rain": (h.get("precipitation_probability") or [None] * len(ts))[i],
                    "code": (h.get("weather_code") or [None] * len(ts))[i]})
    return {"k": round(k, 2), "calibrated": den > 3, "panel_kw": panel_kw, "hours": out}
