"""SwitchBot の温湿度計とスマートロックを読む（iPad 画面用。標準ライブラリだけ）。

キーの置き場所（上から順に探す。チャットや Git には書かない）:
  1. 環境変数 SWITCHBOT_TOKEN / SWITCHBOT_SECRET
  2. macOS キーチェーン（サービス名 switchbot-token / switchbot-secret）
     → 「SwitchBot設定.command」をダブルクリックすると、コピーした値をここに保存します
  3. config.py の SWITCHBOT_TOKEN / SWITCHBOT_SECRET

API の回数は 1 日 10,000 回まで。既定では
  ロック: 60 秒ごと / 温湿度計: 180 秒ごと / 機器一覧: 6 時間ごと
温湿度計 6 台 + ロック 1 台で 1 日あたり約 4,300 回。

config.py で変えられるもの（なくても動く）:
  SWITCHBOT_ROOMS = {"温湿度計 A1": "寝室"}   # アプリでの名前 → 画面での名前（並び順もこの順）
  SWITCHBOT_HIDE = ["使わない機器の名前"]
  SWITCHBOT_SENSOR_INTERVAL = 180
  SWITCHBOT_LOCK_INTERVAL = 60
"""
import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

API = "https://api.switch-bot.com/v1.1"
JST = dt.timezone(dt.timedelta(hours=9))
HERE = os.path.dirname(os.path.abspath(__file__))
LOCK_LOG = os.path.join(HERE, "log", "switchbot_lock.json")

SENSOR_TYPES = ("Meter", "MeterPlus", "WoIOSensor", "Hub 2", "MeterPro", "MeterPro(CO2)")


def is_sensor(t):
    return t in SENSOR_TYPES or (t or "").startswith("Meter")


def is_plug(t):   # patch_plugs_20261114
    return "Plug" in (t or "")


PLUG_NAMES_DEFAULT = {"バッテリーのプラグミニ": "バッテリー充電"}
PLUG_DIR = os.path.join(HERE, "log")


def plug_label(name):   # patch_plugs_auto_20261114: アプリの名前から「のプラグミニ」を外して表示名にする
    m = dict(PLUG_NAMES_DEFAULT)
    m.update(_cfg("SWITCHBOT_PLUG_NAMES", {}) or {})
    if name in m:
        return m[name]
    for suf in ("のプラグミニ", "のプラグ", "プラグミニ", "プラグ"):
        if name.endswith(suf) and len(name) > len(suf):
            return name[: -len(suf)].strip()
    return name


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def plug_today_kwh(dev_id, now=None):
    """今日（JST）の記録を台形で積分した kWh。記録の間が 5 分より空いたところは数えない。"""
    import csv
    now = now or dt.datetime.now(JST)
    day = now.strftime("%Y-%m-%d")
    path = os.path.join(PLUG_DIR, "plugs_%s.csv" % now.strftime("%Y-%m"))
    pts = []
    try:
        with open(path, newline="") as f:
            for r in csv.DictReader(f):
                if r.get("id") == dev_id and (r.get("time") or "").startswith(day):
                    w = _num(r.get("power_w"))
                    if w is not None:
                        pts.append((dt.datetime.fromisoformat(r["time"]).timestamp(), w))
    except OSError:
        return 0.0
    wh = 0.0
    for (t0, w0), (t1, w1) in zip(pts, pts[1:]):
        if 0 < t1 - t0 <= 300:
            wh += (w0 + w1) / 2 * (t1 - t0) / 3600
    return round(wh / 1000, 3)


def is_lock(t):
    t = t or ""
    return "Lock" in t and "Keypad" not in t


def _cfg(name, default):
    try:
        import config
        return getattr(config, name, default)
    except ImportError:
        return default


def _keychain(service):
    if sys.platform != "darwin":
        return None
    try:
        out = subprocess.run(["security", "find-generic-password", "-s", service, "-w"],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return None


def load_keys():
    tok = os.environ.get("SWITCHBOT_TOKEN") or _keychain("switchbot-token") or _cfg("SWITCHBOT_TOKEN", None)
    sec = os.environ.get("SWITCHBOT_SECRET") or _keychain("switchbot-secret") or _cfg("SWITCHBOT_SECRET", None)
    if not tok or not sec or "YOUR" in tok:
        return None, None
    return tok.strip(), sec.strip()


def _get(path, tok, sec):
    t = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    sign = base64.b64encode(hmac.new(sec.encode(), (tok + t + nonce).encode(), hashlib.sha256).digest()).decode()
    req = urllib.request.Request(API + path, headers={
        "Authorization": tok, "sign": sign, "t": t, "nonce": nonce,
        "Content-Type": "application/json; charset=utf8"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    if data.get("statusCode") != 100:
        raise RuntimeError("SwitchBot API: %s %s" % (data.get("statusCode"), data.get("message")))
    return data.get("body") or {}


def _post(path, tok, sec, payload):
    t = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    sign = base64.b64encode(hmac.new(sec.encode(), (tok + t + nonce).encode(), hashlib.sha256).digest()).decode()
    req = urllib.request.Request(API + path, data=json.dumps(payload).encode(), method="POST", headers={
        "Authorization": tok, "sign": sign, "t": t, "nonce": nonce,
        "Content-Type": "application/json; charset=utf8"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    if data.get("statusCode") != 100:
        raise RuntimeError("SwitchBot API: %s %s" % (data.get("statusCode"), data.get("message")))
    return data.get("body") or {}


def _now():
    return dt.datetime.now(JST).isoformat(timespec="seconds")


class SwitchBot:
    def __init__(self):
        self.lock = threading.Lock()
        self.configured = False
        self.error = None
        self.devices = []          # [{id, name, type}]
        self.sensors = {}          # id -> {name, type, temp_c, humidity, battery, at}
        self.locks = {}            # id -> {name, type, state, door, battery, at, changed_at}
        self.plugs = {}            # id -> {name, label, on, power_w, voltage, current_a, at}  patch_plugs_20261114
        self._plug_kwh = {}        # id -> (計算した時刻, kWh)
        self.updated = None
        try:
            with open(LOCK_LOG) as f:
                self._changed = json.load(f)   # id -> {"state":..., "changed_at":...}
        except (OSError, ValueError):
            self._changed = {}

    # ---- 取得
    def _refresh_list(self, tok, sec):
        body = _get("/devices", tok, sec)
        try:   # 機器一覧用に、登録されている全機器（赤外線リモコン含む）を残す
            with open(os.path.join(os.path.dirname(LOCK_LOG), "switchbot_devices.json"), "w") as f:
                json.dump({"at": _now(), "deviceList": body.get("deviceList", []),
                           "infraredRemoteList": body.get("infraredRemoteList", [])}, f, ensure_ascii=False, indent=1)
        except Exception:
            pass
        devs = []
        for d in body.get("deviceList", []):
            t = d.get("deviceType")
            if is_sensor(t) or is_lock(t) or is_plug(t):
                devs.append({"id": d["deviceId"], "name": d.get("deviceName") or t, "type": t,
                             "master": d.get("master"), "group": d.get("group")})
        hide = set(_cfg("SWITCHBOT_HIDE", []) or [])
        with self.lock:
            self.devices = [d for d in devs if d["name"] not in hide]

    def _read_sensor(self, d, tok, sec):
        b = _get("/devices/%s/status" % d["id"], tok, sec)
        v = {"name": d["name"], "type": d["type"], "temp_c": b.get("temperature"),
             "humidity": b.get("humidity"), "battery": b.get("battery"), "co2": b.get("CO2"), "at": _now()}
        with self.lock:
            self.sensors[d["id"]] = v

    def _read_lock(self, d, tok, sec):
        b = _get("/devices/%s/status" % d["id"], tok, sec)
        state = b.get("lockState")          # locked / unlocked / jammed
        prev = self._changed.get(d["id"]) or {}
        if prev.get("state") != state:
            prev = {"state": state, "changed_at": _now() if prev else None}
            self._changed[d["id"]] = prev
            try:
                os.makedirs(os.path.dirname(LOCK_LOG), exist_ok=True)
                with open(LOCK_LOG, "w") as f:
                    json.dump(self._changed, f, ensure_ascii=False)
            except OSError:
                pass
        v = {"id": d["id"], "name": d["name"], "type": d["type"], "state": state, "master": d.get("master"), "door": b.get("doorState"),
             "battery": b.get("battery"), "at": _now(), "changed_at": prev.get("changed_at")}
        with self.lock:
            self.locks[d["id"]] = v

    def _read_plug(self, d, tok, sec):   # patch_plugs_20261114
        b = _get("/devices/%s/status" % d["id"], tok, sec)
        volt, cur, weight = _num(b.get("voltage")), _num(b.get("electricCurrent")), _num(b.get("weight"))
        # Plug Mini (JP) の weight は今の消費電力 W。無いときは 電圧×電流 で出す
        w = weight if weight is not None else (volt * cur if volt is not None and cur is not None else None)
        on = b.get("power") == "on"
        if not on:
            w = 0.0
        now = dt.datetime.now(JST)
        v = {"id": d["id"], "name": d["name"], "label": plug_label(d["name"]), "type": d["type"], "on": on,
             "power_w": None if w is None else round(w, 1), "voltage": volt, "current": cur,
             "on_min_today": b.get("electricityOfDay"), "at": now.isoformat(timespec="seconds")}
        try:
            import csv
            os.makedirs(PLUG_DIR, exist_ok=True)
            path = os.path.join(PLUG_DIR, "plugs_%s.csv" % now.strftime("%Y-%m"))
            new = not os.path.exists(path)
            with open(path, "a", newline="") as f:
                wtr = csv.writer(f)
                if new:
                    wtr.writerow(["time", "id", "name", "label", "on", "power_w", "voltage", "current", "weight", "on_min_today"])
                wtr.writerow([v["at"], d["id"], d["name"], v["label"], int(on), v["power_w"], volt, cur, weight, b.get("electricityOfDay")])
        except OSError:
            pass
        with self.lock:
            self.plugs[d["id"]] = v

    def plugs_payload(self):
        with self.lock:
            out = [dict(v) for v in self.plugs.values()]
        t = time.time()
        for p in out:
            c = self._plug_kwh.get(p["id"])
            if not c or t - c[0] > 60:
                c = (t, plug_today_kwh(p["id"]))
                self._plug_kwh[p["id"]] = c
            p["today_kwh"] = c[1]
        return sorted(out, key=lambda p: p["label"])

    def lock_now(self, dev_id=None):
        """画面の「施錠」ボタンから。施錠だけを送る（解錠はこの画面からはできない）。
        dev_id を省くと、玄関のロックすべて（ツインロックなら上下とも）を施錠する。"""
        tok, sec = load_keys()
        if not tok:
            raise RuntimeError("SwitchBot のキーが設定されていません")
        with self.lock:
            locks = [d for d in self.devices if is_lock(d["type"])]
            states = {k: v.get("state") for k, v in self.locks.items()}
        if dev_id:
            locks = [x for x in locks if x["id"] == dev_id]
        if not locks:
            raise RuntimeError("ロックが見つかりません")
        # ツインロックは親機に送れば両方動くので、親機を先に
        locks.sort(key=lambda x: 0 if x.get("master") else 1)
        sent, errors = 0, []

        def reread():
            for d in locks:
                try:
                    self._read_lock(d, tok, sec)
                except Exception:
                    pass

        for i, d in enumerate(locks):
            if i and sent:
                time.sleep(4)          # 親機の動作でもう片方も閉まったかを確かめてから
                reread()
                with self.lock:
                    states = {k: v.get("state") for k, v in self.locks.items()}
            if states.get(d["id"]) == "locked" and not dev_id:
                continue
            try:
                _post("/devices/%s/commands" % d["id"], tok, sec,
                      {"command": "lock", "parameter": "default", "commandType": "command"})
                sent += 1
                print("画面から施錠しました:", d["name"], flush=True)
            except Exception as e:
                errors.append("%s: %s" % (d["name"], e))
        if not sent and errors:
            raise RuntimeError(" / ".join(errors))
        for wait in (3, 5, 8):          # 施錠が終わるまで少し待って状態を読み直す
            time.sleep(wait)
            reread()
            with self.lock:
                if all((self.locks.get(d["id"]) or {}).get("state") == "locked" for d in locks):
                    break
        with self.lock:
            out = [dict(self.locks.get(d["id"]) or {}) for d in locks]
        return {"ok": True, "locks": out, "all_locked": all(x.get("state") == "locked" for x in out),
                "errors": errors}

    def loop(self):
        sensor_every = max(60, _cfg("SWITCHBOT_SENSOR_INTERVAL", 180))
        lock_every = max(30, _cfg("SWITCHBOT_LOCK_INTERVAL", 60))
        next_list = next_sensor = next_lock = next_plug = 0
        plug_every0 = max(30, _cfg("SWITCHBOT_PLUG_INTERVAL", 60))   # patch_plugs_20261114
        while True:
            tok, sec = load_keys()
            self.configured = bool(tok)
            if not tok:
                time.sleep(60)
                continue
            now = time.time()
            try:
                if now >= next_list:
                    self._refresh_list(tok, sec)
                    next_list = now + 3600   # 1 時間ごとに機器一覧を読み直す（新しいプラグミニを自動で見つける）
                with self.lock:
                    devs = list(self.devices)
                if now >= next_lock:
                    for d in devs:
                        if is_lock(d["type"]):
                            self._read_lock(d, tok, sec)
                    next_lock = now + lock_every
                if now >= next_plug:
                    for d in devs:
                        if is_plug(d["type"]):
                            try:
                                self._read_plug(d, tok, sec)
                            except Exception as e:  # noqa: BLE001
                                print("プラグミニ取得失敗:", d["name"], e, flush=True)
                    # 台数が増えても API の 1 日 10,000 回をこえないよう、3 台目からは 1 台あたり 30 秒ずつ間隔をのばす
                    n_plug = sum(1 for d in devs if is_plug(d["type"]))
                    next_plug = now + max(plug_every0, 30 * n_plug)
                if now >= next_sensor:
                    for d in devs:
                        if is_sensor(d["type"]):
                            self._read_sensor(d, tok, sec)
                    next_sensor = now + sensor_every
                self.error = None
                self.updated = _now()
            except Exception as e:
                self.error = str(e)
                print("SwitchBot 取得失敗:", e, flush=True)
                time.sleep(120)
                continue
            time.sleep(5)

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
        return self

    # ---- 画面用
    def payload(self):
        order = list((_cfg("SWITCHBOT_ROOMS", {}) or {}).keys())
        names = _cfg("SWITCHBOT_ROOMS", {}) or {}
        with self.lock:
            rooms = [dict(v, room=names.get(v["name"], v["name"])) for v in self.sensors.values()]
            locks = [dict(v) for v in self.locks.values()]
        rooms.sort(key=lambda r: (order.index(r["name"]) if r["name"] in order else len(order),
                                  r["type"] == "WoIOSensor", r["room"]))
        return {"configured": self.configured, "error": self.error, "updated": self.updated,
                "rooms": rooms, "locks": sorted(locks, key=lambda x: x["name"])}
