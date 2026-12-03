"""期間を選んだ売電・買電の合計と積み上げ（/range 画面用。標準ライブラリだけ）。

  st.hourly {時の先頭epoch: [買電kWh, 売電kWh]} から、start〜end（両日を含む）を集計する。
  3 日以内は 1 時間ごと、それより長いと 1 日ごとに区切って積み上げる。
"""
import datetime as dt
import math

import tariffs as tf

JST = tf.JST


def report(hourly, settings, kind, start, end, now=None, bill_mod=None):
    """kind: "buy" | "sell"。start/end は date（end も含む）。"""
    now = now or dt.datetime.now(JST)
    if end < start:
        start, end = end, start
    if (end - start).days > 400:
        raise ValueError("期間が長すぎます（400 日まで）")
    t0 = int(dt.datetime.combine(start, dt.time(), JST).timestamp())
    t1 = int(dt.datetime.combine(end + dt.timedelta(days=1), dt.time(), JST).timestamp())
    idx = 0 if kind == "buy" else 1
    rows = sorted((h, v) for h, v in hourly.items() if t0 <= h < t1)
    hourly_step = (end - start).days < 3
    step = 3600 if hourly_step else 86400
    # 区切りの先頭（日ごとは JST の 0 時。夏時間が無いので 86400 ずつで良い）
    edges = list(range(t0, t1, step))
    vals = [0.0] * len(edges)
    for h, v in rows:
        vals[(h - t0) // step] += max(0.0, v[idx] or 0.0)
    tn = min(int(now.timestamp()), t1)
    first = min(hourly) if hourly else None
    # 未来の区切りは null（グラフを今で止める）
    pts, acc = [], 0.0
    for e, v in zip(edges, vals):
        if e >= tn or (first is not None and e + step <= first):   # 未来・記録より前は null
            pts.append([e, None, None])
            continue
        acc += v
        pts.append([e, round(v, 2), round(acc, 2)])
    total = sum(vals)
    out = {
        "kind": kind, "start": start.isoformat(), "end": end.isoformat(),
        "step": "hour" if hourly_step else "day", "points": pts,
        "kwh": round(total, 2),
        "hours_covered": len(rows), "hours_elapsed": max(0, (tn - t0) // 3600),
        "data_from": dt.datetime.fromtimestamp(first, JST).isoformat(timespec="minutes") if first else None,
        "partial_before": first is not None and first > t0,
        "running": t1 > now.timestamp(),
    }
    if kind == "sell":
        sp = tf.sell_price(settings)
        out.update(price=sp, yen=math.floor(total * sp))
    else:
        # 電力量料金＋燃料費調整＋賦課金（基本料金は除く）。でんかeの「基本料金に含まれる量」は月ごとに数える
        costs = tf.hourly_costs([(h, v[0]) for h, v in rows], settings)
        out.update(yen=math.floor(sum(costs.values())), basic_month=round(tf.monthly_basic(settings)))
        if bill_mod and rows:
            # 期間を 1 回の請求（検針期間）とみなした明細。検針期間で選んだときの目安
            b = bill_mod.period_bill(hourly, settings, start, end + dt.timedelta(days=1), now)
            out["bill"] = {"total": b["so_far"]["total"], "items": b["so_far"]["items"], "plan": b["plan"]}
    return out
