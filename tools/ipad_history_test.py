"""iPad 画面の詳細グラフ用：log/*.csv から好きな期間・間隔で電力の推移を作る（標準ライブラリだけ）。

  power_YYYY-MM.csv     time, power_w(買電+ / 売電-), import_kwh, export_kwh
  energy_YYYY-MM.csv    time, solar_w, solar_kwh, battery_w(充電+ / 放電-), battery_soc, ...charged/discharged_kwh, home_w
  external_YYYY-MM.csv  time, external_w, external_gen_kwh, ...（蓄電池の装置から読んだ「外部機器」の発電）

記録はほぼ 1 分ごと。step 秒ごとの平均にまとめて返す。
"""
import csv
import datetime as dt
import os

JST = dt.timezone(dt.timedelta(hours=9))

SPANS = {  # 名前: (期間秒, 間隔秒)
    "1h": (3600, 60),
    "6h": (6 * 3600, 300),
    "24h": (86400, 600),
    "3d": (3 * 86400, 1800),
    "7d": (7 * 86400, 3600),
    "30d": (30 * 86400, 6 * 3600),
}


def _months(start, end):
    d = dt.datetime.fromtimestamp(start, JST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = dt.datetime.fromtimestamp(end, JST)
    while d <= last:
        yield d.strftime("%Y-%m")
        d = (d + dt.timedelta(days=32)).replace(day=1)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _rows(log_dir, kind, start, end):
    for ym in _months(start, end):
        path = os.path.join(log_dir, "%s_%s.csv" % (kind, ym))
        try:
            f = open(path, newline="")
        except OSError:
            continue
        with f:
            for r in csv.DictReader(f):
                try:
                    t = dt.datetime.fromisoformat(r["time"]).timestamp()
                except (KeyError, ValueError, TypeError):
                    continue
                if start <= t < end:
                    yield t, r


class _Counter:
    """積算値の最初と最後（範囲内で使った量 = 最後 - 最初）。"""

    def __init__(self):
        self.first = self.last = None

    def add(self, v):
        if v is None:
            return
        if self.first is None:
            self.first = v
        self.last = v

    def delta(self):
        if self.first is None or self.last is None:
            return None
        return round(max(0.0, self.last - self.first), 3)


def history(log_dir, span="24h", now=None):
    span_s, step = SPANS.get(span, SPANS["24h"])
    end = int(now if now is not None else dt.datetime.now(JST).timestamp())
    end = end - end % 60 + 60
    start = end - span_s
    start -= start % step
    n = (end - start + step - 1) // step
    keys = ("grid", "solar", "ext", "batt", "soc")
    acc = {k: [[0.0, 0] for _ in range(n)] for k in keys}

    def put(k, t, v):
        if v is None:
            return
        i = int((t - start) // step)
        if 0 <= i < n:
            a = acc[k][i]
            a[0] += v
            a[1] += 1

    c = {k: _Counter() for k in ("imp", "exp", "gen", "ext", "chg", "dis")}
    for t, r in _rows(log_dir, "power", start, end):
        put("grid", t, _f(r.get("power_w")))
        c["imp"].add(_f(r.get("import_kwh")))
        c["exp"].add(_f(r.get("export_kwh")))
    for t, r in _rows(log_dir, "energy", start, end):
        put("solar", t, _f(r.get("solar_w")))
        put("batt", t, _f(r.get("battery_w")))
        put("soc", t, _f(r.get("battery_soc")))
        c["gen"].add(_f(r.get("solar_kwh")))
        c["chg"].add(_f(r.get("battery_charged_kwh")))
        c["dis"].add(_f(r.get("battery_discharged_kwh")))
    for t, r in _rows(log_dir, "external", start, end):
        put("ext", t, _f(r.get("external_w")))
        c["ext"].add(_f(r.get("external_gen_kwh")))

    def avg(k, nd=0):
        return [None if a[1] == 0 else round(a[0] / a[1], nd) for a in acc[k]]

    solar = avg("solar")
    ext = avg("ext")
    # 発電は Remo が見ている太陽光 + 蓄電池の装置だけが見ている「外部機器」
    solar = [None if s is None and e is None else (s or 0) + max(0, e or 0) for s, e in zip(solar, ext)]
    imp, exp_, gen, ext_k = c["imp"].delta(), c["exp"].delta(), c["gen"].delta(), c["ext"].delta()
    chg, dis = c["chg"].delta(), c["dis"].delta()
    gen_all = None if gen is None and ext_k is None else round((gen or 0) + (ext_k or 0), 3)
    use = None
    if imp is not None and exp_ is not None:
        use = round(max(0.0, imp - exp_ + (gen_all or 0) - (chg or 0) + (dis or 0)), 3)
    return {
        "span": span, "start": start, "end": end, "step": step,
        "t": [start + i * step for i in range(n)],
        "grid": avg("grid"), "solar": solar, "batt": avg("batt"), "soc": avg("soc", 1),
        "totals": {"import_kwh": imp, "export_kwh": exp_, "gen_kwh": gen_all,
                   "charge_kwh": chg, "discharge_kwh": dis, "use_kwh": use},
        "log_started": None,
    }
