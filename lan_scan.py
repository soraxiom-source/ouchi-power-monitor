"""家のネットワークにつながっている機器を一覧にする（標準ライブラリだけ、読むだけ）。
mac_monitor が log/lan_scan.request を見つけたら run() して log/lan_scan.json に書く。
  - ping で 192.168.x.1〜254 を起こし、arp 表から IP と MAC
  - SSDP（テレビ・ルーター・Hue など）で機種名
  - mDNS（AirPlay・プリンター・HomeKit など）で名前とサービス
  - ECHONET Lite で家電の種類
"""
import concurrent.futures as cf
import json
import os
import re
import socket
import struct
import subprocess
import time
import urllib.request


def _my_net():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.1.1", 9))
        return s.getsockname()[0]
    finally:
        s.close()


def _ping(ip):
    subprocess.run(["ping", "-c", "1", "-t", "1", ip], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _arp():
    out = subprocess.run(["arp", "-an"], capture_output=True, text=True).stdout
    res = {}
    for m in re.finditer(r"\((\d+\.\d+\.\d+\.\d+)\) at ([0-9a-f:]+) ", out):
        mac = ":".join(x.zfill(2) for x in m.group(2).split(":"))
        res[m.group(1)] = mac
    return res


def _rdns(ip):
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return None


def _ssdp(wait=4):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.5)
    msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n").encode()
    for _ in range(2):
        s.sendto(msg, ("239.255.255.250", 1900))
    res = {}
    end = time.time() + wait
    while time.time() < end:
        try:
            data, (ip, _) = s.recvfrom(4096)
        except socket.timeout:
            continue
        h = {}
        for line in data.decode("utf-8", "replace").split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                h[k.strip().lower()] = v.strip()
        d = res.setdefault(ip, {"server": h.get("server"), "locations": set(), "st": set()})
        if h.get("location"):
            d["locations"].add(h["location"])
        if h.get("st"):
            d["st"].add(h["st"])
    s.close()
    for ip, d in res.items():
        for loc in list(d["locations"])[:3]:
            try:
                x = urllib.request.urlopen(loc, timeout=3).read(65536).decode("utf-8", "replace")
            except Exception:
                continue
            for tag in ("friendlyName", "manufacturer", "modelName", "modelNumber"):
                m = re.search(r"<%s>([^<]*)</%s>" % (tag, tag), x)
                if m and not d.get(tag):
                    d[tag] = m.group(1).strip()
        d["locations"] = sorted(d["locations"])[:3]
        d["st"] = sorted(d["st"])[:8]
    return res


# ---- mDNS（最小限の DNS 解析） ----
def _name(buf, off):
    labels, jumped, end = [], False, None
    while True:
        n = buf[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            if not jumped:
                end = off + 2
            off = ((n & 0x3F) << 8) | buf[off + 1]
            jumped = True
            continue
        labels.append(buf[off + 1:off + 1 + n].decode("utf-8", "replace"))
        off += 1 + n
    return ".".join(labels), (end if jumped else off)


def _parse(buf):
    qd, an, ns, ar = struct.unpack(">4H", buf[4:12])
    off = 12
    for _ in range(qd):
        _, off = _name(buf, off)
        off += 4
    recs = []
    for _ in range(an + ns + ar):
        nm, off = _name(buf, off)
        typ, _cls, _ttl, ln = struct.unpack(">HHIH", buf[off:off + 10])
        off += 10
        rd = buf[off:off + ln]
        val = None
        if typ == 12:
            val = _name(buf, off)[0]
        elif typ == 1 and ln == 4:
            val = socket.inet_ntoa(rd)
        elif typ == 33:
            val = _name(buf, off + 6)[0]
        elif typ == 16:
            parts, i = [], 0
            while i < len(rd):
                parts.append(rd[i + 1:i + 1 + rd[i]].decode("utf-8", "replace"))
                i += 1 + rd[i]
            val = parts
        recs.append((nm, typ, val))
        off += ln
    return recs


def _q(name, typ=12):
    b = struct.pack(">6H", 0, 0, 1, 0, 0, 0)
    for p in name.split("."):
        b += bytes([len(p.encode())]) + p.encode()
    return b + b"\0" + struct.pack(">HH", typ, 1)


def _mdns(wait=5):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.settimeout(0.5)
    dst = ("224.0.0.251", 5353)
    types = set()
    by_ip = {}
    asked = set()

    def ask(n):
        if n not in asked:
            asked.add(n)
            s.sendto(_q(n), dst)
    ask("_services._dns-sd._udp.local")
    for t in ("_airplay._tcp", "_raop._tcp", "_googlecast._tcp", "_hap._tcp", "_ipp._tcp", "_printer._tcp", "_http._tcp",
              "_companion-link._tcp", "_spotify-connect._tcp", "_matter._tcp", "_homekit._tcp", "_smb._tcp", "_device-info._tcp",
              "_sleep-proxy._udp", "_amzn-wplay._tcp", "_hue._tcp", "_viziocast._tcp", "_androidtvremote2._tcp"):
        ask(t + ".local")
    end = time.time() + wait
    srv_host, host_ip, inst_txt = {}, {}, {}
    while time.time() < end:
        try:
            data, (ip, _) = s.recvfrom(9000)
        except socket.timeout:
            continue
        try:
            recs = _parse(data)
        except Exception:
            continue
        d = by_ip.setdefault(ip, {"names": set(), "services": set(), "txt": {}})
        for nm, typ, val in recs:
            if typ == 12 and nm == "_services._dns-sd._udp.local" and val:
                types.add(val)
                ask(val)
            elif typ == 12 and val:
                d["services"].add(nm.replace(".local", ""))
                d["names"].add(val.split("._")[0])
            elif typ == 33:
                srv_host[nm] = val
                d["names"].add(nm.split("._")[0])
            elif typ == 1:
                host_ip[nm] = val
                if val == ip:
                    d["names"].add(nm)
            elif typ == 16 and isinstance(val, list):
                for kv in val:
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        if k in ("md", "model", "fn", "ty", "product", "am", "rpMd", "manufacturer", "usb_MFG", "usb_MDL") and v:
                            d["txt"][k] = v[:60]
    s.close()
    out = {}
    for ip, d in by_ip.items():
        if d["names"] or d["services"]:
            out[ip] = {"names": sorted(d["names"])[:6], "services": sorted(d["services"])[:10], "txt": d["txt"]}
    return out


EL_CLASS = {"0130": "エアコン", "0135": "空気清浄機", "026B": "給湯器（エコキュート）", "0279": "太陽光発電", "027D": "蓄電池",
            "0287": "分電盤", "0288": "スマートメーター", "0290": "照明", "0291": "照明", "05FF": "コントローラー",
            "03B7": "冷蔵庫", "03C5": "洗濯機", "03D3": "洗濯乾燥機", "0272": "電気温水器", "02A1": "EV充電器", "0602": "テレビ",
            "03B9": "IH調理器", "03B8": "電子レンジ", "0130_": ""}


def _echonet(ips=(), wait=4):
    # 3610 番は mac_monitor が使っているので空いている番号から聞く（多くの機器は聞いた番号へ答える）
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("", 0))
    s.settimeout(0.5)
    q = bytes.fromhex("10810001" + "05FF01" + "0EF001" + "62" + "01" + "D600")
    s.sendto(q, ("224.0.23.0", 3610))
    for ip in ips:   # 1 台ずつも聞く（マルチキャストに答えない機器向け）
        try:
            s.sendto(q, (ip, 3610))
        except OSError:
            pass
    res = {}
    end = time.time() + wait
    while time.time() < end:
        try:
            data, (ip, _) = s.recvfrom(1024)
        except socket.timeout:
            continue
        if len(data) > 14 and data[10] == 0x72 and data[12] == 0xD6:
            n = data[15] if len(data) > 15 else 0
            objs = [data[16 + 3 * i:19 + 3 * i].hex().upper() for i in range(n)]
            res[ip] = [EL_CLASS.get(o[:4], "クラス " + o[:4]) for o in objs]
    s.close()
    return res


def _probe_main(ips):
    """mac_monitor の 3610 番ソケット（_lan_reader）で 1 台ずつ機器一覧（0xD6）を聞く。"""
    import sys
    r = getattr(sys.modules.get("__main__"), "_lan_reader", None)
    res = {}
    if r is None:
        return {"error": "mac_monitor の LAN 読み取りが動いていません"}
    old = r.timeout
    r.timeout = 1.2
    try:
        for ip in ips:
            for eoj, epc in (((0x0E, 0xF0, 0x01), 0xD6), ((0x02, 0x6B, 0x01), 0x80)):
                try:
                    p = r.get_at(ip, eoj, [epc])
                except Exception:
                    continue
                v = p.get(epc) or b""
                if epc == 0xD6 and v:
                    res[ip] = [EL_CLASS.get(v[1 + k * 3:3 + k * 3].hex().upper(), "クラス " + v[1 + k * 3:3 + k * 3].hex().upper()) for k in range(v[0])]
                    break
                if epc == 0x80 and v:
                    res[ip] = ["給湯器（エコキュート） 動作状態 %s" % v.hex()]
            time.sleep(0.2)
    finally:
        r.timeout = old
    return res


def run(log_dir, probe=()):
    t0 = time.time()
    me = _my_net()
    base = me.rsplit(".", 1)[0]
    with cf.ThreadPoolExecutor(64) as ex:
        list(ex.map(_ping, ["%s.%d" % (base, i) for i in range(1, 255)]))
    arp = _arp()
    try:
        ssdp = _ssdp()
    except Exception as e:
        ssdp = {"error": str(e)}
    try:
        mdns = _mdns()
    except Exception as e:
        mdns = {"error": str(e)}
    try:
        el = _echonet(sorted(arp))
    except Exception as e:
        el = {"error": str(e)}
    if probe:
        try:
            for ip, v in _probe_main(probe).items():
                if ip == "error":
                    el["probe_error"] = v
                else:
                    el[ip] = v
        except Exception as e:
            el["probe_error"] = str(e)
    ips = sorted(set(arp) | {k for k in ssdp if k[0].isdigit()} | {k for k in mdns if k[0].isdigit()} | {k for k in el if k[0].isdigit()},
                 key=lambda x: tuple(int(p) for p in x.split(".")))
    ips = [i for i in ips if i.startswith(base + ".") and not i.endswith(".255") and i[0].isdigit()]
    with cf.ThreadPoolExecutor(32) as ex:
        names = dict(zip(ips, ex.map(_rdns, ips)))
    dev = [{"ip": i, "mac": arp.get(i), "rdns": names.get(i), "ssdp": ssdp.get(i), "mdns": mdns.get(i), "echonet": el.get(i),
            "me": i == me} for i in ips]
    out = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "me": me, "seconds": round(time.time() - t0, 1), "devices": dev,
           "errors": {k: v.get("error") or v.get("probe_error") for k, v in (("ssdp", ssdp), ("mdns", mdns), ("echonet", el)) if "error" in v or "probe_error" in v}}
    with open(os.path.join(log_dir, "lan_scan.json"), "w") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=list)
    return out


def ports(ip, rng=range(1, 10001), extra=(49152, 49153, 49154, 50000, 55443, 56700, 60000, 61000, 65000)):
    """ip の開いている TCP ポートを調べ、開いていれば最初の応答を少し読む（読むだけ）。"""
    def one(p):
        s = socket.socket()
        s.settimeout(0.6)
        try:
            if s.connect_ex((ip, p)) != 0:
                return None
            info = {"port": p}
            try:
                s.settimeout(1.5)
                if p in (80, 8080, 8000, 8888, 49152, 49153, 49154) or p >= 1024:
                    s.sendall(b"GET / HTTP/1.0\r\nHost: " + ip.encode() + b"\r\n\r\n")
                info["banner"] = s.recv(600).decode("latin-1")[:600]
            except Exception as e:
                info["banner_error"] = str(e)
            return info
        finally:
            s.close()
    with cf.ThreadPoolExecutor(200) as ex:
        return [x for x in ex.map(one, list(rng) + list(extra)) if x]


def udp_probe(ip):
    """よく使われる UDP（ECHONET 3610・SSDP 1900・mDNS 5353）に直接聞く。"""
    out = {}
    for port, q in ((1900, ("M-SEARCH * HTTP/1.1\r\nHOST: %s:1900\r\nMAN: \"ssdp:discover\"\r\nMX: 1\r\nST: ssdp:all\r\n\r\n" % ip).encode()),
                    (5353, _q("_services._dns-sd._udp.local"))):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(2)
        try:
            s.sendto(q, (ip, port))
            out[port] = s.recvfrom(2000)[0][:400].decode("latin-1")
        except Exception as e:
            out[port] = "応答なし (%s)" % e
        finally:
            s.close()
    return out


def watch(log_dir):
    """mac_monitor から別スレッドで呼ぶ。log/lan_scan.request があれば 1 回調べて消す。"""
    req = os.path.join(log_dir, "lan_scan.request")
    while True:
        if os.path.exists(req):
            try:
                with open(req) as f:
                    body = f.read()
                probe = [x for x in body.split() if x.count(".") == 3]
                os.remove(req)
            except OSError:
                probe, body = [], ""
            if body.startswith("selftest"):
                res = {}
                for u in ("http://127.0.0.1:8765/", "http://127.0.0.1:8765/api/ipad", "http://127.0.0.1:8765/iphone", "http://127.0.0.1:8765/settings", "http://127.0.0.1:8765/api/place", "http://127.0.0.1:8765/api/place/search?q=%E6%9D%B1%E6%B8%A9", "https://geocoding-api.open-meteo.com/v1/search?name=%E6%9D%B1%E6%B8%A9%E5%B8%82&count=5&language=ja&countryCode=JP", "https://geocoding-api.open-meteo.com/v1/search?name=%E6%9D%B1%E6%B8%A9&count=5&language=ja&countryCode=JP", "http://127.0.0.1:8765/api/place/search?q=%E6%9D%BE%E5%B1%B1", "http://127.0.0.1:8765/bill", "http://127.0.0.1:8765/api/bill", "http://127.0.0.1:8765/api/bill?which=prev", "http://127.0.0.1:8765/api/bill/meter", "http://127.0.0.1:8765/solar", "http://127.0.0.1:8765/battery", "http://127.0.0.1:8765/grid", "http://127.0.0.1:8765/use", "http://127.0.0.1:8765/rooms", "http://127.0.0.1:8765/forecast", "http://127.0.0.1:8765/api/days", "http://127.0.0.1:8765/api/rooms/history", "http://127.0.0.1:8765/api/forecast/hourly", "http://127.0.0.1:8765/api/ipad/history?span=3d"):
                    t0 = time.time()
                    try:
                        r = urllib.request.urlopen(u, timeout=10)
                        raw = r.read()
                        res[u] = {"status": r.status, "bytes": len(raw), "sec": round(time.time() - t0, 2)}
                        if "/api/place" in u or "geocoding" in u or "forecast/hourly" in u or "api/days" in u:
                            res[u]["body"] = raw.decode("utf-8", "replace")[:600]
                        if u.endswith("/api/bill"):
                            with open(os.path.join(log_dir, "api_bill.json"), "wb") as f:
                                f.write(raw)
                        if u.endswith("/api/ipad"):
                            with open(os.path.join(log_dir, "api_ipad.json"), "wb") as f:
                                f.write(raw)
                    except Exception as e:
                        res[u] = {"error": repr(e), "sec": round(time.time() - t0, 2)}
                try:
                    res["tailscale"] = subprocess.run(["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "serve", "status"], capture_output=True, text=True, timeout=10).stdout[-800:]
                except Exception as e:
                    res["tailscale"] = repr(e)
                with open(os.path.join(log_dir, "selftest.json"), "w") as f:
                    json.dump(res, f, ensure_ascii=False, indent=1)
                continue
            if body.startswith("ports"):
                try:
                    quick = body.startswith("ports-quick")
                    QP = [21, 22, 23, 53, 80, 81, 443, 554, 1883, 2020, 4433, 5000, 5353, 6668, 7000, 8000, 8008, 8009, 8080, 8443, 8554, 8800, 8883, 9999, 20002, 49152, 55443]
                    res = {ip: {"tcp": ports(ip, QP, ()) if quick else ports(ip), "udp": udp_probe(ip)} for ip in probe}
                    with open(os.path.join(log_dir, "lan_ports.json"), "w") as f:
                        json.dump(res, f, ensure_ascii=False, indent=1)
                    print("ポートを調べました:", ", ".join(probe), flush=True)
                except Exception as e:
                    print("ポートの調査に失敗:", e, flush=True)
                continue
            try:
                r = run(log_dir, probe)
                print("LAN の機器一覧を作りました: %d 台" % len(r["devices"]), flush=True)
            except Exception as e:
                print("LAN の機器一覧に失敗:", e, flush=True)
        time.sleep(20)


if __name__ == "__main__":
    import sys
    print(json.dumps(run(sys.argv[1] if len(sys.argv) > 1 else "."), ensure_ascii=False, indent=1, default=list)[:3000])
