"""家電を電気の波形で見分ける（/appliances 画面用。標準ライブラリだけ）。

  家で使っている W（log/fast_YYYY-MM-DD.csv の約 10 秒ごと。無い時間は log/energy_*.csv の約 1 分ごと）から
  エアコン（log/aircon_*.csv の実測）を引き、残りの「急に増えて、しばらくして同じくらい減る」段差を 1 回の動きとして拾う。
  画面の一覧で「これは何の家電か」を教えると appliances_tags.json に残り、似た動き（消費 W・長さ・時刻・動き方）に
  同じ名前を付ける（近いものから多数決）。教えていない・似たものが無いときは、よくある家電からの推測を出す。
"""
import bisect
import csv
import datetime as dt
import json
import math
import os

JST = dt.timezone(dt.timedelta(hours=9))
STEP_W = 350            # これより小さい段差は無視
MAX_ON_S = 6 * 3600     # これより長く続くものは 1 回の動きとみなさない
GAP_S = 300             # 記録がこれ以上あいたら段差を探さない
DUR = [(0, 5, "5分未満"), (5, 20, "5〜20分"), (20, 60, "20〜60分"), (60, 180, "1〜3時間"), (180, 9999, "3時間以上")]


def _f(s):
    try:
        return float(s) if s not in (None, "", "None") else None
    except ValueError:
        return None


def _months(t0, t1):
    d = dt.datetime.fromtimestamp(t0, JST).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    while d.timestamp() < t1:
        yield d.strftime("%Y-%m")
        d = (d + dt.timedelta(days=32)).replace(day=1)


def _read(log_dir, prefix, t0, t1):
    for m in _months(t0, t1):
        try:
            with open(os.path.join(log_dir, "%s_%s.csv" % (prefix, m)), newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        t = dt.datetime.fromisoformat(r["time"]).timestamp()
                    except (KeyError, ValueError, TypeError):
                        continue
                    if t0 <= t < t1:
                        yield t, r
        except OSError:
            pass


def _read_fast(log_dir, t0, t1):
    d = dt.datetime.fromtimestamp(t0, JST).date()
    while dt.datetime.combine(d, dt.time(), JST).timestamp() < t1:
        try:
            with open(os.path.join(log_dir, "fast_%s.csv" % d.isoformat()), newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        t = dt.datetime.fromisoformat(r["time"]).timestamp()
                    except (KeyError, ValueError, TypeError):
                        continue
                    w = _f(r.get("home_w"))
                    if t0 <= t < t1 and w is not None:
                        yield t, w
        except OSError:
            pass
        d += dt.timedelta(days=1)


def load_series(log_dir, t0, t1):
    """[(t, 家のW, エアコンのW)]。細かい記録（約 10 秒）がある時間はそれを、無い時間は 1 分ごとの記録を使う。
    エアコンは各台の直前の値の合計（記録が 3 分より古ければ 0）。"""
    fast = sorted(_read_fast(log_dir, t0, t1))
    ft = [t for t, _ in fast]
    home = list(fast)
    for t, r in _read(log_dir, "energy", t0, t1):
        w = _f(r.get("home_w"))
        if w is None:
            continue
        k = bisect.bisect_left(ft, t)
        near = (k < len(ft) and ft[k] - t < 90) or (k > 0 and t - ft[k - 1] < 90)
        if not near:
            home.append((t, w))
    home.sort()
    ac = sorted((t, r.get("ip"), _f(r.get("power_w")) or 0.0) for t, r in _read(log_dir, "aircon", t0 - 600, t1))
    last, out, j = {}, [], 0
    for t, w in home:
        while j < len(ac) and ac[j][0] <= t:
            last[ac[j][1]] = (ac[j][0], ac[j][2])
            j += 1
        a = sum(p for tt, p in last.values() if t - tt < 180)
        out.append((t, w, a))
    return out


def _med(v):
    s = sorted(v)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


def find_events(series, with_open=False):
    """エアコンを引いた残りから、増えた段差と減った段差を組にして 1 回の動きにする。
    段差の前後は 40 秒ぶん（記録 2 つ以上）の中央値で比べるので、細かい記録なら 1 分ほどの動きも拾える。"""
    ts = [x[0] for x in series]
    r = [max(0.0, x[1] - x[2]) for x in series]
    n = len(r)
    events = []

    def win(i, back):
        k = i - 1 if back else i
        out = []
        while 0 <= k < n and len(out) < 6 and (len(out) < 2 or abs(ts[k] - ts[i]) <= 40):
            out.append(r[k])
            k += -1 if back else 1
        return out

    steps = []
    for i in range(2, n - 1):
        if ts[i] - ts[i - 1] > GAP_S or ts[i + 1] - ts[i] > GAP_S:
            continue
        pre, post = win(i, True), win(i, False)
        if len(pre) < 2 or len(post) < 2:
            continue
        steps.append((i, _med(post) - _med(pre)))
    # 同じ段差が続けて何回か出るので、30 秒（記録 2 つ）以内では一番大きいものだけ残す
    cand = []
    for k, (i, d) in enumerate(steps):
        if abs(d) < STEP_W:
            continue
        nb = [s2 for s2 in steps[max(0, k - 6):k + 7] if (s2[1] > 0) == (d > 0) and (abs(ts[s2[0]] - ts[i]) <= 30 or abs(s2[0] - i) <= 2)]
        if abs(d) < max(abs(s2[1]) for s2 in nb):
            continue
        if cand and (cand[-1][1] > 0) == (d > 0) and (ts[i] - ts[cand[-1][0]] <= 30 or i - cand[-1][0] <= 2):
            continue
        cand.append((i, d))
    # 段差の位置を、となりの記録との差が一番大きい所に合わせる（前後の中央値だと 1 つずれることがある）
    fixed = []
    for i, d in cand:
        best = max(range(max(1, i - 2), min(n, i + 3)), key=lambda k: (r[k] - r[k - 1]) * (1 if d > 0 else -1))
        fixed.append((best, d))
    cand = fixed
    rises = [c for c in cand if c[1] > 0]
    falls = [c for c in cand if c[1] < 0]
    used = set()
    paired = set()
    for i, d in rises:
        for k, (j, e) in enumerate(falls):
            if k in used or j <= i:
                continue
            if ts[j] - ts[i] > MAX_ON_S:
                break
            if not (0.55 * d <= -e <= 2.0 * d):   # 減りが大きいのは、ほかの家電（加湿器など）が同時に切れたとき
                continue
            base = (_med(r[max(0, i - 4):i]) + _med(r[j:j + 4])) / 2
            on = r[i:j]
            p = sum(on) / len(on) - base
            low = sorted(on)[len(on) // 10]
            # 途中で一度ほぼ元に戻っていたら別の動き（次の減りを探す）
            if p < 0.5 * d or low < base + 0.3 * d:
                continue
            used.add(k)
            dur = ts[j] - ts[i]
            events.append({"start": int(ts[i]), "end": int(ts[j]), "min": round(dur / 60, 1), "power_w": round(p),
                           "kwh": round(p * dur / 3.6e6, 3)})
            paired.add(i)
            break
    if not with_open:
        return events
    # まだ減っていない増え（いま動いているもの）: 増えたあと、ずっと増えた分の半分以上が残っている
    opened = []
    for i, d in rises:
        if i in paired or ts[-1] - ts[i] > MAX_ON_S or n - i < 2:
            continue
        pre = _med(r[max(0, i - 4):i])
        on = r[i:]
        if sorted(on)[len(on) // 10] >= pre + 0.5 * d:
            dur = ts[-1] - ts[i]
            opened.append({"start": int(ts[i]), "end": int(ts[-1]), "min": round(dur / 60, 1), "power_w": round(d),
                           "kwh": round(d * dur / 3.6e6, 3), "open": True})
    return events, opened


def merge_overlaps(events):
    """段差の組み合わせ方で同じ動きが重なって 2 回拾われることがあるので、半分以上重なって W が近いものは 1 つにする。"""
    out = []
    for e in sorted(events, key=lambda e: e["start"]):
        for o in out:
            ov = min(o["end"], e["end"]) - max(o["start"], e["start"])
            short = min(o["end"] - o["start"], e["end"] - e["start"])
            if short > 0 and ov > short / 2 and 0.7 <= e["power_w"] / max(o["power_w"], 1) <= 1.43:
                a, b = o["end"] - o["start"], e["end"] - e["start"]
                o["power_w"] = round((o["power_w"] * a + e["power_w"] * b) / (a + b))
                o["start"], o["end"] = min(o["start"], e["start"]), max(o["end"], e["end"])
                o["min"] = round((o["end"] - o["start"]) / 60, 1)
                o["kwh"] = round(o["power_w"] * (o["end"] - o["start"]) / 3.6e6, 3)
                break
        else:
            out.append(dict(e))
    return out


def merge_bursts(events):
    """食洗機: 1kW 前後のヒーターが 5〜30 分ずつ、2〜5 回、合わせて 3 時間以内に入る（洗い・すすぎ・乾燥）のを 1 回にまとめる。"""
    evs = sorted(events, key=lambda e: e["start"])
    hot = [i for i, e in enumerate(evs) if 800 <= e["power_w"] <= 1700 and 3 <= e["min"] <= 30]
    used, out = set(), []
    for a in hot:
        if a in used:
            continue
        chain = [a]
        for b in hot:
            if b <= chain[-1] or b in used:
                continue
            if evs[b]["start"] - evs[chain[-1]]["end"] > 45 * 60 or evs[b]["end"] - evs[a]["start"] > 3 * 3600:
                break
            chain.append(b)
        if 2 <= len(chain) <= 5:
            used.update(chain)
            out.append({"start": evs[chain[0]]["start"], "end": evs[chain[-1]]["end"],
                        "min": round((evs[chain[-1]]["end"] - evs[chain[0]]["start"]) / 60),
                        "power_w": round(_med([evs[k]["power_w"] for k in chain])),
                        "kwh": round(sum(evs[k]["kwh"] for k in chain), 3), "burst": len(chain),
                        "on_min": sum(evs[k]["min"] for k in chain)})
    return out + [e for i, e in enumerate(evs) if i not in used]


def merge_cycles(events, gap_s=20 * 60, min_n=4):
    """同じくらいの W で数分おきに入り切りを繰り返すもの（サーモで動くヒーター・こたつなど）を 1 回の使用にまとめる。"""
    evs = sorted(events, key=lambda e: e["start"])
    out, used = [], set()
    for i, e in enumerate(evs):
        if i in used:
            continue
        chain = [i]
        for j in range(i + 1, len(evs)):
            if j in used:
                continue
            last = evs[chain[-1]]
            if evs[j]["start"] - last["end"] > gap_s:
                if evs[j]["start"] - last["start"] > gap_s * 3:
                    break
                continue
            pm = _med([evs[k]["power_w"] for k in chain])
            if 0.7 * pm <= evs[j]["power_w"] <= 1.3 * pm and evs[j]["min"] <= 30 and not evs[j].get("burst"):
                chain.append(j)
        if len(chain) >= min_n and all(evs[k]["min"] <= 30 and not evs[k].get("burst") for k in chain):
            used.update(chain)
            on = sum(evs[k]["min"] for k in chain)
            out.append({"start": evs[chain[0]]["start"], "end": evs[chain[-1]]["end"],
                        "min": round((evs[chain[-1]]["end"] - evs[chain[0]]["start"]) / 60),
                        "power_w": round(_med([evs[k]["power_w"] for k in chain])),
                        "kwh": round(sum(evs[k]["kwh"] for k in chain), 3), "cycle": len(chain), "on_min": on})
    out += [e for i, e in enumerate(evs) if i not in used]
    out.sort(key=lambda e: e["start"])
    return out


def find_plateaus(series, events, base_w, min_w=600, min_s=45 * 60):
    """段々に増えて段差では拾えない、長く続く大きな消費（昼のエコキュートの沸き上げなど）。
    15 分の最小値（入り切りする家電の「切」のときの値）が「いつもの分」より min_w 以上多い時間が min_s 以上続き、
    入り切りではない拾った動きと半分以上重ならないもの。"""
    ts = [x[0] for x in series]
    r = [max(0.0, x[1] - x[2]) for x in series]
    out, cur = [], None
    for i, t in enumerate(ts):
        win = [r[k] for k in range(i, len(ts)) if ts[k] - t < 900]
        m = min(win) - base_w if len(win) >= 5 else 0
        gap = i + 1 < len(ts) and ts[i + 1] - t > GAP_S
        if m >= min_w and not gap:
            if cur is None:
                cur = [i, i, []]
            cur[1] = i
            cur[2].append(m)
        elif cur is not None:
            out.append(cur)
            cur = None
    if cur is not None:
        out.append(cur)
    res = []
    for a, b, ms in out:
        st, en = ts[a], ts[b] + 900
        if en - st < min_s:
            continue
        ov = sum(max(0, min(en, e["end"]) - max(st, e["start"])) for e in events if not e.get("cycle"))
        if ov > (en - st) / 2:
            continue
        p = sum(ms) / len(ms)
        res.append({"start": int(st), "end": int(en), "min": round((en - st) / 60), "power_w": round(p),
                    "kwh": round(p * (en - st) / 3.6e6, 3), "plateau": True})
    return res


def _band(t):
    """昼（8〜17時に始まった）か、夜か。昼と夜で動く家電が違うので分けてまとめる。"""
    return "d" if 8 <= dt.datetime.fromtimestamp(t, JST).hour < 17 else "n"


def group_of(ev):
    pi = round(math.log(max(ev["power_w"], 100) / 100) / math.log(1.3))
    pw = round(100 * 1.3 ** pi, -1)
    b = _band(ev["start"])
    if ev.get("cycle"):
        return "c%d-%s" % (pi, b), pw, "入り切りをくり返す（%s）" % ("昼" if b == "d" else "夜")
    if ev.get("burst"):
        return "w%d" % pi, pw, "ヒーターが何回か入る"
    dj = next(k for k, (a, b2, _) in enumerate(DUR) if a <= ev["min"] < b2)
    if dj >= 2:   # 20 分以上続くものは昼と夜で分ける
        return "p%d-d%d-%s" % (pi, dj, b), pw, DUR[dj][2] + ("・昼" if b == "d" else "・夜")
    return "p%d-d%d" % (pi, dj), pw, DUR[dj][2]


HOME_DAYS = set()   # 平日でも誰かが休みで家にいる日（カレンダーで付ける。home_days.json）


def load_home_days(path):
    global HOME_DAYS
    try:
        with open(path) as f:
            v = json.load(f)
        HOME_DAYS = {str(x) for x in v} if isinstance(v, list) else set()
    except (OSError, ValueError):
        HOME_DAYS = set()
    return sorted(HOME_DAYS)


def toggle_home_day(path, day, on):
    days = set(load_home_days(path))
    d = dt.date.fromisoformat(day).isoformat()
    (days.add if on else days.discard)(d)
    with open(path + ".tmp", "w") as f:
        json.dump(sorted(days), f)
    os.replace(path + ".tmp", path)
    return load_home_days(path)


def _holiday(d):
    """土日・祝日、またはカレンダーで「誰かが休み」と付けた日。"""
    if d.isoformat() in HOME_DAYS:
        return True
    try:
        import tariffs
        return d.weekday() >= 5 or tariffs.is_holiday(d)
    except Exception:
        return d.weekday() >= 5


def guess(power, minutes, t, kind=""):
    """消費 W・続いた分・始まった時刻 t（JST の datetime）からの推測。この家の測れていない家電と暮らし方に合わせてある:
      ・2〜7 時は寝ていて、動くのは 2 階（寝室）のエアコン・1 階のエアコン（実測で引いてある）・加湿器・空気清浄機だけ
      ・平日は 8 時すぎに誰もいなくなり（18 時前後に帰宅）、昼は 1 階のエアコン・空気清浄機・スチーム式加湿器（水が無くなると止まる）だけ
      ・エコキュートは毎朝 7 時ごろと、昼 10〜14 時（太陽光・天気連動）に沸かす
      ・21 時すぎに風呂 → ドライヤー（3 人分）→ 洗濯 → 乾燥 → 食洗機 → 2 階で寝るときに寝室のエアコン"""
    hour = t.hour
    sleep = 2 <= hour < 7
    away = 9 <= hour < 18 and not _holiday(t.date())   # 平日は 8 時すぎに出て 18 時前後に帰ってくる
    day = 8 <= hour < 17
    evening = hour >= 19 or hour < 2
    # エコキュート（日立 BHP-F46WU、おまかせ節約・太陽光発電利用は天気連動で 10:00〜14:00）。アプリの沸き上げ時間は
    # 1 日 2.4〜2.7 時間、うち 17〜9 時が 1.6〜1.9 時間（毎朝 7 時ごろ）・9〜17 時が 0.7 時間ほど（晴れの日は昼に多く沸かす）
    if kind not in ("c", "w") and minutes >= 45 and power >= 700 and 4 <= hour < 9:
        return "エコキュート（朝の沸き上げ）？"
    if kind not in ("c", "w") and 20 <= minutes <= 240 and power >= 700 and 10 <= hour < 14:
        return "エコキュート（昼の沸き上げ）？"
    is_humid = 350 <= power <= 650 and (kind == "c" or 3 <= minutes <= 8)
    if sleep:
        # 寝ている間: 加湿器か寝室のエアコンのどちらか
        return "スチーム式加湿器？" if is_humid else "寝室のエアコン？"
    if away:
        # 留守の間: 加湿器かエコキュート。ほかは何かの自動運転
        if is_humid:
            return "スチーム式加湿器？"
        return "エコキュート？" if power >= 700 and minutes >= 15 else "留守中の自動の動き（加湿器・エコキュート？）"
    if kind == "c":
        if power < 250:
            return "冷蔵庫など入り切りする家電？"
        if is_humid:
            return "スチーム式加湿器？"
        return "寝室のエアコン？" if evening else "入り切りする家電？"
    if kind == "w":
        return "食洗機？"
    if minutes > 90 and power >= 700 and day:
        return "昼に長く使う家電（休みの日の洗濯・乾燥など）？"
    if minutes >= 45 and power >= 500 and evening:
        return "洗濯乾燥機（乾燥）？"
    if minutes >= 45:
        return "寝室のエアコン？" if evening else "長く使う家電？"
    if 21 <= hour < 24 and 2 <= minutes <= 20 and 600 <= power <= 1400:
        return "ドライヤー？"
    if is_humid:
        return "スチーム式加湿器？"
    if minutes >= 15 and power >= 900 and evening:
        return "洗濯機（お湯を温める）・食洗機？"
    if power >= 1800:
        return "IH・オーブン？"
    if minutes < 6 and power >= 900:
        return "電気ケトル・電子レンジ？"
    if minutes < 20 and power >= 600:
        return "ドライヤー・電子レンジ？"
    if minutes < 60 and power >= 600:
        return "炊飯器・掃除機？"
    return "小さめの家電？"


# ---------------------------------------------------------------- 教えた名前と、そこからの学習
NOISE = "家電ではない"   # 教えると一覧・集計から外す


def _kind(e):
    return "c" if e.get("cycle") else "w" if e.get("burst") else "l" if e.get("plateau") else "s"


def _feat(e):
    h = dt.datetime.fromtimestamp(e["start"], JST)
    return {"power_w": e["power_w"], "min": e["min"], "hour": round(h.hour + h.minute / 60, 2), "kind": _kind(e)}


def load_tags(path):
    try:
        with open(path) as f:
            v = json.load(f)
        return [t for t in v if isinstance(t, dict) and t.get("name")] if isinstance(v, list) else []
    except (OSError, ValueError):
        return []


def save_tag(path, ev, name):
    """ev: 一覧の動き（start, end, power_w, min, kind）。同じ動き（始まりが 3 分以内で W が近い）の前の答えは置きかえる。"""
    tags = load_tags(path)
    st = int(ev["start"])
    pw = float(ev["power_w"])
    tags = [t for t in tags if not (abs(t["start"] - st) <= 180 and 0.7 <= t["power_w"] / max(pw, 1) <= 1.43)]
    name = (name or "").strip()[:30]
    if name:
        h = dt.datetime.fromtimestamp(st, JST)
        tags.append({"start": st, "end": int(ev.get("end") or st), "power_w": round(pw), "min": float(ev.get("min") or 0),
                     "hour": round(h.hour + h.minute / 60, 2), "kind": str(ev.get("kind") or "s")[:1], "name": name,
                     "at": dt.datetime.now(JST).isoformat(timespec="seconds")})
    tags.sort(key=lambda t: t["start"])
    with open(path + ".tmp", "w") as f:
        json.dump(tags, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    return {"count": len(tags)}


def load_notes(path):
    try:
        with open(path) as f:
            v = json.load(f)
        return [n for n in v if isinstance(n, dict) and n.get("t") and n.get("name")] if isinstance(v, list) else []
    except (OSError, ValueError):
        return []


def add_note(path, name, t=None):
    """「いま○○を使い始めた」の記録。あとで、その時刻の少し前〜40 分後に始まった動きにその名前を付ける。"""
    notes = load_notes(path)
    notes.append({"t": int(t or dt.datetime.now(JST).timestamp()), "name": (name or "").strip()[:30]})
    notes = [n for n in notes if n["name"]][-500:]
    with open(path + ".tmp", "w") as f:
        json.dump(notes, f, ensure_ascii=False, indent=1)
    os.replace(path + ".tmp", path)
    return {"count": len(notes)}


def apply_notes(evs, notes, tags):
    """メモの時刻の 5 分前〜40 分後に始まった、まだ教えていない動きのうち一番早いもの（300W 以上）にメモの名前を付ける。"""
    for n in notes:
        cand = [e for e in evs if n["t"] - 300 <= e["start"] <= n["t"] + 2400 and e["power_w"] >= 300 and not e.get("_noted")
                and not any(abs(t["start"] - e["start"]) <= 180 and 0.7 <= t["power_w"] / max(e["power_w"], 1) <= 1.43 for t in tags)]
        if cand:
            e = min(cand, key=lambda e: e["start"])
            e["_noted"] = n["name"]


def _dist(a, b):
    dp = abs(math.log(max(a["power_w"], 50) / max(b["power_w"], 50))) / math.log(1.35)
    dm = abs(math.log((a["min"] + 1) / (b["min"] + 1))) / math.log(1.8)
    dh = abs(a["hour"] - b["hour"])
    dh = min(dh, 24 - dh) / 8
    return math.sqrt(dp * dp + dm * dm + dh * dh) + (0 if a["kind"] == b["kind"] else 1.0)


def predict(f, tags, k=3, max_d=2.0):
    """教えた動きのうち近いもの（k 個まで）で多数決。(名前, 確からしさ 0〜1) か None。"""
    near = sorted(((_dist(f, t), t["name"]) for t in tags), key=lambda x: x[0])[:k]
    near = [x for x in near if x[0] < max_d]
    if not near:
        return None
    votes = {}
    for d, n in near:
        votes[n] = votes.get(n, 0.0) + 1 / (d + 0.3)
    name = max(votes, key=votes.get)
    conf = votes[name] / sum(votes.values()) * max(0.0, 1 - min(d for d, n in near if n == name) / max_d)
    return name, round(conf, 2)


def accuracy(tags):
    """教えた動きを 1 つずつ隠して、ほかの答えから当てられるか（当たり率）。"""
    hit = tried = 0
    for i, t in enumerate(tags):
        p = predict(t, tags[:i] + tags[i + 1:])
        if p:
            tried += 1
            hit += p[0] == t["name"]
    return {"tags": len(tags), "tried": tried, "hit": hit, "rate": round(hit / tried, 2) if tried else None}


def _snip(series, e, n=60):
    """一覧に出す小さな波形（前後 5 分を含む、エアコンを引いた残り）。"""
    a, b = e["start"] - 300, e["end"] + 300
    pts = [(t, max(0.0, w - ac)) for t, w, ac in series if a <= t <= b]
    if len(pts) > n:
        step = (b - a) / n
        acc = {}
        for t, w in pts:
            k = int((t - a) // step)
            v = acc.setdefault(k, [0.0, 0])
            v[0] += w
            v[1] += 1
        pts = [(a + k * step, v[0] / v[1]) for k, v in sorted(acc.items())]
    return [[int(t), round(w)] for t, w in pts]


def _integrate(series, idx, t0, t1):
    """W の列を kWh に（次の記録までその W が続いたとみなす。5 分以上あいたら数えない）。"""
    e = 0.0
    for a, b in zip(series, series[1:]):
        if a[0] < t0 or a[0] >= t1:
            continue
        dt_s = min(b[0], t1) - a[0]
        if 0 < dt_s <= GAP_S:
            e += a[idx] * dt_s
    return e / 3.6e6


def report(log_dir, labels_path, day, days=1, price=31.0, now=None):
    now = now or dt.datetime.now(JST)
    days = max(1, min(14, int(days)))
    end_d = day
    start_d = end_d - dt.timedelta(days=days - 1)
    t0 = dt.datetime.combine(start_d, dt.time(), JST).timestamp()
    t1 = min(dt.datetime.combine(end_d + dt.timedelta(days=1), dt.time(), JST).timestamp(), now.timestamp())
    series = load_series(log_dir, t0 - 6 * 3600, t1 + 3600)
    evs = merge_cycles(merge_bursts(merge_overlaps(find_events(series))))
    tags = load_tags(labels_path)
    load_home_days(os.path.join(os.path.dirname(labels_path), "home_days.json"))
    inr = [x for x in series if t0 <= x[0] < t1]
    home_kwh = _integrate(series, 1, t0, t1)
    ac_kwh = _integrate(series, 2, t0, t1)
    # いつも使っている分（冷蔵庫・待機電力など）: エアコンを引いた残りの、少ない方から 10% の値がずっと続いたとみなす
    resid = sorted(max(0.0, x[1] - x[2]) for x in inr)
    base_w = resid[len(resid) // 10] if resid else 0.0
    evs = sorted(evs + find_plateaus(series, evs, base_w), key=lambda e: e["start"])
    evs = [e for e in evs if t0 <= e["start"] < t1]
    hours = max(0.0, (t1 - t0) / 3600)
    base_kwh = base_w * hours / 1000 if inr else 0.0
    groups = {}
    shown = []
    apply_notes(evs, load_notes(os.path.join(os.path.dirname(labels_path), "appliances_notes.json")), tags)
    for e in evs:
        f = _feat(e)
        e["kind"] = f["kind"]
        e["hour"] = f["hour"]
        mine = next((t for t in tags if abs(t["start"] - e["start"]) <= 180 and 0.7 <= t["power_w"] / max(e["power_w"], 1) <= 1.43), None)
        if mine:
            e["name"], e["source"], e["conf"] = mine["name"], "tag", 1.0
        elif e.get("_noted"):
            e["name"], e["source"], e["conf"] = e.pop("_noted"), "tag", 1.0
        else:
            p = predict(f, tags)
            if p and p[1] >= 0.25:
                e["name"], e["source"], e["conf"] = p[0], "learn", p[1]
            else:
                e["name"], e["source"], e["conf"] = guess(e["power_w"], e["min"], dt.datetime.fromtimestamp(e["start"], JST), {"c": "c", "w": "w"}.get(f["kind"], "")), "guess", None
        if e["name"] == NOISE:
            e["noise"] = True
            continue
        shown.append(e)
        g = groups.setdefault(e["name"], {"name": e["name"], "count": 0, "kwh": 0.0, "minutes": 0.0, "power": [],
                                          "events": [], "sources": set()})
        g["count"] += 1
        g["kwh"] += e["kwh"]
        g["minutes"] += e["min"]
        g["power"].append(e["power_w"])
        g["events"].append(e["start"])
        g["sources"].add(e["source"])
    out_g = []
    for g in groups.values():
        g["power_w"] = round(_med(g["power"]))
        g["avg_min"] = round(g["minutes"] / g["count"], 1)
        g["kwh"] = round(g["kwh"], 2)
        g["yen"] = round(g["kwh"] * price)
        g["source"] = "tag" if g["sources"] == {"tag"} else "learn" if "guess" not in g["sources"] else "guess"
        del g["power"], g["sources"]
        out_g.append(g)
    out_g.sort(key=lambda g: -g["kwh"])
    ev_kwh = sum(g["kwh"] for g in out_g)
    other = max(0.0, home_kwh - ac_kwh - base_kwh - ev_kwh)
    for e in evs:
        e["snip"] = _snip(series, e)
    fast_n = sum(1 for _ in _read_fast(log_dir, t0, t1))
    # グラフ用（1 日なら記録そのまま、それより長ければ 5 分ごとの平均）
    step = 60 if days == 1 else 300
    pts = {}
    for t, w, a in inr:
        k = int(t // step * step)
        p = pts.setdefault(k, [0.0, 0.0, 0])
        p[0] += w
        p[1] += a
        p[2] += 1
    chart = [[k, round(p[0] / p[2]), round(p[1] / p[2])] for k, p in sorted(pts.items())]
    r2 = lambda v: round(v, 2)
    return {
        "start": start_d.isoformat(), "end": end_d.isoformat(), "days": days, "t0": int(t0), "t1": int(t1),
        "price": price, "home_kwh": r2(home_kwh),
        "parts": [
            {"key": "aircon", "name": "エアコン（実測）", "kwh": r2(ac_kwh)},
            {"key": "base", "name": "いつも使っている分（冷蔵庫・待機など %dW）" % round(base_w), "kwh": r2(base_kwh)},
            {"key": "events", "name": "見つかった家電の動き", "kwh": r2(ev_kwh)},
            {"key": "other", "name": "その他（照明・小さな家電など）", "kwh": r2(other)},
        ],
        "groups": out_g, "events": evs, "chart": chart, "samples": len(inr), "fast_samples": fast_n,
        "learn": accuracy(tags), "names": sorted({t["name"] for t in tags}), "home_days": sorted(HOME_DAYS),
        "data_from": dt.datetime.fromtimestamp(series[0][0], JST).isoformat(timespec="minutes") if series else None,
    }


def now_report(log_dir, tags_path, now=None):
    """いま動いていそうな家電。直近 8 時間の記録から、増えたまま減っていない段差と、
    いま入り切りをくり返している最中のもの（最後の入りから 12 分以内）を出す。"""
    now = now or dt.datetime.now(JST)
    t1 = now.timestamp()
    series = load_series(log_dir, t1 - 8 * 3600, t1 + 60)
    if len(series) < 5 or t1 - series[-1][0] > 300:
        return {"error": "いまの記録がありません", "items": []}
    closed, opened = find_events(series, with_open=True)
    evs = merge_cycles(merge_bursts(merge_overlaps(closed)))
    day = [max(0.0, w - a) for _, w, a in load_series(log_dir, t1 - 86400, t1 + 60)]
    day.sort()
    base_w = day[len(day) // 10] if day else 0.0
    tags = load_tags(tags_path)
    load_home_days(os.path.join(os.path.dirname(tags_path), "home_days.json"))
    items = []
    cyc = [x for x in evs if x.get("cycle") and t1 - x["end"] < 12 * 60]
    # 入り切り中のものの「入り」が、まだ減っていない増えとしても出るので、W が近いものは入り切りの方だけ残す
    opened = [o for o in opened if not any(0.7 <= o["power_w"] / max(c["power_w"], 1) <= 1.43 for c in cyc)]
    for e in cyc + opened:
        f = _feat(e)
        p = predict(f, tags)
        if p and p[1] >= 0.25:
            name, src, conf = p[0], "learn", p[1]
        elif e.get("open") and 350 <= e["power_w"] <= 650 and e["min"] <= 8:
            name, src, conf = "スチーム式加湿器？", "guess", None   # 入ったばかりの加湿器のヒーター
        else:
            name, src, conf = guess(e["power_w"], e["min"], dt.datetime.fromtimestamp(e["start"], JST),
                                    {"c": "c", "w": "w"}.get(f["kind"], "")), "guess", None
        if name == NOISE:
            continue
        mine = next((t for t in tags if abs(t["start"] - e["start"]) <= 180 and 0.7 <= t["power_w"] / max(e["power_w"], 1) <= 1.43), None)
        if mine:
            name, src, conf = mine["name"], "tag", 1.0
            if name == NOISE:
                continue
        items.append({"name": name, "since": e["start"], "min": e["min"], "power_w": e["power_w"], "source": src,
                      "conf": conf, "cycle": bool(e.get("cycle")),
                      "event": {"start": e["start"], "end": e["end"], "power_w": e["power_w"], "min": e["min"], "kind": f["kind"]}})
    last = series[-1]
    resid = max(0.0, last[1] - last[2])
    # 入り切り中のものは、いま「入」のとき（いつもの分＋ほかの家電より半分以上多い）だけ数える
    known = sum(i["power_w"] for i in items if not i["cycle"])
    for i in items:
        if i["cycle"]:
            i["on_now"] = resid - base_w - known >= 0.5 * i["power_w"]
            if i["on_now"]:
                known += i["power_w"]
    # 加湿器は常に自動でついているので、説明できない分が加湿器くらい（200〜700W）なら加湿器とみなす
    rest = resid - base_w - known
    hum = next((i for i in items if "加湿器" in i["name"]), None)
    if 200 <= rest <= 700:
        if hum is None:
            items.append({"name": "スチーム式加湿器？", "since": int(last[0]), "min": 0, "power_w": round(rest), "source": "guess",
                          "conf": None, "cycle": False, "assumed": True})
            known += rest
        elif hum.get("cycle") and not hum.get("on_now"):
            hum["on_now"] = True
            known += hum["power_w"]
    return {"time": int(last[0]), "home_w": round(last[1]), "aircon_w": round(last[2]), "base_w": round(base_w),
            "items": sorted(items, key=lambda i: -i["power_w"]),
            "rest_w": round(max(0.0, resid - base_w - known))}
