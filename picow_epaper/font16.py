# font16.py: Pico W 用 16x16 日本語フォント描画ライブラリ
# 二分探索を使用して font16.bin から文字を高速に検索・描画します。

FONT_FILE = "font16.bin"

def draw_char_with_file(fb, char, x, y, f, num_chars, color=1, rotation=0):
    code = ord(char)
    
    # 二分探索で文字コードのエントリーを検索
    low = 0
    high = num_chars - 1
    target_idx = -1
    
    while low <= high:
        mid = (low + high) // 2
        f.seek(2 + mid * 4)
        entry = f.read(4)
        if len(entry) < 4:
            break
        char_code = (entry[0] << 8) | entry[1]
        
        if char_code == code:
            target_idx = (entry[2] << 8) | entry[3]
            break
        elif char_code < code:
            low = mid + 1
        else:
            high = mid - 1
            
    # 見つからない場合は '?' で代替
    if target_idx == -1 and code != ord('?'):
        draw_char_with_file(fb, '?', x, y, f, num_chars, color, rotation)
        return
        
    if target_idx != -1:
        # データ開始位置へシーク (Nの2バイト + N*4のインデックス + idx*32のデータ)
        f.seek(2 + num_chars * 4 + target_idx * 32)
        buf = f.read(32)
        if len(buf) == 32:
            for row in range(16):
                row_byte_high = buf[row * 2]
                row_byte_low = buf[row * 2 + 1]
                
                for col in range(16):
                    # ビットが立っているか判定
                    is_active = False
                    if col < 8:
                        if (row_byte_high >> (7 - col)) & 1:
                            is_active = True
                    else:
                        if (row_byte_low >> (15 - col)) & 1:
                            is_active = True
                            
                    if is_active:
                        vx = x + col
                        vy = y + row
                        
                        if rotation == 1: # 左に90度回転
                            px = vy
                            py = 249 - vx
                        else: # 回転なし
                            px = vx
                            py = vy
                            
                        # 物理バッファの範囲内かチェックして描画
                        if 0 <= px < 128 and 0 <= py < 250:
                            fb.pixel(px, py, color)

def draw_string(fb, string, x, y, color=1, max_width=250, start_x=8, rotation=0):
    """
    FrameBuffer に 16x16 日本語文字列を描画します。画面端（max_width）に達した場合は自動的に折り返します。
    戻り値として、次に描画すべき Y 座標を返します。
    """
    try:
        with open(FONT_FILE, "rb") as f:
            # 収録文字数 N を取得 (2バイト)
            header = f.read(2)
            if len(header) < 2:
                return y
            num_chars = (header[0] << 8) | header[1]
            
            curr_x = x
            curr_y = y
            char_height = 16
            
            for char in string:
                code = ord(char)
                # 英数は 8px幅、その他は 16px幅
                base_width = 8 if code < 128 else 16
                # 文字同士の間に 2px のスペースを追加
                char_width = base_width + 2
                
                # 右端からはみ出る場合は自動改行 (判定は文字自体の幅を基準にする)
                if curr_x + base_width > max_width:
                    curr_x = start_x
                    curr_y += char_height + 4 # 行間 4px
                    
                # 画面下端を超える場合は描画を打ち切る
                limit_y = 128 if rotation == 1 else 250
                if curr_y + char_height > limit_y:
                    break
                    
                draw_char_with_file(fb, char, curr_x, curr_y, f, num_chars, color, rotation)
                curr_x += char_width
                
            return curr_y + char_height + 4 # 次の行の開始Y座標
    except OSError:
        # フォールバック
        try:
            fb.text(string, x, y, color)
        except Exception:
            pass
        return y + 20
