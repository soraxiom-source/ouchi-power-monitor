import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import home_energy as he  # noqa: E402

# 作者宅の実データ（2026-11-06 0:57、夜）をもとにしたもの
SAMPLE = {"appliances": [
    {"type": "EL_POWER_DIST_METER", "nickname": "スマート分電盤", "properties": [
        {"epc": "80", "val": "30"}, {"epc": "b3", "val": "0106fffffffefffffffe"},
        {"epc": "c0", "val": "006c80a2"}, {"epc": "c1", "val": "00a58a9c"},
        {"epc": "c2", "val": "03"}, {"epc": "c6", "val": "000005c5"}]},
    {"type": "EL_SOLAR_POWER", "nickname": "太陽光", "properties": [
        {"epc": "80", "val": "30"}, {"epc": "e0", "val": "0000"}, {"epc": "e1", "val": "00e55095"}]},
    {"type": "EL_STORAGE_BATTERY", "nickname": "蓄電池", "properties": [
        {"epc": "a0", "val": "00002d23"}, {"epc": "a8", "val": "004acf2a"}, {"epc": "a9", "val": "003f1b59"},
        {"epc": "cf", "val": "44"}, {"epc": "d3", "val": "00000000"}, {"epc": "da", "val": "46"},
        {"epc": "e2", "val": "00001eab"}, {"epc": "e4", "val": "47"}]},
    {"type": "EL_SMART_METER", "nickname": "スマートメーター", "properties": [
        {"epc": "e7", "val": "000005c1"}]},
]}


def test_parse_real_sample():
    r = he.parse_echonet(SAMPLE)
    assert r["solar"] == {"power_w": 0, "total_kwh": pytest.approx(15028.373)}
    b = r["battery"]
    assert b["soc"] == 71 and b["remaining_wh"] == 7851 and b["power_w"] == 0
    assert b["mode"] == "自動" and b["status"] == "待機"
    assert b["charged_kwh"] == pytest.approx(4902.698)
    assert b["discharged_kwh"] == pytest.approx(4135.769)
    d = r["dist"]
    assert d["power_w"] == 1477
    assert d["import_kwh"] == pytest.approx(7110.818)
    assert d["export_kwh"] == pytest.approx(10848.924)


def test_battery_discharge_is_negative():
    m = he.props_map([{"epc": "d3", "val": "fffffc18"}])  # -1000W
    assert he.parse_battery(m)["power_w"] == -1000


def test_unmeasurable_values():
    m = he.props_map([{"epc": "c6", "val": "7ffffffe"}, {"epc": 0xC0, "val": "fffffffe"}])
    d = he.parse_dist(m)
    assert d["power_w"] is None and d["import_kwh"] is None


def test_home_power():
    assert he.home_power(500, 2000, 0) == 2500        # 買電500 + 発電2000
    assert he.home_power(-1500, 2000, 0) == 500       # 売電中
    assert he.home_power(0, 0, -800) == 800           # 蓄電池から放電
    assert he.home_power(300, 1000, 700) == 600       # 充電に回している分は除く
    assert he.home_power(None, 100) is None


def test_missing_devices():
    r = he.parse_echonet([])
    assert r == {"solar": None, "battery": None, "dist": None}
