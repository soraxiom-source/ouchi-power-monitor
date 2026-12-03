"""天気の地域（予報・警報・日の出の場所）の設定と検索。標準ライブラリだけ。
  place.json: {"name": "東京都千代田区", "pref": "東京都", "area": "1310100", "office": "130000", "lat": 35.69, "lon": 139.75}
検索は気象庁の地域一覧（市町村＝class20s、log/jma_area.json に 30 日キャッシュ）と
Open-Meteo の地名検索（緯度経度）を組み合わせる。
"""
import json
import os
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "place.json")
CACHE = os.path.join(HERE, "log", "jma_area.json")
AREA_URL = "https://www.jma.go.jp/bosai/common/const/area.json"
GEO_URL = "https://geocoding-api.open-meteo.com/v1/search?name=%s&count=20&language=ja&countryCode=JP"
DEFAULT = {"name": "東京都千代田区", "pref": "東京都", "area": "1310100", "office": "130000", "lat": 35.69, "lon": 139.75}
WAKE = threading.Event()   # 地域を変えたら天気をすぐ取り直す
_lock = threading.Lock()


def _get(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": "power-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def load():
    p = dict(DEFAULT)
    try:
        with open(PATH) as f:
            v = json.load(f)
        if _valid(v):
            p.update({k: v[k] for k in DEFAULT})
    except (OSError, ValueError):
        pass
    return p


def _valid(v):
    try:
        return (isinstance(v.get("name"), str) and 0 < len(v["name"]) <= 40 and str(v.get("area", "")).isdigit()
                and str(v.get("office", "")).isdigit() and -90 <= float(v["lat"]) <= 90 and -180 <= float(v["lon"]) <= 180)
    except (TypeError, ValueError, KeyError):
        return False


def save(v):
    if not _valid(v):
        raise ValueError("地域の値が正しくありません")
    p = {"name": v["name"], "pref": str(v.get("pref") or "")[:20], "area": str(v["area"]), "office": str(v["office"]),
         "lat": round(float(v["lat"]), 4), "lon": round(float(v["lon"]), 4)}
    with _lock:
        with open(PATH + ".tmp", "w") as f:
            json.dump(p, f, ensure_ascii=False, indent=1)
        os.replace(PATH + ".tmp", PATH)
    WAKE.set()
    return p


def _areas():
    try:
        if time.time() - os.path.getmtime(CACHE) < 30 * 86400:
            with open(CACHE) as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    a = _get(AREA_URL)
    try:
        with open(CACHE, "w") as f:
            json.dump(a, f, ensure_ascii=False)
    except OSError:
        pass
    return a


def _office_of(a, code):
    """class20 → class15 → class10 → office（都道府県の予報区）"""
    c15 = (a.get("class20s", {}).get(code) or {}).get("parent")
    c10 = (a.get("class15s", {}).get(c15) or {}).get("parent")
    off = (a.get("class10s", {}).get(c10) or {}).get("parent")
    return off, (a.get("offices", {}).get(off) or {}).get("name", "")


def search(q, limit=12):
    q = (q or "").strip()
    if not q:
        return []
    a = _areas()
    hits = []
    for code, v in a.get("class20s", {}).items():
        nm = v.get("name", "")
        if q in nm:
            off, offname = _office_of(a, code)
            if off:
                hits.append({"name": nm, "pref": offname, "area": code, "office": off})
    hits.sort(key=lambda h: (h["name"] != q, not h["name"].startswith(q), len(h["name"]), h["area"]))
    hits = hits[:limit]
    cache = {}

    def geo(name):
        if name not in cache:
            try:
                cache[name] = _get(GEO_URL % urllib.parse.quote(name)).get("results") or []
            except Exception:
                cache[name] = []
        return cache[name]

    for h in hits:   # 緯度経度（地名検索は「千代田区」より「千代田」のほうが見つかる）
        nm, pref = h["name"], h["pref"].replace("地方", "")
        base = nm[:-1] if len(nm) > 2 and nm[-1] in "市町村区" else nm
        en = (a["class20s"].get(h["area"]) or {}).get("enName", "").split(" ")[0]
        r = None
        for key in dict.fromkeys([nm, base, en]):
            if not key:
                continue
            rs = [x for x in geo(key) if not x.get("admin1") or x["admin1"] in h["pref"] or pref in x["admin1"]]
            r = next((x for x in rs if x.get("admin2") == nm or x.get("name") in (nm, base)), None) or (rs[0] if rs else None)
            if r:
                break
        if r:
            h["lat"], h["lon"] = round(r["latitude"], 4), round(r["longitude"], 4)
    return [h for h in hits if "lat" in h]
