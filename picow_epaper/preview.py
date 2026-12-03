# preview.py: main.py と同じレイアウトを Mac 上で preview.png に描く（実機なしで確認用）
# 使い方: python3 preview.py [JSONファイル または URL]   （省略時は http://127.0.0.1:8765/api/display）
# Pillow があれば Pillow で、無ければ標準ライブラリだけで PNG を書く。
import json
import os
import struct
import sys
import time
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
os.chdir(HERE)  # font16.bin を相対パスで開くため
import main  # noqa: E402  (__name__ != "__main__" なので実機処理は走らない)

SCALE = 3
COLORS = [(255, 255, 255), (0, 0, 0), (200, 0, 0), (190, 190, 190)]


def load(arg):
    if arg and os.path.exists(arg):
        with open(arg, encoding="utf-8") as f:
            return json.load(f)
    with urllib.request.urlopen(arg or "http://127.0.0.1:8765/api/display", timeout=10) as r:
        return json.load(r)


def write_png(path, px):
    rows = b"".join(b"\0" + bytes(c for p in row for c in COLORS[p]) for row in px)
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", len(px[0]), len(px), 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def boxes(ops):
    """各命令が占める範囲 (x0, y0, x1, y1) を返す（両端含む）"""
    out = []
    for op in ops:
        if op[0] == "hl":
            out.append((op, (op[1], op[3], op[2], op[3])))
        elif op[0] == "box":
            _, x, y, w, h, _f = op
            out.append((op, (x, y, x + w - 1, y + h - 1)))
        elif op[0] == "t":
            _, x, y, s, _r, sc = op
            out.append((op, (x, y, x + main.text_width(s, sc) - 1, y + 16 * sc - 1)))
    return out


def check(ops):
    """表示範囲 (y<=121、左右 2px 余白) からのはみ出しと文字同士の重なりを表示する"""
    bs = boxes(ops)
    bad = 0
    for op, (x0, y0, x1, y1) in bs:
        if y1 >= main.VISIBLE_H:
            print("はみ出し(下):", op, "y1 =", y1); bad += 1
        if op[0] == "t" and (x0 < 2 or x1 > main.W - 3):
            print("はみ出し(左右):", op, "x =", x0, x1); bad += 1
    ts = [b for b in bs if b[0][0] == "t"]
    for i in range(len(ts)):
        for j in range(i + 1, len(ts)):
            a, b = ts[i][1], ts[j][1]
            if a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]:
                print("重なり:", ts[i][0], ts[j][0]); bad += 1
    for t, (x0, y0, x1, y1) in ts:  # 文字と線・枠
        for o, (u0, v0, u1, v1) in bs:
            if o[0] != "t" and x0 <= u1 and u0 <= x1 and y0 <= v1 and v0 <= y1:
                print("重なり(線):", t, o); bad += 1
    print("check:", "OK" if not bad else "{} 件".format(bad))


def main_():
    data = load(sys.argv[1] if len(sys.argv) > 1 else None)
    t = time.localtime()
    ops = main.build_ops(data, (t.tm_mon, t.tm_mday, t.tm_wday, t.tm_hour, t.tm_min),
                         "--err" in sys.argv)
    k = [[0] * main.W for _ in range(main.H)]
    r = [[0] * main.W for _ in range(main.H)]

    def rect(layer, x, y, w, h):
        for yy in range(max(0, y), min(main.H, y + h)):
            for xx in range(max(0, x), min(main.W, x + w)):
                (r if layer else k)[yy][xx] = 1

    main.render(ops, rect)
    check(ops)
    # 実機と同じく赤が黒より優先
    px = [[2 if r[y][x] else k[y][x] for x in range(main.W)] for y in range(main.H)]
    for y in range(main.H):  # 実機で見えない所は灰色
        for x in range(main.W):
            if (y >= main.VISIBLE_H) and px[y][x] == 0:
                px[y][x] = 3
    px = [[p for p in row for _ in range(SCALE)] for row in px for _ in range(SCALE)]
    out = os.path.join(HERE, "preview.png")
    try:
        from PIL import Image
        img = Image.new("RGB", (len(px[0]), len(px)))
        img.putdata([COLORS[p] for row in px for p in row])
        img.save(out)
    except ImportError:
        write_png(out, px)
    print("wrote", out)


if __name__ == "__main__":
    main_()
