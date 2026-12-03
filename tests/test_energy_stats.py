import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import energy_stats as es  # noqa: E402

H = 3600


def test_deltas_go_to_hour_of_later_reading():
    rows = [(0, 100.0, 50.0), (600, 100.1, 50.0), (H + 60, 100.4, 50.2)]
    out = es.hourly_energy(rows)
    assert out[0][0] == pytest.approx(0.1)
    assert out[H] == [pytest.approx(0.3), pytest.approx(0.2)]


def test_gap_is_spread_over_hours():
    rows = [(0, 10.0, 0.0), (3 * H, 13.0, 0.0)]  # 3 時間寝ていた
    out = es.hourly_energy(rows)
    assert [round(out[h][0], 3) for h in (0, H, 2 * H)] == [1.0, 1.0, 1.0]


def test_very_long_gap_is_dropped():
    rows = [(0, 10.0, 0.0), (10 * 86400, 200.0, 0.0)]
    assert es.hourly_energy(rows) == {}


def test_wrap_and_missing():
    rows = [(0, 99999.9, None), (60, 0.2, None), (120, None, None), (180, 0.3, None)]
    out = es.hourly_energy(rows, wrap_import=100000.0)
    assert out[0][0] == pytest.approx(0.4)


def test_sum_range():
    hourly = {0: [1.0, 0.5], H: [2.0, 0.0], 2 * H: [4.0, 1.0]}
    assert es.sum_range(hourly, 0, 2 * H) == (3.0, 0.5)
