"""間取り図ページ（/house）の設定を読み書きする。patch_house_20261119

house.json に階・部屋（位置と大きさ、単位はだいたい m）と、機器の置き場所を書く。
画面で機器をドラッグすると POST /api/house で devices だけ書き換わる。
部屋の形を変えたいときは house.json を直接書き換える（ページを開き直すと反映）。
"""
import json
import os
import re
import shutil
import threading
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "house.json")
_lock = threading.Lock()


def load():
    path = PATH if os.path.exists(PATH) else os.path.join(HERE, "house.example.json")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _num(v, lo=-50, hi=50):
    v = float(v)
    if not lo <= v <= hi:
        raise ValueError("位置が範囲外です")
    return round(v, 2)


def clean_floors(fl):
    """画面の間取り編集から来た階・部屋を確かめる。"""
    if not isinstance(fl, list) or not 1 <= len(fl) <= 6:
        raise ValueError("階がおかしいです")
    out = []
    for f in fl:
        fid = str(f.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,16}", fid):
            raise ValueError("階の id がおかしいです")
        rooms = f.get("rooms") or []
        if not isinstance(rooms, list) or len(rooms) > 60:
            raise ValueError("部屋が多すぎます")
        rs = []
        for r in rooms:
            rid = str(r.get("id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", rid):
                raise ValueError("部屋の id がおかしいです")
            rr = {"id": rid, "name": str(r.get("name") or "")[:20], "x": _num(r.get("x")), "y": _num(r.get("y")),
                  "w": _num(r.get("w"), 0.3, 40), "h": _num(r.get("h"), 0.3, 40)}
            if r.get("kind") in ("hall", "outdoor"):
                rr["kind"] = r["kind"]
            rs.append(rr)
        out.append({"id": fid, "name": str(f.get("name") or fid)[:10], "rooms": rs})
    return out


def save_devices(devs, floors_in=None):
    if not isinstance(devs, list) or len(devs) > 200:
        raise ValueError("devices がおかしいです")
    with _lock:
        data = load()
        if floors_in is not None:
            data["floors"] = clean_floors(floors_in)
        floors = {f["id"] for f in data.get("floors", [])}
        out = []
        for d in devs:
            did = str(d.get("id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", did):
                raise ValueError("id がおかしいです")
            if d.get("floor") not in floors:
                raise ValueError("階がおかしいです")
            out.append({
                "id": did,
                "name": str(d.get("name") or "")[:30],
                "icon": str(d.get("icon") or "")[:4],
                "src": str(d.get("src") or "")[:80],
                "floor": d["floor"],
                "x": _num(d.get("x")),
                "y": _num(d.get("y")),
            })
        data["devices"] = out
        if os.path.exists(PATH):
            shutil.copyfile(PATH, PATH + ".bak")
        tmp = PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PATH)
        return data


def _send(h, code, body, ctype):
    h.send_response(code)
    h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(body)))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    h.wfile.write(body)


def _json(h, code, obj):
    _send(h, code, json.dumps(obj, ensure_ascii=False).encode(), "application/json")


def handle_get(h):
    path = urlsplit(h.path).path
    if path in ("/house", "/house/"):
        with open(os.path.join(HERE, "house.html"), "rb") as f:
            _send(h, 200, f.read(), "text/html; charset=utf-8")
        return True
    if path == "/api/house":
        try:
            _json(h, 200, load())
        except Exception as e:  # noqa: BLE001
            _json(h, 500, {"error": "house.json を読めません: %s" % e})
        return True
    return False


def handle_post(h, where=None):
    if urlsplit(h.path).path != "/api/house":
        return False
    try:
        if where and where(h.client_address[0], h.headers) == "other":
            raise PermissionError("家の Wi-Fi からだけ変えられます")
        if "application/json" not in (h.headers.get("Content-Type") or ""):
            raise ValueError("bad request")   # 他のサイトから送らせないため
        n = int(h.headers.get("Content-Length") or 0)
        if n > 200000:
            raise ValueError("too large")
        req = json.loads(h.rfile.read(n) or b"{}")
        _json(h, 200, save_devices(req.get("devices"), req.get("floors")))
    except Exception as e:  # noqa: BLE001
        _json(h, 400, {"error": str(e)})
    return True
