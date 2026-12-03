# MH-ET LIVE / Waveshare 2.13inch e-Paper (B) V4 (Black/White/Red) Driver
# Resolution: 128 x 250

from machine import Pin
import time

EPD_WIDTH  = 128
EPD_HEIGHT = 250

class EPD:
    def __init__(self, spi, cs, dc, rst, busy):
        self.spi = spi
        self.cs = cs
        self.dc = dc
        self.rst = rst
        self.busy = busy
        self.width = EPD_WIDTH
        self.height = EPD_HEIGHT

    def send_command(self, command):
        self.dc.value(0)
        self.cs.value(0)
        self.spi.write(bytearray([command]))
        self.cs.value(1)

    def send_data(self, data):
        self.dc.value(1)
        self.cs.value(0)
        self.spi.write(bytearray([data]))
        self.cs.value(1)

    def wait_until_idle(self):
        # 1: Busy (書き込み中), 0: Idle (準備完了)
        print(f"[EPD] BUSYピンの確認中... 現在値: {self.busy.value()}")
        timeout = 300  # 3色の全面書き換え(約25秒)より少し長く、最大30秒まで待機（BUSY が 1 のまま戻らないことがあるので長くしすぎない）
        while self.busy.value() == 1:
            time.sleep_ms(100)
            timeout -= 1
            if timeout <= 0:
                print("[EPD] 警告: BUSYピンの解除タイムアウト")
                break
        print(f"[EPD] BUSY解除確認。 現在値: {self.busy.value()}")

    def reset(self):
        self.rst.value(0)
        time.sleep_ms(200)
        self.rst.value(1)
        time.sleep_ms(200)

    def set_windows(self, x_start, y_start, x_end, y_end):
        self.send_command(0x44) # SET_RAM_X_ADDRESS_START_END_POSITION
        self.send_data((x_start >> 3) & 0xFF)
        self.send_data((x_end >> 3) & 0xFF)
        
        self.send_command(0x45) # SET_RAM_Y_ADDRESS_START_END_POSITION
        self.send_data(y_start & 0xFF)
        self.send_data((y_start >> 8) & 0xFF)
        self.send_data(y_end & 0xFF)
        self.send_data((y_end >> 8) & 0xFF)

    def set_cursor(self, x, y):
        self.send_command(0x4E) # SET_RAM_X_ADDRESS_COUNTER
        self.send_data((x >> 3) & 0xFF)
        
        self.send_command(0x4F) # SET_RAM_Y_ADDRESS_COUNTER
        self.send_data(y & 0xFF)
        self.send_data((y >> 8) & 0xFF)

    def init(self):
        self.reset()
        
        self.wait_until_idle()
        self.send_command(0x12) # ソフトウェアリセット (SWRESET)
        self.wait_until_idle()
        
        self.send_command(0x01) # Driver Output Control
        self.send_data((EPD_HEIGHT - 1) & 0xFF)
        self.send_data(((EPD_HEIGHT - 1) >> 8) & 0xFF)
        self.send_data(0x00)
        
        self.send_command(0x11) # Data Entry Mode Setting
        self.send_data(0x03)    # X increment, Y increment
        
        self.set_windows(0, 0, self.width - 1, self.height - 1)
        self.set_cursor(0, 0)
        
        self.send_command(0x3C) # Border Waveform
        self.send_data(0x05)
        
        self.send_command(0x18) # 温度センサーの読み取り設定
        self.send_data(0x80)
        
        self.send_command(0x21) # Display Update Control 1
        self.send_data(0x80)
        self.send_data(0x80)
        
        self.wait_until_idle()
        
        return 0

    def display(self, black_buffer, red_buffer):
        """
        黒バッファと赤バッファのデータを転送し、画面をリフレッシュします。
        """
        # 1. 黒データの送信 (0x24 RAM)
        if black_buffer is not None:
            self.set_cursor(0, 0)
            self.send_command(0x24)
            for i in range(len(black_buffer)):
                self.send_data(black_buffer[i])
            time.sleep_ms(2)
                
        # 2. 赤データの送信 (0x26 RAM) - V4では反転不要でそのまま送ります
        if red_buffer is not None:
            self.set_cursor(0, 0)
            self.send_command(0x26)
            for i in range(len(red_buffer)):
                self.send_data(red_buffer[i])
                
        # 3. 画面リフレッシュの実行
        self.send_command(0x20) # Master Activation
        time.sleep_ms(100)
        self.wait_until_idle()

    def clear(self):
        """
        画面全体を白色にクリアします。
        """
        buf_size = self.width * self.height // 8
        
        # 黒RAM(0x24)を 0xFF (白) で埋める
        self.set_cursor(0, 0)
        self.send_command(0x24)
        for _ in range(buf_size):
            self.send_data(0xFF)
            
        # 赤RAM(0x26)も 0xFF (白) で埋める
        self.set_cursor(0, 0)
        self.send_command(0x26)
        for _ in range(buf_size):
            self.send_data(0xFF)
            
        # 画面リフレッシュ
        self.send_command(0x20)
        time.sleep_ms(100)
        self.wait_until_idle()

    def sleep(self):
        """
        モジュールをディープスリープモードに移行させます。
        """
        self.send_command(0x10) # Deep Sleep Mode
        self.send_data(0x01)    # Mode 1
        time.sleep_ms(100)
