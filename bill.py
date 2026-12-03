"""検針日で区切った「今月分」の電気代（四国電力の明細の形）。標準ライブラリだけ。
  bill.json: {"last": "2026-10-08", "next": "2026-11-09"}（前回・次回の検針日。過ぎたら 1 か月ずつ進める）
料金期間は「前回の検針日 0:00 〜 次回の検針日の前日 24:00」。
"""
import datetime as dt
import json
import math
import os

import tariffs as tf

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "bill.json")
JST = tf.JST
DEFAULT = {"last": "2026-10-08", "next": "2026-11-09"}


def _d(s):
    return dt.date.fromisoformat(s)


def _add_month(d, n=1):
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    last = [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return dt.date(y, m, min(d.day, last))


def load_meter(today=None):
    m = dict(DEFAULT)
    try:
        with open(PATH) as f:
            v = json.load(f)
        _d(v["last"]), _d(v["next"])
        m.update(last=v["last"], next=v["next"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    today = today or dt.datetime.now(JST).date()
    last, nxt = _d(m["last"]), _d(m["next"])
    changed = False
    while today >= nxt:   # 検針日を過ぎたら次の期間へ（日付は同じ日で仮に置く。設定で直せる）
        last, nxt = nxt, _add_month(nxt)
        changed = True
    if changed:
        save_meter({"last": last.isoformat(), "next": nxt.isoformat()})
    return {"last": last.isoformat(), "next": nxt.isoformat()}


def save_meter(v):
    last, nxt = _d(v["last"]), _d(v["next"])
    if not (last < nxt and (nxt - last).days <= 45):
        raise ValueError("検針日の組み合わせが正しくありません")
    with open(PATH + ".tmp", "w") as f:
        json.dump({"last": last.isoformat(), "next": nxt.isoformat()}, f)
    os.replace(PATH + ".tmp", PATH)
    return {"last": last.isoformat(), "next": nxt.isoformat()}


def _items(kwh, settings, frac=1.0):
    """帯ごとの kWh → 明細。frac は期間のうち何割の基本料金か（見込みは 1）。"""
    p = tf.PLANS[settings["plan"]]
    kind = p["kind"]
    fuel, ren = float(settings.get("fuel_adj") or 0), float(settings.get("renewable") or 0)
    total = sum(kwh.values())
    items = []
    basic = tf.basic_charge(settings)
    items.append({"name": "基本料金" if "min_charge" not in p else "最低料金", "yen": basic})
    energy = 0.0
    if kind == "denka_e":
        for b, label, incl, price in (("day", "電力量料金（平日昼間）", p["incl_day_kwh"], p["day"]),
                                      ("night", "電力量料金（夜間・休日）", p["incl_night_kwh"], p["night"])):
            k = kwh.get(b, 0.0)
            y = max(0.0, k - incl) * price
            energy += y
            items.append({"name": label, "kwh": k, "yen": y, "incl": incl, "price": price})
        d = float(settings.get("denka_discount") or 0)
        if d:
            items.append({"name": "でんか割引額" if d >= 10 else "割引額", "yen": -(basic + energy) * d / 100})
    else:
        # 段階・時間帯のプランは、時間ごとの計算（tariffs.hourly_costs）の合計から調整額を引いて出す
        e = kwh.get("_energy_yen", 0.0)
        energy = e
        items.append({"name": "電力量料金", "kwh": total, "yen": e})
    items.append({"name": "燃料費調整額", "kwh": total, "yen": total * fuel, "price": fuel})
    items.append({"name": "再エネ発電促進賦課金", "kwh": total, "yen": math.floor(total * ren), "price": ren})
    s = sum(i["yen"] for i in items)
    for i in items:
        i["yen"] = round(i["yen"], 2)
        if "kwh" in i:
            i["kwh"] = round(i["kwh"], 1)
    yen = max(0, math.floor(s))
    return {"items": items, "total": yen, "tax": math.floor(yen * 10 / 110), "kwh": round(total, 1)}


def period_bill(hourly, settings, start, end, now):
    """hourly: {時の先頭epoch: [買電kWh, 売電kWh]}。start/end は date（end は次回検針日＝含まない）。"""
    p = tf.PLANS[settings["plan"]]
    kind = p["kind"]
    t0 = dt.datetime.combine(start, dt.time(), JST).timestamp()
    t1 = dt.datetime.combine(end, dt.time(), JST).timestamp()
    tn = min(now.timestamp(), t1)
    rows = sorted((h, v) for h, v in hourly.items() if t0 <= h < tn)
    kwh, sell = {}, 0.0
    for h, v in rows:
        t = dt.datetime.fromtimestamp(h, JST)
        b = tf._band(t, "denka_e") if kind == "denka_e" else "all"
        kwh[b] = kwh.get(b, 0.0) + max(0.0, v[0] or 0.0)
        sell += max(0.0, (v[1] if len(v) > 1 else 0) or 0.0)
    if kind != "denka_e":
        adj = float(settings.get("fuel_adj") or 0) + float(settings.get("renewable") or 0)
        c = tf.hourly_costs([(h, v[0]) for h, v in rows], settings)
        kwh["_energy_yen"] = sum(c.values()) - sum(max(0.0, v[0] or 0) for _, v in rows) * adj
    hours_total = (t1 - t0) / 3600
    hours_elapsed = max(0.0, (tn - t0) / 3600)
    covered = len(rows)
    first = dt.datetime.fromtimestamp(rows[0][0], JST).isoformat(timespec="minutes") if rows else None
    so_far = _items({k: v for k, v in kwh.items()}, settings)
    # 見込み: 記録がある時間の平均ペースで、期間の残り（と記録の無い時間）を埋める
    proj = None
    if covered >= 24:
        f = hours_total / covered
        proj = _items({k: v * f for k, v in kwh.items()}, settings)
    sp = tf.sell_price(settings)
    return {
        "start": start.isoformat(), "end": (end - dt.timedelta(days=1)).isoformat(), "meter_next": end.isoformat(),
        "plan": p["name"], "days_total": round(hours_total / 24), "days_elapsed": round(hours_elapsed / 24, 1),
        "hours_covered": covered, "hours_elapsed": round(hours_elapsed), "data_from": first,
        "so_far": so_far, "projected": proj,
        "sell": {"kwh": round(sell, 1), "price": sp, "yen": math.floor(sell * sp),
                 "projected_kwh": round(sell * hours_total / covered, 1) if covered >= 24 else None,
                 "projected_yen": math.floor(sell * sp * hours_total / covered) if covered >= 24 else None},
        "settings": {k: settings.get(k) for k in ("fuel_adj", "renewable", "denka_discount", "contract_kva")},
    }


def bill(hourly, settings, now=None, which="current"):
    now = now or dt.datetime.now(JST)
    m = load_meter(now.date())
    last, nxt = _d(m["last"]), _d(m["next"])
    if which == "prev":
        nxt, last = last, _add_month(last, -1)
    b = period_bill(hourly, settings, last, nxt, now)
    b["which"] = which
    b["meter"] = m
    return b
