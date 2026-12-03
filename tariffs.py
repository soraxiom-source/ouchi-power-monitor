"""四国電力の家庭向け料金プランで、時間ごとの買電量から電気代を計算する。

単価は四国電力の公式ページ（2026-11-05 確認、2026年11月改定後・12月分以降の値、税込）。
  https://www.yonden.co.jp/customer/price/plan/
燃料費調整単価と再エネ賦課金は、どのプランも 1kWh ごとに足す（設定で変えられる）。
最低料金のあるプランの「最初の 11kWh」分の調整額も、簡単のため 1kWh あたりで計算する。
段階料金の区切りは、検針日ではなく暦の月（1 日〜末日）で数える（目安）。
"""
import datetime as dt

JST = dt.timezone(dt.timedelta(hours=9))
INF = float("inf")

# 祝日（2026・2027年）＋四国電力の「休日」扱いの日（1/2,1/3,4/30,5/1,5/2,12/30,12/31）
_HOLIDAYS = {
    "2026-01-01", "2026-01-12", "2026-02-11", "2026-02-23", "2026-03-20", "2026-04-29",
    "2026-05-03", "2026-05-04", "2026-05-05", "2026-05-06", "2026-07-20", "2026-08-11",
    "2026-09-21", "2026-09-22", "2026-09-23", "2026-10-12", "2026-11-03", "2026-11-23",
    "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-22", "2027-04-29",
    "2027-05-03", "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11", "2027-09-20",
    "2027-09-23", "2027-10-11", "2027-11-03", "2027-11-23",
}
_EXTRA_HOLIDAYS = {(1, 2), (1, 3), (4, 30), (5, 1), (5, 2), (12, 30), (12, 31)}


def is_holiday(d):
    return d.weekday() >= 5 or d.isoformat() in _HOLIDAYS or (d.month, d.day) in _EXTRA_HOLIDAYS


# ---------------------------------------------------------------- プラン定義
# kind:
#   tier     : 月の使用量で単価が上がる（tiers=[(上限kWh, 単価)]）。free_kwh までは最低料金に含む
#   smart_l  : 昼間(9-17)は段階、朝夕(7-9,17-23)・夜間(23-7)は定額
#   smart_h  : 平日昼間(季節別)・平日朝夕・休日昼間・夜間
#   denka_e  : 平日昼間(9-23)と夜間・休日に分け、基本料金に含まれる量をこえた分だけ課金
PLANS = {
    "otoku_e": {
        "name": "おトクeプラン", "kind": "tier",
        "min_charge": 953.13, "free_kwh": 11,
        "tiers": [(120, 31.42), (300, 38.04), (INF, 39.35)],
    },
    "juryo_a": {
        "name": "従量電灯A", "kind": "tier",
        "min_charge": 953.13, "free_kwh": 11,
        "tiers": [(120, 31.42), (300, 38.04), (INF, 41.55)],
    },
    "juryo_b": {
        "name": "従量電灯B", "kind": "tier",
        "basic_per_kva": 444.88, "free_kwh": 0,
        "tiers": [(120, 28.02), (300, 33.55), (INF, 36.47)],
    },
    "denka_e": {
        "name": "でんかeプラン", "kind": "denka_e",
        "basic_first10": 7760.93, "basic_over_per_kw": 680.68,
        "incl_day_kwh": 40, "incl_night_kwh": 130,
        "day": 43.89, "night": 34.76,
    },
    "smart_l": {
        "name": "スマートeプラン タイプL", "kind": "smart_l",
        "basic_first10": 1728.18, "basic_over_per_kva": 480.61,
        "day_tiers": [(40, 31.54), (90, 38.40), (INF, 50.16)],
        "morning_evening": 38.25, "night": 28.44,
    },
    "smart_h": {
        "name": "スマートeプラン タイプH", "kind": "smart_h",
        "basic_first10": 1835.90, "basic_over_per_kva": 555.50,
        "weekday_day_summer": 45.22, "weekday_day_other": 38.93,
        "weekday_morning_evening": 36.85, "holiday_day": 34.26, "night": 27.74,
    },
}

# 売電単価の選択肢（住宅用 10kW 未満・余剰買取の FIT 調達価格。資源エネルギー庁の買取価格表より。
# 2019年度以前は四国電力エリア＝出力制御対応機器の設置義務ありの価格）
SELL_OPTIONS = {
    "fit_2025h2": {"name": "FIT 2025年10月以降・2026年度の認定（1〜4年目 24円 / 5〜10年目 8.3円）", "by_year": [(4, 24.0), (10, 8.3)]},
    "fit_2025h1": {"name": "FIT 2025年4〜9月の認定（15円）", "price": 15.0},
    "fit_2024": {"name": "FIT 2024年度の認定（16円）", "price": 16.0},
    "fit_2023": {"name": "FIT 2023年度の認定（16円）", "price": 16.0},
    "fit_2022": {"name": "FIT 2022年度の認定（17円）", "price": 17.0},
    "fit_2021": {"name": "FIT 2021年度の認定（19円）", "price": 19.0},
    "fit_2020": {"name": "FIT 2020年度の認定（21円）", "price": 21.0},
    "fit_2019": {"name": "FIT 2019年度の認定・四国電力エリア（26円）", "price": 26.0},
    "fit_2018": {"name": "FIT 2018年度の認定・四国電力エリア（28円、ダブル発電 27円）", "price": 28.0},
    "fit_2017": {"name": "FIT 2017年度の認定・四国電力エリア（30円）", "price": 30.0},
    "fit_2016": {"name": "FIT 2016年度の認定・四国電力エリア（33円）", "price": 33.0},
    "sotsu_fit": {"name": "卒FIT 四国電力の買取プラン（7円）", "price": 7.0},
    "custom": {"name": "単価を自分で入力", "price": None},
}

DEFAULT_SETTINGS = {
    "plan": "otoku_e",
    "contract_kva": 10,        # 従量電灯B・スマートe・でんかe の基本料金に使う（でんかeは kW）
    "denka_discount": 0,       # でんかeプランの割引 %（IH割5 / エコキュート割5 / でんか割10）
    "fuel_adj": -5.22,         # 燃料費調整単価 円/kWh（2026年12月分 低圧）
    "renewable": 4.18,         # 再エネ賦課金 円/kWh（2026年度）
    "sell": "fit_2025h2",
    "sell_year": 2,            # 何年目か（年数で単価が変わる FIT 用）
    "sell_custom": 16.0,
}


def sell_price(settings):
    opt = SELL_OPTIONS.get(settings.get("sell"), SELL_OPTIONS["custom"])
    if "by_year" in opt:
        y = settings.get("sell_year") or 1
        for last, price in opt["by_year"]:
            if y <= last:
                return price
        return opt["by_year"][-1][1]
    if opt.get("price") is not None:
        return opt["price"]
    return float(settings.get("sell_custom") or 0)


def basic_charge(settings):
    """月の基本料金（または最低料金）。割引前。"""
    p = PLANS[settings["plan"]]
    kva = float(settings.get("contract_kva") or 10)
    if "min_charge" in p:
        return p["min_charge"]
    if "basic_per_kva" in p:
        return p["basic_per_kva"] * kva
    over = max(0.0, kva - 10)
    return p["basic_first10"] + over * p.get("basic_over_per_kw", p.get("basic_over_per_kva", 0))


def _band(t, kind):
    """時間帯の名前。t は JST の datetime（その時間の先頭）。"""
    h = t.hour
    hol = is_holiday(t.date())
    if kind == "smart_l":
        if 9 <= h < 17:
            return "day"
        if 7 <= h < 9 or 17 <= h < 23:
            return "me"
        return "night"
    if kind == "smart_h":
        if h >= 23 or h < 7:
            return "night"
        if hol:
            return "holiday_day"
        if 9 <= h < 17:
            return "day_summer" if t.month in (7, 8, 9) else "day_other"
        return "me"
    if kind == "denka_e":
        return "day" if (not hol and 9 <= h < 23) else "night"
    return "all"


def _tiered(used_before, kwh, tiers):
    """月の累計 used_before から kwh 使ったときの段階料金。"""
    yen = 0.0
    pos = used_before
    left = kwh
    lower = 0.0
    for upper, price in tiers:
        if left <= 0:
            break
        if pos < upper:
            take = min(left, upper - max(pos, lower))
            yen += take * price
            left -= take
            pos += take
        lower = upper
    return yen


def hourly_costs(hourly_import, settings):
    """[(時の先頭epoch, 買電kWh)]（時刻順）→ {epoch: 電力量料金+燃料費調整+賦課金 の円}。

    基本料金・最低料金は含まない（monthly_basic で別に足す）。でんかeの割引も電力量料金にかける。
    """
    p = PLANS[settings["plan"]]
    kind = p["kind"]
    adj = float(settings.get("fuel_adj") or 0) + float(settings.get("renewable") or 0)
    disc = 1 - float(settings.get("denka_discount") or 0) / 100 if kind == "denka_e" else 1.0
    out = {}
    month = None
    used = {}
    for h, kwh in hourly_import:
        t = dt.datetime.fromtimestamp(h, JST)
        m = (t.year, t.month)
        if m != month:
            month, used = m, {}
        kwh = max(0.0, kwh or 0.0)
        if kind == "tier":
            before = used.get("all", 0.0)
            free_left = max(0.0, p["free_kwh"] - before)
            billable = max(0.0, kwh - free_left)
            yen = _tiered(max(before, p["free_kwh"]), billable, [(u, pr) for u, pr in p["tiers"]])
            used["all"] = before + kwh
        elif kind == "smart_l":
            b = _band(t, kind)
            if b == "day":
                before = used.get("day", 0.0)
                yen = _tiered(before, kwh, p["day_tiers"])
                used["day"] = before + kwh
            else:
                yen = kwh * (p["morning_evening"] if b == "me" else p["night"])
        elif kind == "smart_h":
            b = _band(t, kind)
            price = {"night": p["night"], "holiday_day": p["holiday_day"],
                     "day_summer": p["weekday_day_summer"], "day_other": p["weekday_day_other"],
                     "me": p["weekday_morning_evening"]}[b]
            yen = kwh * price
        elif kind == "denka_e":
            b = _band(t, kind)
            incl = p["incl_day_kwh"] if b == "day" else p["incl_night_kwh"]
            before = used.get(b, 0.0)
            billable = max(0.0, before + kwh - max(incl, before))
            yen = billable * (p["day"] if b == "day" else p["night"]) * disc
            used[b] = before + kwh
        else:
            yen = 0.0
        out[h] = round(yen + kwh * adj, 2)
    return out


def monthly_basic(settings):
    p = PLANS[settings["plan"]]
    disc = 1 - float(settings.get("denka_discount") or 0) / 100 if p["kind"] == "denka_e" else 1.0
    return round(basic_charge(settings) * disc, 2)


def plan_catalog():
    """画面の選択肢用。"""
    return {
        "plans": [{"id": k, "name": v["name"]} for k, v in PLANS.items()],
        "sell_options": [{"id": k, "name": v["name"], "by_year": "by_year" in v} for k, v in SELL_OPTIONS.items()],
    }
