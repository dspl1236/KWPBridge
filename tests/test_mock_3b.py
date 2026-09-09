"""Tests for the 3B (M2.3, 447907404AA) mock ECU and its ECUDef."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from kwpbridge.mock.ecu_3b import (
    get_group, get_group_0, get_scenario_info, SCENARIO_DURATION, ECU_PART_NUMBER,
)
from kwpbridge.ecu_defs import find_ecu_def, ECU_M23_3B


class Test3BMock:

    def test_part_number(self):
        assert ECU_PART_NUMBER == "447907404AA"

    def test_group_0_has_ten_raw_cells(self):
        cells = get_group_0(100.0)
        assert len(cells) == 10
        assert cells[2]["unit"] == "RPM" and cells[2]["value"] <= 2550
        assert 30 <= cells[9]["value"] <= 40          # ECU units: tester idle spec 35-37

    def test_any_group_number_returns_the_same_block(self):
        assert [c["value"] for c in get_group(5, 100.0)] == [c["value"] for c in get_group(0, 100.0)]

    def test_ram_window_group_100(self):
        cells = get_group(100, 100.0)
        assert len(cells) == 9
        labels = [c["label"] for c in cells]
        assert any("3Ah" in l for l in labels) and any("3Fh" in l for l in labels)
        rpm = next(c for c in cells if "3Ah" in c["label"])
        assert rpm["value"] % 40 == 0

    def test_boost_run_rpm_exceeds_group0_saturation(self):
        best = 0
        for off in range(0, int(SCENARIO_DURATION), 5):
            best = max(best, next(c["value"] for c in get_group(100, off) if "3Ah" in c["label"]))
        assert best > 2550

    def test_scenario_info(self):
        info = get_scenario_info(10.0)
        assert info["scenario"] == "Cold Start" and 0 <= info["progress"] <= 1


class Test3BEcuDef:

    def test_lookup_by_part_numbers(self):
        for pn in ("447907404AA", "447907404A", "857907404B", "895907404"):
            assert find_ecu_def(pn) is ECU_M23_3B, pn

    def test_old_dialect_fields(self):
        assert ECU_M23_3B.group_read_title == 0x12
        assert len(ECU_M23_3B.raw_groups[0]) == 10
        assert 100 in ECU_M23_3B.ram_groups
        ect = ECU_M23_3B.raw_groups[0][0]
        assert abs(ect.decode(184) - 79.8) < 0.01        # 0.7*(raw-70): tester 184-215 = warm
        assert abs(ect.decode(215) - 101.5) < 0.01

    def test_derived_ignition_matches_tester_idle(self):
        fn = ECU_M23_3B.derived[100]
        # 54h = 67, XRAM5F = 80 -> b = 67 + 47 = 114 -> 0.75 * 13 = 9.75 deg (idle spec 8-12)
        out = fn({(0, 0x54): 67, (2, 0x5F): 80})
        assert out and out[0][1] == "° BTDC" and abs(out[0][2] - 9.75) < 0.01
        assert fn({(0, 0x54): 67}) == []


class Test3BServerPlumbing:

    def test_detector_default_bauds(self):
        from kwpbridge.protocol_detect import ProtocolDetector
        d = ProtocolDetector(port="COM99")
        assert d.bauds == [10400, 9600]
        assert ProtocolDetector(port="COM99", bauds=[9600]).bauds == [9600]

    def test_server_auto_groups_flag(self):
        from kwpbridge.server import KWPServer
        assert KWPServer(serial_port="COM99")._groups_user_set is False
        assert KWPServer(serial_port="COM99", groups=[1])._groups_user_set is True
