"""設定した地域の天気予報（Open-Meteo）と気象警報（気象庁）を取る。Mac 側で 1 時間ごとに呼ぶ。

どちらも登録・キー不要。取れなかったときは None を返し、電力の取得は止めない。
"""
import json
import urllib.request

# 例: 東京都千代田区（設定画面で地域を変えられる）
LAT, LON = 35.69, 139.75
JMA_AREA = "1310100"      # 気象庁の市町村コード（例: 千代田区）
JMA_PREF = "130000"       # 東京都

OPEN_METEO = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&timezone=Asia%%2FTokyo"
              "&past_days=7&forecast_days=3&daily=weather_code,shortwave_radiation_sum,sunshine_duration,"
              "precipitation_probability_max,temperature_2m_max,temperature_2m_min")
JMA_WARNING = "https://www.jma.go.jp/bosai/warning/data/warning/%s.json"

# 気象庁の警報コード（注意報は蓄電池の制御に関係しないので警報・特別警報だけ）
WARNING_NAMES = {
    "02": "暴風雪警報", "03": "大雨警報", "04": "洪水警報", "05": "暴風警報", "06": "大雪警報",
    "07": "波浪警報", "08": "高潮警報", "32": "暴風雪特別警報", "33": "大雨特別警報",
    "35": "暴風特別警報", "36": "大雪特別警報", "37": "波浪特別警報", "38": "高潮特別警報",
}


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "power-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_forecast(lat=LAT, lon=LON):
    return _get(OPEN_METEO % (lat, lon))


def parse_warnings(data, area=JMA_AREA):
    """気象庁の警報 JSON から、その市町村に出ている警報の名前の一覧。"""
    out = []
    for at in (data or {}).get("areaTypes") or []:
        for a in at.get("areas") or []:
            if a.get("code") != area:
                continue
            for w in a.get("warnings") or []:
                name = WARNING_NAMES.get(w.get("code"))
                if name and w.get("status") not in ("解除", "発表警報・注意報はなし") and name not in out:
                    out.append(name)
    return out


def fetch_warnings(pref=JMA_PREF, area=JMA_AREA):
    return parse_warnings(_get(JMA_WARNING % pref), area)
