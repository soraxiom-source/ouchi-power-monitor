"""今後 24 時間の予想（発電・使用・蓄電池・買電・売電）。標準ライブラリだけ。

  発電: pages_api.forecast_hourly の見込み kW（天気予報の日射量 × 実績で合わせた係数）
  使用: 過去 7 日の同じ時刻の平均（買電 + 発電 − 売電 − 充電 + 放電）
  蓄電池: 余った分で充電（満杯までは売らない）、足りない分は放電（停電用の残量で止まる）として順に計算する。
         夜中に電力会社から充電する動きは入れていないので、朝の残量は少なめに出る。
"""
import datetime as dt

JST = dt.timezone(dt.timedelta(hours=9))
FLOOR_PCT = 20       # 停電用に残す残量（いつも 19〜20% で放電が止まっている）
EFF = 0.95           # 充電のロス


def usage_profile(hourly, hourly_x, now, days=7):
    """{時(0-23): 平均 kWh}。記録が無い時は全体の平均。"""
    t0 = now.timestamp() - days * 86400
    acc = {}
    for h, (i, e) in hourly.items():
        if h < t0 or h >= now.timestamp() - 3600:
            continue
        g, c, d = (hourly_x.get(h) or [0.0, 0.0, 0.0])[:3]
        u = max(0.0, (i or 0) + (g or 0) - (e or 0) - (c or 0) + (d or 0))
        a = acc.setdefault(dt.datetime.fromtimestamp(h, JST).hour, [0.0, 0])
        a[0] += u
        a[1] += 1
    prof = {k: a[0] / a[1] for k, a in acc.items() if a[1]}
    mean = sum(prof.values()) / len(prof) if prof else 0.8
    return {h: prof.get(h, mean) for h in range(24)}


def predict(solar_hours, profile, battery, sell_price, now=None, hours=24):
    """solar_hours: [{"t": 時の先頭epoch, "est_kw": kW}]。battery: {"soc", "capacity_wh", "charge_max_w", "discharge_max_w"}。"""
    now = now or dt.datetime.now(JST)
    sol = {x["t"]: x.get("est_kw") or 0.0 for x in solar_hours if x.get("est_kw") is not None}
    b = battery or {}
    cap = (b.get("capacity_wh") or 0) / 1000
    has_b = cap > 0 and b.get("soc") is not None
    floor = min(FLOOR_PCT, b.get("soc") or FLOOR_PCT) / 100 * cap
    e = (b.get("soc") or 0) / 100 * cap
    cmax = (b.get("charge_max_w") or 5000) / 1000
    dmax = (b.get("discharge_max_w") or 5000) / 1000
    h0 = int(now.timestamp()) // 3600 * 3600
    rows = []
    tot = {"gen": 0.0, "use": 0.0, "buy": 0.0, "sell": 0.0, "chg": 0.0, "dis": 0.0}
    missing = 0
    for k in range(hours + 1):
        h = h0 + k * 3600
        # 今の時間は残りの分だけ、最後の時間は今の分だけ数えて、ちょうど 24 時間にする
        f = 1.0
        if k == 0:
            f = (h + 3600 - now.timestamp()) / 3600
        elif k == hours:
            f = (now.timestamp() - h0) / 3600
        if f <= 0:
            continue
        if h not in sol:
            missing += 1
        g = sol.get(h, 0.0) * f
        u = profile[dt.datetime.fromtimestamp(h, JST).hour] * f
        net = g - u
        c = d = buy = sell = 0.0
        if net >= 0:
            if has_b:
                c = min(net, cmax * f, max(0.0, (cap - e) / EFF))
                e += c * EFF
            sell = net - c
        else:
            if has_b:
                d = min(-net, dmax * f, max(0.0, e - floor))
                e -= d
            buy = -net - d
        for key, v in (("gen", g), ("use", u), ("buy", buy), ("sell", sell), ("chg", c), ("dis", d)):
            tot[key] += v
        rows.append({"t": h, "gen": round(g, 2), "use": round(u, 2), "buy": round(buy, 2), "sell": round(sell, 2),
                     "soc": round(e / cap * 100) if has_b else None})
    out = {k: round(v, 1) for k, v in tot.items()}
    out["sell_yen"] = round(tot["sell"] * sell_price) if sell_price is not None else None
    out["end"] = int(now.timestamp()) + hours * 3600
    out["rows"] = rows
    out["solar_missing_hours"] = missing
    if has_b:
        socs = [r["soc"] for r in rows]
        top = max(range(len(rows)), key=lambda i: socs[i])
        out["battery"] = {"now": b.get("soc"), "max": socs[top], "max_at": rows[top]["t"], "end": socs[-1],
                          "floor": round(floor / cap * 100)}
        # 停電用の残量まで下がる時刻（今がすでに下限なら None）
        low = next((r["t"] for r in rows[1:] if r["soc"] <= round(floor / cap * 100)), None)
        out["battery"]["floor_at"] = low if (b.get("soc") or 0) > out["battery"]["floor"] else None
        full = next((r["t"] for r in rows if r["soc"] >= 99), None)
        out["battery"]["full_at"] = full
    # 買電・売電が多い時間帯（文字の説明用）
    out["buy_hours"] = [r["t"] for r in rows if r["buy"] >= 0.3]
    out["sell_hours"] = [r["t"] for r in rows if r["sell"] >= 0.3]
    return out
