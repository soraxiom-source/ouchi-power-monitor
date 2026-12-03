#!/usr/bin/env python3
"""家の LAN にある ECHONET Lite 機器を探して、太陽光・蓄電池・分電盤などの値を読むだけの調査ツール。

  python3 tools/echonet_scan.py            # 探して結果を log/echonet_scan.json に保存

読むだけ（Get / 0x62）で、機器の設定は一切変えない。標準ライブラリのみ。
"""
import json
import os
import socket
import struct
import sys
import time

PORT = 3610
MCAST = "224.0.23.0"
NAMES = {
    (0x02, 0x79): "太陽光発電", (0x02, 0x7D): "蓄電池", (0x02, 0x87): "分電盤メータリング",
    (0x02, 0x88): "スマートメーター", (0x02, 0x6B): "給湯器（エコキュート）", (0x02, 0x7E): "EV充放電器",
    (0x02, 0xA5): "マルチ入力PCS", (0x02, 0x7C): "燃料電池", (0x02, 0xA3): "照明", (0x01, 0x30): "エアコン",
    (0x0E, 0xF0): "ノード",
}
SEOJ = bytes([0x05, 0xFF, 0x01])  # コントローラ
_tid = 0


def frame(deoj, esv, epcs):
    global _tid
    _tid = (_tid + 1) & 0xFFFF
    b = bytes([0x10, 0x81]) + struct.pack(">H", _tid) + SEOJ + bytes(deoj) + bytes([esv, len(epcs)])
    for e in epcs:
        b += bytes([e, 0])
    return b


def parse(data):
    if len(data) < 12 or data[0] != 0x10 or data[1] != 0x81:
        return None
    seoj = tuple(data[4:7])
    esv, opc = data[10], data[11]
    i, props = 12, {}
    for _ in range(opc):
        if i + 2 > len(data):
            break
        epc, pdc = data[i], data[i + 1]
        props[epc] = data[i + 2:i + 2 + pdc]
        i += 2 + pdc
    return seoj, esv, props


def recv_all(sock, wait):
    out = []
    end = time.time() + wait
    while time.time() < end:
        sock.settimeout(max(0.05, end - time.time()))
        try:
            data, addr = sock.recvfrom(4096)
        except socket.timeout:
            break
        p = parse(data)
        if p:
            out.append((addr[0], p))
    return out


def get_map(props, epc):
    """プロパティマップ（0x9F など）→ EPC の一覧。"""
    v = props.get(epc)
    if not v:
        return []
    n = v[0]
    if n < 16:
        return list(v[1:1 + n])
    res = []
    for i in range(16):
        for bit in range(8):
            if i + 1 < len(v) and v[i + 1] >> bit & 1:
                res.append(0x80 + bit * 16 + i)
    return sorted(res)


def main():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except (AttributeError, OSError):
        pass
    s.bind(("", PORT))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(MCAST) + socket.inet_aton("0.0.0.0"))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)

    print("家の中の ECHONET Lite 機器を探しています（5 秒）…", flush=True)
    s.sendto(frame((0x0E, 0xF0, 0x01), 0x62, [0xD6]), (MCAST, PORT))
    nodes = {}
    for ip, (seoj, esv, props) in recv_all(s, 5):
        v = props.get(0xD6)
        if v:
            objs = [tuple(v[1 + 3 * k:4 + 3 * k]) for k in range(v[0])]
            nodes.setdefault(ip, set()).update(objs)
    if not nodes:
        print("見つかりませんでした（ルーターがマルチキャストを通さない、または機器が LAN 公開していない）。")

    result = []
    for ip, objs in sorted(nodes.items()):
        for eoj in sorted(objs):
            name = NAMES.get(eoj[:2], "クラス %02X%02X" % eoj[:2])
            s.sendto(frame(eoj, 0x62, [0x9F, 0x8A, 0x8C]), (ip, PORT))
            got = [p for a, p in recv_all(s, 1.5) if a == ip and p[0] == eoj]
            base = got[0][2] if got else {}
            epcs = [e for e in get_map(base, 0x9F) if e not in (0x9D, 0x9E, 0x9F)]
            values = {}
            for k in range(0, len(epcs), 10):
                s.sendto(frame(eoj, 0x62, epcs[k:k + 10]), (ip, PORT))
                for a, (se, esv, pr) in recv_all(s, 1.5):
                    if a == ip and se == eoj:
                        values.update({"%02X" % e: v.hex() for e, v in pr.items() if v})
            maker = base.get(0x8A, b"").hex()
            model = base.get(0x8C, b"").decode("ascii", "replace").strip("\x00 ")
            print("%-15s %s%02X  %s  メーカー %s %s  値 %d 個" % (ip, "%02X%02X" % eoj[:2], eoj[2], name, maker, model, len(values)))
            result.append({"ip": ip, "eoj": "%02X%02X%02X" % eoj, "name": name, "maker": maker, "model": model, "values": values})
    os.makedirs(os.path.join(here, "log"), exist_ok=True)
    path = os.path.join(here, "log", "echonet_scan.json")
    with open(path, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=1)
    print("保存しました:", path)


if __name__ == "__main__":
    sys.exit(main())
