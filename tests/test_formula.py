"""Tests for KWP1281 measuring block formula decoding.

The exact cases come from the bench ME7.5 (2026-12-02, KW1281, engine off);
the rest exercise the community table.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from kwpbridge.formula import decode_cell, FORMULA, BENCH_VERIFIED


class TestBenchCells:
    """Bytes read from a real ECU and what they must decode to."""

    @pytest.mark.parametrize("cell, value, unit", [
        ((0x01, 0xC8, 0x00), 0.0,   "rpm"),   # engine speed, engine off
        ((0x05, 0x0A, 0x34), -48.0, "°C"),    # coolant / IAT, open sensor floor
        ((0x14, 0x64, 0x80), 0.0,   "%"),     # lambda control
        ((0x15, 0x46, 0xC4), 13.72, "V"),     # battery on the bench
    ])
    def test_value(self, cell, value, unit):
        v, u, _ = decode_cell(*cell)
        assert v == pytest.approx(value, abs=0.01)
        assert u == unit

    def test_flags(self):
        v, u, text = decode_cell(0x10, 0xFF, 0x36)
        assert text == "00110110" and v == 0x36

    def test_bench_set_is_in_table(self):
        assert BENCH_VERIFIED <= set(FORMULA)


class TestTable:

    def test_rpm_scaling(self):
        v, _, disp = decode_cell(1, 200, 20)          # 0.2 * 200 * 20
        assert v == 800 and disp == "800 rpm"

    def test_temperature_offset(self):
        assert decode_cell(5, 10, 190)[0] == pytest.approx(90.0)

    def test_signed_percent(self):
        assert decode_cell(20, 100, 64)[0] == pytest.approx(-50.0)
        assert decode_cell(20, 100, 255)[0] == pytest.approx(99.22, abs=0.01)

    def test_factor_lambda_style(self):
        assert decode_cell(11, 100, 128)[0] == pytest.approx(1.0)

    def test_text_formulas(self):
        assert decode_cell(10, 0, 0)[2] == "COLD"
        assert decode_cell(10, 0, 1)[2] == "WARM"
        assert decode_cell(17, ord("A"), ord("B"))[2] == "AB"
        assert decode_cell(44, 3, 7)[2] == "3:07"

    def test_divide_by_zero_guarded(self):
        for f in (33, 50, 61):
            v, _, disp = decode_cell(f, 0, 0)
            assert "decode_err" not in disp

    def test_unknown_formula_fallback(self):
        value, unit, display = decode_cell(0xAB, 0x12, 0x34)
        assert value == 0x1234 and unit == ""
        assert "formula=0xAB" in display

    def test_all_formulas_decode(self):
        for formula_id in FORMULA:
            for a, b in ((0, 0), (100, 50), (255, 255)):
                value, unit, display = decode_cell(formula_id, a, b)
                assert isinstance(value, float) and display
                assert "decode_err" not in display

    def test_old_invented_ids_are_gone(self):
        """The previous table put RPM at 8 as a 16-bit value and temperature
        at 0x12 in Kelvin; neither is KW1281."""
        assert FORMULA[8].unit == ""
        assert FORMULA[0x12].unit == "mbar"
