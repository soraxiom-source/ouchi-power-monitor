import datetime as dt
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import remo_logic as rl  # noqa: E402

# /1/appliances の応答を模したもの（エアコンとスマートメーター）
SAMPLE = json.dumps([
    {"id": "a1", "type": "AC", "nickname": "エアコン", "smart_meter": None,
     "signals": [{"id": "s", "name": "on", "image": "ico_on"}],
     "settings": {"temp": "26", "mode": "cool"}},
    {"id": "m1", "type": "EL_SMART_METER", "nickname": "スマートメーター",
     "smart_meter": {"echonetlite_properties": [
         {"name": "coefficient", "epc": 211, "val": "1", "updated_at": "2026-11-05T06:00:00Z"},
         {"name": "cumulative_electric_energy_effective_digits", "epc": 215, "val": "6", "updated_at": "x"},
         {"name": "normal_direction_cumulative_electric_energy", "epc": 224, "val": "512667", "updated_at": "x"},
         {"name": "cumulative_electric_energy_unit", "epc": 225, "val": "1", "updated_at": "x"},
         {"name": "reverse_direction_cumulative_electric_energy", "epc": 227, "val": "12", "updated_at": "x"},
         {"name": "measured_instantaneous", "epc": 231, "val": "512", "updated_at": "x"},
     ]}},
], ensure_ascii=False).encode()


def test_extract_and_parse():
    props = rl.extract_properties(SAMPLE)
    assert props[231] == "512"
    r = rl.parse_reading(props)
    assert r.power_w == 512
    assert r.import_kwh == pytest.approx(51266.7)   # 512667 × 係数1 × 0.1
    assert r.export_kwh == pytest.approx(1.2)
    assert r.wrap_kwh == pytest.approx(100000.0)    # 10^6 × 0.1


def test_no_smart_meter():
    with pytest.raises(rl.NoSmartMeter):
        rl.extract_properties(b'[{"type":"AC","smart_meter":null}]')


def test_negative_power_when_selling():
    r = rl.parse_reading({231: str(0x100000000 - 300)})
    assert r.power_w == -300
    assert rl.parse_reading({231: "-300"}).power_w == -300


def test_unit_and_coefficient():
    r = rl.parse_reading({211: "10", 225: "2", 224: "1234"})
    assert r.import_kwh == pytest.approx(123.4)    # 1234 × 10 × 0.01


def test_kwh_delta_wraps():
    assert rl.kwh_delta(99999.0, 1.5, wrap=100000.0) == pytest.approx(2.5)
    assert rl.kwh_delta(10.0, 12.25) == pytest.approx(2.25)
    assert rl.kwh_delta(None, 1.0) is None


def test_level_hysteresis():
    c = rl.LevelClassifier([500, 1500, 3000], hysteresis=50)
    assert c.update(300) == 0
    assert c.update(520) == 0      # 境目+50 に届かない
    assert c.update(560) == 1
    assert c.update(480) == 1      # 境目-50 より上なので下がらない
    assert c.update(440) == 0
    assert c.update(5000) == 3     # 一気に上がる


def test_alarm_confirm_and_cooldown():
    a = rl.Alarm(2400, confirm=2, cooldown_s=600)
    assert a.update(2500, 0) is False      # 1 回目はまだ
    assert a.update(2600, 60) is True      # 2 回連続で発報
    assert a.update(2700, 120) is False    # 発報中は繰り返さない
    a.update(1000, 180)                    # 解除
    a.update(2500, 240)
    assert a.update(2500, 300) is False    # クールダウン中
    a.update(1000, 700)
    a.update(2500, 900)
    assert a.update(2500, 960) is True     # クールダウン後は再発報


def test_alarm_spike_does_not_fire():
    a = rl.Alarm(2400, confirm=2)
    assert a.update(3000, 0) is False
    assert a.update(800, 60) is False
    assert a.update(3000, 120) is False


def test_away_usage():
    w = rl.AwayUsageWatch(800, minutes=15)
    assert w.update(1000, None, 0) is False       # センサーなしなら何もしない
    assert w.update(1000, False, 0) is False
    assert w.update(1000, False, 899) is False
    assert w.update(1000, False, 900) is True
    assert w.update(1000, False, 1000) is False   # 一度だけ
    assert w.update(1000, True, 1100) is False    # 帰宅でリセット


def test_history_buckets():
    h = rl.History(bucket_s=300, size=3)
    for t, p in [(0, 100), (60, 300), (300, 500), (600, 0), (900, 10), (1200, 20)]:
        h.add(t, p)
    pts = h.series()
    assert pts[0] == (300, 500)          # size=3 なので古い点は落ちる
    assert pts[-1] == (1200, 20)
    assert len(h.points) == 3


def test_daily_energy():
    d = rl.DailyEnergy()
    assert d.update("2026-11-05", 100.0) is True
    assert d.update("2026-11-05", 101.0) is False
    assert d.today(103.5) == pytest.approx(3.5)
    assert d.update("2026-11-06", 104.0) is True


def test_pacer():
    p = rl.PollPacer(5)
    assert p.base == 15                   # 下限
    p = rl.PollPacer(60, max_s=900)
    assert p.on_failure() == 120
    assert p.on_failure(rate_limited=True) == 480
    assert p.on_failure(rate_limited=True) == 900
    assert p.on_success() == 60
    assert p.on_failure(retry_after="300") == 300


def test_contract_alarm():
    assert rl.contract_alarm_w(30) == 2400
    assert rl.contract_alarm_w(40, 0.9) == 3600


def test_sparkline():
    assert "<svg" in rl.sparkline_svg([(0, 100), (300, 400)])
    assert "<svg" not in rl.sparkline_svg([(0, 100)])
    svg = rl.sparkline_svg([(0, 500), (60, -800)], left_label="12:00", right_label="12:01")
    assert "売電" in svg and "12:01" in svg and "-800W" in svg
    zoom = rl.sparkline_svg([(0, 405), (60, 420)], zero_based=False)
    assert "462W" in zoom and "362W" in zoom   # 小さな変化を拡大（幅100W）


def test_daily_usage_from_log():
    import mac_monitor as mm
    J = mm.JST
    rows = [
        (dt.datetime(2026, 11, 4, 0, 5, tzinfo=J), 300, 100.0),
        (dt.datetime(2026, 11, 4, 23, 59, tzinfo=J), 300, 108.0),
        (dt.datetime(2026, 11, 5, 0, 1, tzinfo=J), 300, 108.1),
        (dt.datetime(2026, 11, 5, 12, 0, tzinfo=J), 300, 112.0),
    ]
    out = mm.daily_usage(rows)
    assert out[0] == ("2026-11-04", pytest.approx(8.0))
    assert out[1] == ("2026-11-05", pytest.approx(4.0))   # 前日最後の値から
