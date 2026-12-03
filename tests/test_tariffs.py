import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tariffs as tf  # noqa: E402

J = tf.JST


def ep(y, m, d, h):
    return int(dt.datetime(y, m, d, h, tzinfo=J).timestamp())


def S(**kw):
    s = dict(tf.DEFAULT_SETTINGS)
    s.update(fuel_adj=0, renewable=0)
    s.update(kw)
    return s


def test_tier_plan_free_kwh_and_tiers():
    s = S(plan="otoku_e")
    # 月初に 10kWh（最低料金内）→ 0円、次に 120kWh → 残り 1kWh は最低料金内、11〜120 の 109kWh と 120〜130 の 10kWh
    c = tf.hourly_costs([(ep(2026, 12, 1, 0), 10.0), (ep(2026, 12, 1, 1), 120.0)], s)
    assert c[ep(2026, 12, 1, 0)] == 0
    assert c[ep(2026, 12, 1, 1)] == pytest.approx(109 * 31.42 + 10 * 38.04)


def test_tier_resets_each_month():
    s = S(plan="juryo_a")
    c = tf.hourly_costs([(ep(2026, 11, 30, 23), 400.0), (ep(2026, 12, 1, 0), 20.0)], s)
    assert c[ep(2026, 12, 1, 0)] == pytest.approx(9 * 31.42)


def test_adjustments_per_kwh():
    s = S(plan="otoku_e", fuel_adj=-5.22, renewable=4.18)
    c = tf.hourly_costs([(ep(2026, 12, 1, 0), 10.0)], s)
    assert c[ep(2026, 12, 1, 0)] == pytest.approx(10 * (-5.22 + 4.18))


def test_denka_e_included_then_bands():
    s = S(plan="denka_e")
    rows = [(ep(2026, 12, 7, 10), 45.0),   # 月曜 10時（平日昼間）: 40kWh 込み → 5kWh 課金
            (ep(2026, 12, 7, 23), 100.0),  # 夜間: 130kWh 込み → 0
            (ep(2026, 12, 6, 12), 40.0)]   # 日曜昼（休日）: 累計140 → 10kWh 課金
    rows.sort()
    c = tf.hourly_costs(rows, s)
    assert c[ep(2026, 12, 7, 10)] == pytest.approx(5 * 43.89)
    assert c[ep(2026, 12, 6, 12)] == 0                 # 日曜が先なので休日は 40kWh 目
    assert c[ep(2026, 12, 7, 23)] == pytest.approx(10 * 34.76)


def test_denka_discount_and_basic():
    s = S(plan="denka_e", denka_discount=10, contract_kva=12)
    assert tf.monthly_basic(s) == pytest.approx((7760.93 + 2 * 680.68) * 0.9)


def test_smart_l_bands():
    s = S(plan="smart_l")
    c = tf.hourly_costs([(ep(2026, 12, 1, 3), 1.0), (ep(2026, 12, 1, 8), 1.0), (ep(2026, 12, 1, 10), 50.0)], s)
    assert c[ep(2026, 12, 1, 3)] == pytest.approx(28.44)
    assert c[ep(2026, 12, 1, 8)] == pytest.approx(38.25)
    assert c[ep(2026, 12, 1, 10)] == pytest.approx(40 * 31.54 + 10 * 38.40)


def test_smart_h_holiday_and_season():
    s = S(plan="smart_h")
    c = tf.hourly_costs([(ep(2026, 11, 3, 10), 1.0),   # 文化の日
                         (ep(2026, 11, 4, 10), 1.0),   # 平日 その他季
                         (ep(2027, 7, 5, 10), 1.0)], s)  # 平日 夏季
    assert c[ep(2026, 11, 3, 10)] == pytest.approx(34.26)
    assert c[ep(2026, 11, 4, 10)] == pytest.approx(38.93)
    assert c[ep(2027, 7, 5, 10)] == pytest.approx(45.22)


def test_juryo_b_basic():
    assert tf.monthly_basic(S(plan="juryo_b", contract_kva=8)) == pytest.approx(444.88 * 8)
    assert tf.monthly_basic(S(plan="otoku_e")) == pytest.approx(953.13)


def test_sell_price():
    assert tf.sell_price(S(sell="fit_2025h2", sell_year=2)) == 24.0
    assert tf.sell_price(S(sell="fit_2025h2", sell_year=5)) == 8.3
    assert tf.sell_price(S(sell="sotsu_fit")) == 7.0
    assert tf.sell_price(S(sell="custom", sell_custom=17.5)) == 17.5


def test_holidays():
    assert tf.is_holiday(dt.date(2026, 12, 31))
    assert tf.is_holiday(dt.date(2026, 11, 7))      # 土曜
    assert not tf.is_holiday(dt.date(2026, 11, 5))
