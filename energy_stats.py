"""ログ（積算電力量の記録）から、時間ごとの買電・売電 kWh を出す。

スマートメーターの積算値は 0.1kWh 刻みなどで増えるので、隣り合う記録の差分を
「後ろ側の記録の時間帯」に入れる。Mac が寝ていて記録が 1 時間以上空いたときは、
差分を空白の時間に均等に割り振る（グラフが寝起きの 1 本に偏らないように）。
"""

HOUR = 3600


def _delta(a, b, wrap):
    if a is None or b is None:
        return 0.0
    d = b - a
    if d < 0:
        d = d + wrap if wrap else 0.0
    return d if d >= 0 else 0.0


def hourly_energy(rows, wrap_import=None, wrap_export=None, max_gap_s=3 * 86400):
    """rows: [(epoch秒, 買電積算kWh, 売電積算kWh), ...]（時刻順）

    戻り値: {時間の先頭epoch: [買電kWh, 売電kWh]}
    max_gap_s より長い空白（何日も止まっていた等）は、どこに入れてよいか分からないので捨てる。
    """
    out = {}
    prev = None
    for t, imp, exp in rows:
        if imp is None and exp is None:
            continue
        if prev is not None:
            t0, i0, e0 = prev
            gap = t - t0
            if 0 < gap <= max_gap_s:
                di = _delta(i0, imp, wrap_import)
                de = _delta(e0, exp, wrap_export)
                if di or de:
                    if gap <= HOUR:
                        h = t - t % HOUR
                        b = out.setdefault(h, [0.0, 0.0])
                        b[0] += di
                        b[1] += de
                    else:
                        # 空白の区間 (t0, t] を時間ごとに長さで按分
                        s = t0
                        while s < t:
                            h = s - s % HOUR
                            e = min(t, h + HOUR)
                            frac = (e - s) / gap
                            b = out.setdefault(h, [0.0, 0.0])
                            b[0] += di * frac
                            b[1] += de * frac
                            s = e
        prev = (t, imp if imp is not None else (prev[1] if prev else None),
                exp if exp is not None else (prev[2] if prev else None))
    for v in out.values():
        v[0] = round(v[0], 4)
        v[1] = round(v[1], 4)
    return out


def sum_range(hourly, start, end):
    """[start, end) の買電・売電 kWh の合計。"""
    imp = exp = 0.0
    for h, (i, e) in hourly.items():
        if start <= h < end:
            imp += i
            exp += e
    return round(imp, 4), round(exp, 4)
