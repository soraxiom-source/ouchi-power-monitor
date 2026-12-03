"""エアコンの記録（log/aircon_YYYY-MM.csv）と、詳細画面用の集計（標準ライブラリだけ）。

  time, ip, on, mode, set_c, room_c, out_c, power_w, total_kwh
mac_monitor.read_aircons() が 1 分ごとに append() する。
"""
import csv
import datetime as dt
import os

JST = dt.timezone(dt.timedelta(hours=9))
FIELDS = ["time", "ip", "on", "mode", "set_c", "room_c", "out_c", "power_w", "total_kwh"]
SPANS = {"6h": (6 * 3600, 300), "24h": (86400, 900), "3d": (3 * 86400, 3600), "7d": (7 * 86400, 3 * 3600)}


def append(log_dir, now, v):
    if v.get("error"):
        return
    path = os.path.join(log_dir, "aircon_%s.csv" % now.strftime("%Y-%m"))
    new = not os.path.exists(path)
    with open(path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(FIELDS)
        w.writerow([now.isoformat(timespec="seconds"), v.get("ip"), "" if v.get("on") is None else int(bool(v.get("on"))),
                    v.get("mode") or "", v.get("set_c"), v.get("room_c"), v.get("out_c"), v.get("power_w"), v.get("total_kwh")])


def _f(s):
    try:
        return float(s) if s not in (None, "", "None") else None
    except ValueError:
        return None


def _rows(log_dir, start, end, ip=None):
    d = dt.datetime.fromtimestamp(start, JST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last = dt.datetime.fromtimestamp(end, JST)
    while d <= last:
        path = os.path.join(log_dir, "aircon_%s.csv" % d.strftime("%Y-%m"))
        try:
            with open(path, newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        t = dt.datetime.fromisoformat(r["time"]).timestamp()
                    except (KeyError, ValueError, TypeError):
                        continue
                    if start <= t < end and (ip is None or r.get("ip") == ip):
                        yield t, r
        except OSError:
            pass
        d = (d + dt.timedelta(days=32)).replace(day=1)


def history(log_dir, span="24h", now=None, ip=None, days=14):
    span_s, step = SPANS.get(span, SPANS["24h"])
    end = int(now if now is not None else dt.datetime.now(JST).timestamp())
    end = end - end % 60 + 60
    start = end - span_s
    start -= start % step
    n = (end - start + step - 1) // step
    acc = {k: [[0.0, 0] for _ in range(n)] for k in ("power", "room", "out", "set", "on")}
    modes = [None] * n
    for t, r in _rows(log_dir, start, end, ip):
        i = int((t - start) // step)
        if not 0 <= i < n:
            continue
        for k, col in (("power", "power_w"), ("room", "room_c"), ("out", "out_c"), ("set", "set_c"), ("on", "on")):
            v = _f(r.get(col))
            if v is not None:
                acc[k][i][0] += v
                acc[k][i][1] += 1
        if r.get("mode"):
            modes[i] = r["mode"]

    def avg(k, nd=1):
        return [None if a[1] == 0 else round(a[0] / a[1], nd) for a in acc[k]]

    # 日ごとの使用量（その日の最初と最後の積算の差。翌日の最初の値があればそこまで）
    today = dt.datetime.fromtimestamp(end, JST).replace(hour=0, minute=0, second=0, microsecond=0)
    d0 = today - dt.timedelta(days=days - 1)
    first, lastv, t0 = {}, {}, {}
    for t, r in _rows(log_dir, int(d0.timestamp()), int((today + dt.timedelta(days=1)).timestamp()) + 600, ip):
        k = _f(r.get("total_kwh"))
        if k is None:
            continue
        day = dt.datetime.fromtimestamp(t, JST).date().isoformat()
        first.setdefault(day, k)
        t0.setdefault(day, t)
        lastv[day] = k
    daily = []
    for i in range(days):
        day = (d0 + dt.timedelta(days=i)).date()
        key = day.isoformat()
        nxt = (day + dt.timedelta(days=1)).isoformat()
        if key in first:
            e = first.get(nxt, lastv[key])
            # 記録がその日の途中から（0:15 より後）なら途中までの量
            ds = dt.datetime.combine(day, dt.time(), JST).timestamp()
            daily.append({"date": key, "kwh": round(max(0.0, e - first[key]), 2), "partial": t0[key] - ds > 900 or nxt not in first})
        else:
            daily.append({"date": key, "kwh": None})
    return {"span": span, "start": start, "end": end, "step": step, "t": [start + i * step for i in range(n)],
            "power": avg("power", 0), "room": avg("room"), "out": avg("out"), "set": avg("set"),
            "on": avg("on", 2), "mode": modes, "daily": daily}
