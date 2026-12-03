"""テレビ（Chromecast 内蔵）の状態を家の中で聞く（標準ライブラリだけ、読むだけ）。
Cast の仕組み（TLS 8009 番）で受信機の状態（GET_STATUS）を聞き、
  isStandBy / isActiveInput（テレビの電源・入力の目安）と、起動中のアプリ・音量を返す。
mac_monitor から watch(log_dir) を別スレッドで動かし、30 秒ごとに log/tv.json を更新する。
"""
import json
import os
import socket
import ssl
import struct
import threading
import time

PORT = 8009
NS_CONN = "urn:x-cast:com.google.cast.tp.connection"
NS_RECV = "urn:x-cast:com.google.cast.receiver"
IDLE_APPS = {"Backdrop", "E8C28D3C"}   # 待ち受け画面（何も見ていない）

_state = {"tvs": []}
_lock = threading.Lock()


def _varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def _msg(ns, payload, src="sender-0", dst="receiver-0"):
    def s(field, v):
        v = v.encode()
        return _varint(field << 3 | 2) + _varint(len(v)) + v
    body = (_varint(1 << 3) + _varint(0) + s(2, src) + s(3, dst) + s(4, ns)
            + _varint(5 << 3) + _varint(0) + s(6, json.dumps(payload)))
    return struct.pack(">I", len(body)) + body


def _parse(body):
    i, f = 0, {}
    while i < len(body):
        key, sh = 0, 0
        while True:
            b = body[i]; i += 1
            key |= (b & 0x7F) << sh; sh += 7
            if not b & 0x80:
                break
        field, wt = key >> 3, key & 7
        if wt == 0:
            v, sh = 0, 0
            while True:
                b = body[i]; i += 1
                v |= (b & 0x7F) << sh; sh += 7
                if not b & 0x80:
                    break
        elif wt == 2:
            ln, sh = 0, 0
            while True:
                b = body[i]; i += 1
                ln |= (b & 0x7F) << sh; sh += 7
                if not b & 0x80:
                    break
            v = body[i:i + ln]; i += ln
        else:
            break
        f[field] = v
    return f


def _recv(sock):
    head = b""
    while len(head) < 4:
        c = sock.recv(4 - len(head))
        if not c:
            raise ConnectionError("切れました")
        head += c
    n = struct.unpack(">I", head)[0]
    body = b""
    while len(body) < n:
        c = sock.recv(n - len(body))
        if not c:
            raise ConnectionError("切れました")
        body += c
    return _parse(body)


def status(ip, timeout=5):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE   # Cast 機器は自己署名
    raw = socket.create_connection((ip, PORT), timeout=timeout)
    s = ctx.wrap_socket(raw)
    try:
        s.sendall(_msg(NS_CONN, {"type": "CONNECT"}))
        s.sendall(_msg(NS_RECV, {"type": "GET_STATUS", "requestId": 1}))
        end = time.time() + timeout
        while time.time() < end:
            m = _recv(s)
            if m.get(4, b"").decode() != NS_RECV:
                continue
            p = json.loads(m.get(6, b"{}").decode("utf-8", "replace"))
            if p.get("type") != "RECEIVER_STATUS":
                continue
            st = p.get("status", {})
            apps = st.get("applications") or []
            app = next((a for a in apps if a.get("appId") not in IDLE_APPS and a.get("displayName") not in IDLE_APPS), None)
            vol = st.get("volume") or {}
            standby, active = st.get("isStandBy"), st.get("isActiveInput")
            if standby is True:
                on = False
            elif standby is False or active is True or app:
                on = True
            else:
                on = None   # この機器は電源の状態を教えてくれない
            return {"ip": ip, "on": on, "standby": standby, "active_input": active,
                    "app": app.get("displayName") if app else None, "title": (app or {}).get("statusText"),
                    "volume": round(vol["level"] * 100) if isinstance(vol.get("level"), (int, float)) else None,
                    "muted": vol.get("muted"), "raw_apps": [a.get("displayName") for a in apps]}
        raise TimeoutError("返事がありません")
    finally:
        try:
            s.sendall(_msg(NS_CONN, {"type": "CLOSE"}))
        except OSError:
            pass
        s.close()


def tv_ips(log_dir):
    """config.TV_IPS {ip: 名前} があればそれ、無ければ log/lan_scan.json の _googlecast で名前に「テレビ/TV」を含むもの。"""
    try:
        import config
        v = getattr(config, "TV_IPS", None)
        if v:
            return dict(v)
    except Exception:
        pass
    out = {}
    try:
        with open(os.path.join(log_dir, "lan_scan.json")) as f:
            for d in json.load(f).get("devices", []):
                m = d.get("mdns") or {}
                fn = (m.get("txt") or {}).get("fn") or ""
                md = (m.get("txt") or {}).get("md") or ""
                if "_googlecast._tcp" in (m.get("services") or []) and ("テレビ" in fn or "TV" in fn.upper() or "TV" in md.upper()):
                    out[d["ip"]] = fn or "テレビ"
    except (OSError, ValueError):
        pass
    return out or {"192.168.1.20": "テレビ"}


def payload():
    with _lock:
        return dict(_state)


def watch(log_dir, every=30):
    last_on = {}
    while True:
        tvs = []
        for ip, name in tv_ips(log_dir).items():
            t = time.strftime("%Y-%m-%dT%H:%M:%S")
            try:
                v = status(ip)
            except Exception as e:
                v = {"ip": ip, "on": None, "error": str(e)}
            v.update(name=name, at=t)
            if v.get("on") is not None:
                if last_on.get(ip, (None,))[0] != v["on"]:
                    last_on[ip] = (v["on"], t)
                v["since"] = last_on[ip][1]
            tvs.append(v)
        with _lock:
            _state["tvs"] = tvs
        try:
            with open(os.path.join(log_dir, "tv.json"), "w") as f:
                json.dump(_state, f, ensure_ascii=False, indent=1)
        except OSError:
            pass
        time.sleep(every)


def start(log_dir):
    threading.Thread(target=watch, args=(log_dir,), daemon=True).start()


if __name__ == "__main__":
    import sys
    print(json.dumps(status(sys.argv[1] if len(sys.argv) > 1 else "192.168.1.20"), ensure_ascii=False, indent=1))
