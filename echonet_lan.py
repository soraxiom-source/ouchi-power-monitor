"""家の LAN にある蓄電池の装置（オムロン PCS-RP1A）から ECHONET Lite で直接読む（読むだけ）。

Remo E は「外部機器」の発電を拾わないので、装置の分電盤メータリング（028701）の
チャンネル 1 の瞬時電力（EPC 0xBE、双方向）を外部機器として読む。値がマイナスのとき発電。
"""
import socket
import struct
import time

PORT = 3610
SEOJ = bytes([0x05, 0xFF, 0x01])

SOLAR = (0x02, 0x79, 0x1F)
BATTERY = (0x02, 0x7D, 0x1F)
METERING = (0x02, 0x87, 0x01)
MCAST = "224.0.23.0"
NODE = (0x0E, 0xF0, 0x01)
REDISCOVER_S = 300  # 装置を探し直すのは 5 分に 1 回まで（装置に問い合わせを浴びせないため）
NA = (0x7FFFFFFE, 0x7FFFFFFF, 0xFFFFFFFE, 0x80000000)


def s32(b):
    v = struct.unpack(">I", b)[0]
    if v in NA or v == 0x7FFFFFFE:
        return None
    return v - (1 << 32) if v >= 1 << 31 else v


AIRCON = (0x01, 0x30, 0x01)
AC_MODES = {0x40: "その他", 0x41: "自動", 0x42: "冷房", 0x43: "暖房", 0x44: "除湿", 0x45: "送風"}


def parse_aircon(p):
    """エアコン（0130）の 動作状態 80 / 消費電力 84 / 運転モード B0 / 設定温度 B3 / 室温 BB / 外気温 BE。"""
    def b1(e):
        v = p.get(e)
        return v[0] if v else None

    def temp(e, signed=True):
        v = b1(e)
        if v is None or v in (0x7E, 0x7F, 0x80, 0xFD, 0xFE, 0xFF):
            return None
        return v - 256 if signed and v >= 128 else v
    on = b1(0x80)
    w = p.get(0x84)
    watts = struct.unpack(">H", w)[0] if w and len(w) == 2 else None
    return {"on": None if on is None else on == 0x30, "mode": AC_MODES.get(b1(0xB0)),
            "set_c": temp(0xB3, False), "room_c": temp(0xBB), "out_c": temp(0xBE),
            "power_w": watts if watts is not None and watts < 0xFFFD else None,
            "total_kwh": _ac_kwh(p.get(0x85))}


def _ac_kwh(c):
    """エアコンの積算消費電力量（EPC 0x85、0.001kWh 単位）"""
    if not c or len(c) != 4:
        return None
    v = struct.unpack(">I", c)[0]
    return None if v >= 0xFFFFFFFD else round(v / 1000.0, 3)


def parse_channels(v, size=4):
    """BE / BA などの「開始ch, ch数, 値…」リスト → [値 or None]。"""
    if not v or len(v) < 2:
        return []
    n = v[1]
    out = []
    for i in range(n):
        b = v[2 + i * size:2 + (i + 1) * size]
        if len(b) < size:
            break
        out.append(s32(b) if size == 4 else None)
    return out


def parse_channels_pair(v):
    """BA（積算・双方向）: ch ごとに 正方向 4 バイト + 逆方向 4 バイト。"""
    if not v or len(v) < 2:
        return []
    out = []
    for i in range(v[1]):
        b = v[2 + i * 8:2 + (i + 1) * 8]
        if len(b) < 8:
            break
        out.append((s32(b[:4]), s32(b[4:])))
    return out


class Reader:
    def __init__(self, ip, timeout=2.0):
        self.ip = ip
        self.timeout = timeout
        self.tid = 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        except (AttributeError, OSError):
            pass
        self.sock.bind(("", PORT))
        try:
            mreq = socket.inet_aton(MCAST) + socket.inet_aton("0.0.0.0")
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError:
            pass
        self.last_discover = 0.0

    def _collect(self, tid, wait):
        """wait 秒のあいだ、TID が合う応答を [(ip, データ)] で集める"""
        out = []
        end = time.time() + wait
        while time.time() < end:
            self.sock.settimeout(max(0.05, end - time.time()))
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                break
            if len(data) >= 12 and data[2:4] == tid:
                out.append((addr[0], data))
        return out

    def discover(self, wait=3.0):
        """装置の IP は DHCP で変わることがあるので探す。まずマルチキャストでノードの機器一覧（0xD6）を聞き、
        蓄電池（027D）を持つ機器を選ぶ。この装置は機器一覧にあまり答えないので、答えが無ければ同じネットの
        各 IP に分電盤メータリングの動作状態（0x80）を 1 回ずつ聞く。今の IP が候補にあればそれを優先する。"""
        self.last_discover = time.time()
        self.tid = (self.tid + 1) & 0xFFFF
        tid = struct.pack(">H", self.tid)
        self.sock.sendto(bytes([0x10, 0x81]) + tid + SEOJ + bytes(NODE) + bytes([0x62, 1, 0xD6, 0]), (MCAST, PORT))
        found = []
        for ip, data in self._collect(tid, wait):
            i = 12
            for _ in range(data[11]):
                epc, pdc = data[i], data[i + 1]
                v = data[i + 2:i + 2 + pdc]
                i += 2 + pdc
                if epc == 0xD6 and v:
                    objs = [tuple(v[1 + k * 3:4 + k * 3]) for k in range(v[0])]
                    if any(o[:2] == BATTERY[:2] for o in objs) and ip not in found:
                        found.append(ip)
        if not found:
            try:
                me = socket.gethostbyname(socket.gethostname())
            except OSError:
                me = self.ip or ""
            base = (self.ip or me).rsplit(".", 1)[0] + "."
            self.tid = (self.tid + 1) & 0xFFFF
            tid = struct.pack(">H", self.tid)
            req = bytes([0x10, 0x81]) + tid + SEOJ + bytes(METERING) + bytes([0x62, 1, 0x80, 0])
            for k in range(1, 255):
                try:
                    self.sock.sendto(req, (base + str(k), PORT))
                except OSError:
                    pass
                if k % 16 == 0:
                    time.sleep(0.05)
            found = [ip for ip, data in self._collect(tid, wait) if tuple(data[4:7]) == METERING]
        if self.ip in found:
            return self.ip
        return found[0] if found else None

    def follow(self):
        """応答が無いとき装置を探し直す（5 分に 1 回まで）。IP が変わっていたら True"""
        if time.time() - self.last_discover < REDISCOVER_S:
            return False
        ip = self.discover()
        if ip and ip != self.ip:
            self.ip = ip
            return True
        return False

    def get(self, eoj, epcs):
        return self.get_at(self.ip, eoj, epcs)

    def get_at(self, ip, eoj, epcs):
        """ip の機器に読み取りを送る（蓄電池の装置以外、エアコンなどにも同じソケットで聞く）。patch_features_20261107"""
        self.tid = (self.tid + 1) & 0xFFFF
        req = bytes([0x10, 0x81]) + struct.pack(">H", self.tid) + SEOJ + bytes(eoj) + bytes([0x62, len(epcs)])
        for e in epcs:
            req += bytes([e, 0])
        self.sock.sendto(req, (ip, PORT))
        end = time.time() + self.timeout
        while time.time() < end:
            self.sock.settimeout(max(0.05, end - time.time()))
            try:
                data, addr = self.sock.recvfrom(4096)
            except socket.timeout:
                break
            if addr[0] != ip or len(data) < 12 or data[2:4] != req[2:4]:
                continue
            props, i = {}, 12
            for _ in range(data[11]):
                epc, pdc = data[i], data[i + 1]
                props[epc] = data[i + 2:i + 2 + pdc]
                i += 2 + pdc
            return props
        raise TimeoutError("ECHONET Lite の応答がありません（%s）" % ip)

    def read_all(self):
        try:
            return self._read_all()
        except TimeoutError:
            if self.follow():
                return self._read_all()
            raise

    def _read_all(self):
        """太陽光・蓄電池・分電盤計測（買電/売電）・外部機器をまとめて読む。

        戻り値の solar / battery / dist は home_energy の parse_* と同じ形。
        """
        import home_energy as he
        hexmap = lambda d: {k: v.hex() for k, v in d.items()}
        m = self.get(METERING, [0xBE, 0xBA, 0xC0, 0xC1, 0xC2, 0xC6])
        sol = self.get(SOLAR, [0xE0, 0xE1])
        bat = self.get(BATTERY, [0xD3, 0xE4, 0xE2, 0xA0, 0xA8, 0xA9, 0xDA, 0xCF])
        rated = self._rated()  # patch_rated_20261107
        w = parse_channels(m.get(0xBE))
        cum = parse_channels_pair(m.get(0xBA))
        unit = {0: 1, 1: 0.1, 2: 0.01, 3: 0.001, 4: 0.0001}.get((m.get(0xC2) or b"\x03")[0], 0.001)
        ext = w[0] if w else None
        return {
            "solar": dict(he.parse_solar(hexmap(sol)), **rated["solar"]),
            "battery": dict(he.parse_battery(hexmap(bat)), **rated["battery"]),
            "dist": he.parse_dist(hexmap(m)),
            "external_w": None if ext is None else -ext,
            "external_gen_kwh": None if not cum or cum[0][1] is None else round(cum[0][1] * unit, 3),
        }

    def _rated(self):
        """太陽光の定格発電出力(E8)・蓄電池の定格容量(D0)・健全度(E5)・最大充放電(EB/EC)。変わらない値なので 1 時間に 1 回だけ読む。"""
        import time as _t
        c = getattr(self, "_rated_cache", None)
        if c and _t.time() - c[0] < 3600:
            return c[1]
        u = lambda v: int.from_bytes(v, "big") if v else None
        out = {"solar": {}, "battery": {}}
        try:
            s = self.get(SOLAR, [0xE8, 0xE9])
            out["solar"] = {k: u(s.get(e)) for k, e in (("rated_w", 0xE8), ("rated_selfrun_w", 0xE9)) if s.get(e)}
            b = self.get(BATTERY, [0xD0, 0xE5, 0xEB, 0xEC, 0xA1])
            out["battery"] = {k: u(b.get(e)) for k, e in (("rated_wh", 0xD0), ("soh", 0xE5), ("charge_max_w", 0xEB),
                                                        ("discharge_max_w", 0xEC), ("discharge_capacity_wh", 0xA1)) if b.get(e)}
        except Exception:
            return c[1] if c else out
        self._rated_cache = (_t.time(), out)
        return out

    def read_aircon(self, ip):
        return parse_aircon(self.get_at(ip, AIRCON, [0x80, 0x84, 0x85, 0xB0, 0xB3, 0xBB, 0xBE]))  # patch_compare_20261107

    def read(self):
        """{external_w, external_kwh_gen, solar_w, battery_w, soc}"""
        m = self.get(METERING, [0xBE, 0xBA, 0xC2])
        w = parse_channels(m.get(0xBE))
        cum = parse_channels_pair(m.get(0xBA))
        unit = {0: 1, 1: 0.1, 2: 0.01, 3: 0.001, 4: 0.0001}.get((m.get(0xC2) or b"\x03")[0], 0.001)
        ext = w[0] if w else None
        out = {"external_w": None if ext is None else -ext,   # 発電をプラスにする
               "external_gen_kwh": None if not cum or cum[0][1] is None else round(cum[0][1] * unit, 3)}
        try:
            s = self.get(SOLAR, [0xE0])
            out["solar_w"] = struct.unpack(">H", s[0xE0])[0] if 0xE0 in s else None
            b = self.get(BATTERY, [0xD3, 0xE4])
            out["battery_w"] = s32(b[0xD3]) if 0xD3 in b else None
            out["soc"] = b[0xE4][0] if 0xE4 in b else None
        except TimeoutError:
            pass
        return out
