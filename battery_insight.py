"""蓄電池の動きを見分けて記録し、天気予報と電気料金から「たぶんこういう理由」を推定する。

蓄電池（オムロン製など）は判断の理由そのものを外に出さないので、ここで出す理由は
「そのときの材料から考えられる説明」であって、メーカーの制御内容そのものではない。

オムロン KPBP-A（長州産業の蓄電池の中身）の公式説明で分かっていること:
  - AI が地域の「翌日の天気」と「気象警報」を取得し、夜間の充電量を自動で調整する
  - 運転モード: グリーン（自家消費優先・余剰は充電）/ 経済（売電優先・夜間に満充電）/
    安心（停電に備えて設定した残量を残す）
  - 売電中は放電しない（押し上げ防止）
判断する時刻や細かいルール（晴れなら何 % など）は公開されていない。
"""
import datetime as dt

import tariffs as tf

JST = dt.timezone(dt.timedelta(hours=9))

# 遠隔モニタリングサービスで確認した運転モード（2026-11-06 作者宅: グリーンモード）
MODE = "green"
MODE_NAMES = {"green": "グリーンモード", "economy": "経済モード", "safe": "安心モード"}

STATE_NAMES = {
    "charge_grid": "電力会社から充電",
    "charge_solar": "太陽光で充電",
    "discharge": "放電（家で使用）",
    "hold": "待機（残量を温存）",
    "full": "満充電で待機",
    "unknown": "不明",
}

# 天気コード（WMO）→ 日本語
WEATHER_JA = [
    ((0,), "快晴"), ((1,), "晴れ"), ((2,), "晴れ時々くもり"), ((3,), "くもり"),
    ((45, 48), "霧"), ((51, 53, 55, 56, 57), "霧雨"), ((61, 63, 80, 81), "雨"),
    ((65, 82), "強い雨"), ((66, 67), "着氷性の雨"), ((71, 73, 75, 77, 85, 86), "雪"),
    ((95, 96, 99), "雷雨"),
]


def weather_ja(code):
    for codes, name in WEATHER_JA:
        if code in codes:
            return name
    return "—" if code is None else "天気コード%s" % code


def classify(solar_w, batt_w, soc, th=60):
    """1 回分の値から蓄電池の状態を決める。batt_w は +充電 / −放電。"""
    if batt_w is None:
        return "unknown"
    if batt_w > th:
        return "charge_solar" if (solar_w or 0) >= batt_w * 0.8 else "charge_grid"
    if batt_w < -th:
        return "discharge"
    if soc is not None and soc >= 98:
        return "full"
    return "hold"


class EventDetector:
    """状態が confirm 回続いたら「変わった」とみなす（一瞬の揺れでは記録しない）。"""

    def __init__(self, confirm=3, state=None):
        self.confirm = confirm
        self.state = state
        self._cand = None
        self._n = 0

    def update(self, new_state):
        """状態が確定して変わったら (前の状態, 新しい状態) を返す。"""
        if new_state == "unknown":
            return None
        if self.state is None:
            self.state = new_state
            return (None, new_state)
        if new_state == self.state:
            self._cand, self._n = None, 0
            return None
        if new_state != self._cand:
            self._cand, self._n = new_state, 0
        self._n += 1
        if self._n >= self.confirm:
            prev = self.state
            self.state, self._cand, self._n = new_state, None, 0
            return (prev, new_state)
        return None


# ---------------------------------------------------------------- 天気予報

def summarize_forecast(om):
    """Open-Meteo の応答を日ごとにまとめる: [{date, weather, code, radiation_mj, sunshine_h, rain_pct, tmax, tmin}]"""
    d = (om or {}).get("daily") or {}
    days = []
    for i, date in enumerate(d.get("time") or []):
        def g(k):
            v = d.get(k) or []
            return v[i] if i < len(v) else None
        sun = g("sunshine_duration")
        days.append({
            "date": date, "code": g("weather_code"), "weather": weather_ja(g("weather_code")),
            "radiation_mj": g("shortwave_radiation_sum"),
            "sunshine_h": None if sun is None else round(sun / 3600, 1),
            "rain_pct": g("precipitation_probability_max"),
            "tmax": g("temperature_2m_max"), "tmin": g("temperature_2m_min"),
        })
    return days


def learn_ratio(days, gen_by_date):
    """過去の日の「発電 kWh ÷ 日射量 MJ/m²」の比（中央値）。その家のパネルの大きさの代わり。"""
    ratios = []
    for d in days:
        g = gen_by_date.get(d["date"])
        r = d.get("radiation_mj")
        if g is not None and r and r > 3 and g > 0.5:
            ratios.append(g / r)
    if not ratios:
        return None
    ratios.sort()
    return ratios[len(ratios) // 2]


def solar_outlook(day, ratio):
    """1 日分の予報から、発電の見込み（kWh と 良い/ふつう/少ない）。"""
    if not day:
        return None
    r = day.get("radiation_mj")
    kwh = None if (ratio is None or r is None) else round(r * ratio, 1)
    # 11 月の晴れた日で快晴の日射量はおよそ 12〜14 MJ/m²。季節で変わるので比で見る
    if r is None:
        grade = None
    elif r >= 12 or (day.get("sunshine_h") or 0) >= 7:
        grade = "good"
    elif r >= 7:
        grade = "fair"
    else:
        grade = "poor"
    return {"kwh": kwh, "grade": grade}


GRADE_JA = {"good": "よく発電しそう", "fair": "まあまあ", "poor": "発電は少なそう"}


# ---------------------------------------------------------------- 理由の推定

def price_band(t, settings):
    """(時間帯の名前, 単価) を返す。でんかe以外は「—」。"""
    p = tf.PLANS.get(settings.get("plan"), {})
    if p.get("kind") == "denka_e":
        hol = tf.is_holiday(t.date())
        if not hol and 9 <= t.hour < 23:
            return "平日昼間", p["day"]
        return ("休日" if hol else "夜間"), p["night"]
    if p.get("kind") == "smart_l":
        b = tf._band(t, "smart_l")
        return {"day": "昼間", "me": "朝夕", "night": "夜間"}[b], {
            "day": p["day_tiers"][0][1], "me": p["morning_evening"], "night": p["night"]}[b]
    return None, None


def explain(state, ctx):
    """状態と材料から、理由の推定文（と根拠の一覧）を作る。

    ctx: t(datetime JST), soc, solar_w, home_w, grid_w, settings, tomorrow(予報1日分), outlook, today_outlook
    """
    t = ctx["t"]
    s = ctx.get("settings") or {}
    p = tf.PLANS.get(s.get("plan"), {})
    band, price = price_band(t, s)
    day_price = p.get("day")
    night_price = p.get("night")
    sell = tf.sell_price(s) if s else None
    soc = ctx.get("soc")
    tom = ctx.get("tomorrow") or {}
    out = ctx.get("outlook") or {}
    grade = out.get("grade")
    tom_txt = ""
    if tom:
        same_day = tom.get("date") == t.date().isoformat()
        tom_txt = "%sは%s" % ("今日の昼" if same_day else "明日", tom.get("weather"))
        if tom.get("radiation_mj") is not None:
            tom_txt += "（日射量 %.1f MJ/m²%s）" % (tom["radiation_mj"],
                                                 "、予想発電 約%s kWh" % out["kwh"] if out.get("kwh") is not None else "")
    night_like = band in ("夜間", "休日")
    warns = ctx.get("warnings") or []
    mode = ctx.get("mode", MODE)
    green = mode == "green"
    reasons = []

    if state == "charge_grid":
        if night_like and warns:
            reasons.append("設定した地域に%sが出ています。オムロンの AI は気象警報が出ると停電に備えて夜間の充電を増やすので、そのための充電と考えられます。" % "・".join(warns))
            if tom_txt:
                reasons.append(tom_txt + "。")
        elif night_like and grade == "poor":
            reasons.append("%sで、昼に太陽光で十分に充電できない見込みです。" % tom_txt)
            reasons.append("そこで単価の安い%s（%s円）のうちに電力会社から充電し、単価の高い平日昼間（%s円）に使う準備をしていると考えられます。" % (band, night_price, day_price))
        elif night_like:
            reasons.append("単価の安い%s（%s円）に電力会社から充電しています。オムロンの AI が翌日の天気を見て、夜にためる量を決めています。" % (band, night_price))
            if grade == "good":
                reasons.append("%sなので、充電は控えめで止まる見込みです（明日の太陽光でためる分を空けておく）。" % tom_txt)
            elif tom_txt:
                reasons.append(tom_txt + "。")
            if green:
                reasons.append("（グリーンモードの夜間充電は、機種によって上限 50% までです）")
        elif band is None:
            reasons.append("電力会社から充電しています。夜間充電の設定か、%s停電に備える設定が働いた可能性があります。" % (tom_txt + "の予報を見て" if tom_txt else ""))
        else:
            reasons.append("単価の高い時間帯に電力会社から充電しています。残量が下限に近い、または停電に備える設定（警報連動など）が働いた可能性があります。")
    elif state == "charge_solar":
        reasons.append("発電（%s W）が家で使う分（%s W）を上回った余りを充電しています。" % (_w(ctx.get("solar_w")), _w(ctx.get("home_w"))))
        if green:
            reasons.append("グリーンモード（自家消費優先）なので、余った発電はまず蓄電池にため、満充電になってから売電します。")
        if sell is not None and day_price:
            reasons.append("売電（%s円）より、ためて高い時間（%s円）に使う方が得になるためです。" % (sell, day_price))
    elif state == "discharge":
        if band == "平日昼間":
            reasons.append("単価の高い平日昼間（%s円）なので、蓄電池の電気を使って買電を減らしています。" % day_price)
        elif band:
            reasons.append("%s（%s円）ですが放電しています。%s、" % (band, price, "グリーンモード（朝・夕方・夜に放電）なので" if green else "自家消費を優先する設定か") +
                           "明日また発電で充電できる見込み（%s）のため、残さず使っていると考えられます。" % (tom_txt or "予報不明"))
        else:
            reasons.append("家で使う電気を蓄電池からまかなって、買電を減らしています。")
    elif state == "hold":
        if soc is not None and soc <= 35:
            reasons.append("残量が %s%% まで下がったので、放電を止めています。停電に備えて残す下限（停電用の残量）に達したと考えられます。" % soc)
        elif night_like:
            reasons.append("いまは電気が安い%s（%s円）なので、蓄電池の電気は使わずに残し、単価の高い平日昼間（9〜23時、%s円）に回していると考えられます。" % (band, night_price, day_price))
            if green:
                reasons.append("グリーンモードでも、夜間充電の時間帯は蓄電池から放電せず、家の電気は安い夜間の電気でまかないます。")
            if grade == "poor":
                reasons.append("%sで、太陽光で充電しにくいため、残量を温存しています。" % tom_txt)
            elif grade == "good":
                reasons.append("%s。昼にまた充電できる見込みです。" % tom_txt)
        elif (ctx.get("grid_w") or 0) < 0:
            reasons.append("いまは売電しています。オムロンの蓄電池は売電中は放電しない（押し上げ防止）ので待機しています。")
        elif (ctx.get("solar_w") or 0) > (ctx.get("home_w") or 0):
            reasons.append("発電が家の消費を上回っていますが、充電していません。%s" % (
                "グリーンモードなので本来は充電するはずです。満充電に近いか、充電の電力に上限がある可能性があります。" if green else "充電上限に近いか、売電を優先する設定の可能性があります。"))
        elif band is None and not warns:
            reasons.append("放電していません。停電に備えて残す量に達したか、放電する時間帯の設定の外と考えられます。%s" % (tom_txt + "。" if tom_txt else ""))
        elif warns:
            reasons.append("設定した地域に%sが出ているので、停電に備えて蓄電池の電気を使わずに残していると考えられます。" % "・".join(warns))
        else:
            reasons.append("単価の高い時間帯ですが放電していません。%s%s" % (tom_txt + "。" if tom_txt else "",
                "グリーンモードは空になるまで放電する設定なので、残量の下限（停電用に残す分）に達したか、放電する時間帯の設定の外と考えられます。" if green else "停電に備えて残す量に達したか、売電を優先する設定の可能性があります。"))
    elif state == "full":
        reasons.append("満充電です。これ以上ためられないので、余った発電は売電に回ります%s。" % ("（グリーンモードは満充電になってから売電）" if green else ""))
    return " ".join(reasons)


def _w(v):
    return "—" if v is None else "{:,}".format(int(v))


def make_event(prev, state, ctx):
    t = ctx["t"]
    return {
        "time": t.isoformat(timespec="seconds"),
        "from": prev, "to": state,
        "from_name": STATE_NAMES.get(prev) if prev else None,
        "to_name": STATE_NAMES.get(state),
        "soc": ctx.get("soc"), "solar_w": ctx.get("solar_w"), "home_w": ctx.get("home_w"),
        "grid_w": ctx.get("grid_w"), "batt_w": ctx.get("batt_w"),
        "band": price_band(t, ctx.get("settings") or {})[0],
        "tomorrow": ctx.get("tomorrow"), "outlook": ctx.get("outlook"), "warnings": ctx.get("warnings") or [],
        "reason": explain(state, ctx),
    }
