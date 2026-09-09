"""
Mock ECU data for 447907404AA (Bosch Motronic M2.3 — Audi 200 20V turbo, 3B).
Also stands in for the RR (857907404B, UrQuattro) and S2 3B (895907404).

Traced from the 3B firmware (UrROM docs/3B_KW1281_RE.md, 2026-09-09):

  * The ECU answers KW1281 with the OLD request titles: 0x12 = group read,
    0x11 = basic setting.  Both return the same 10-byte block with title
    0xF4 whatever group number is asked for — there is only "group 000".
  * No 0xE7 formula cells exist on this ECU.  The 10 bytes come from a fixed
    RAM list in the calibration (3B 0x64C3):

      idx  source         meaning                     decode
       1   RAM 38h        coolant temperature         0.7*(raw-70) °C  (ECU formula 5, a=7, b=raw+30)
       2   RAM 3Fh        engine load (map load axis) raw
       3   RAM 3Bh        engine speed /10            raw*10 rpm (saturates 2550)
       4   XRAM 0x3F      idle stabiliser range       raw
       5   XRAM 0x4F      idle stabiliser zero point  raw
       6   XRAM 0x47      idle stabiliser load adj.   raw
       7   XRAM 0x51      idle stabiliser control     raw
       8   XRAM 0x0F      lambda control (128 = 0)    raw
       9   XRAM 0x07      lambda adaptation           raw
      10   RAM 53h        ignition timing, ECU units  = 54h*144/256; degrees need 54h & XRAM 5Fh:
                                                     0.75*|54h + max(0,127-5Fh) - 127| (ABY E7 formula)

  * Read RAM (title 0x01, data [count, page, addr]; page 0 = internal RAM)
    answers with 0xFE and up to 13 bytes.  KWPBridge polls RAM 36h..3Fh and
    53h..54h as pseudo-group 100 so a live overlay gets the unsaturated RPM
    (3Ah, ×40) and load (3Fh) in the fuel/ignition map's own axis units.

Group layout broadcast by this mock:
  Group 0   : the 10 raw cells above (values decoded as the bridge would)
  Group 100 : RAM window — UBAT 36h, IAT 37h, ECT 38h, RPM 3Ah, LOAD 3Fh,
              IGN 53h, IGN base 54h
"""

import math
import time
from dataclasses import dataclass

ECU_PART_NUMBER = "447907404AA"
ECU_COMPONENT   = "MOTOR    PMC 1"      # third ID block = "PMC " + coding number
ECU_EXTRA       = ["0261200451", "1267356462"]
FAULT_CODES     = []
WARMUP_DURATION = 120.0


@dataclass
class _SV:
    rpm:     float   # rpm
    ect:     float   # °C
    iat:     float   # °C
    load:    float   # raw map-load units (14..190 on the 3B axis)
    timing:  float   # °BTDC
    lam:     float   # lambda control raw (128 = centre)
    iac:     float   # idle stabiliser duty raw
    batt:    float   # V


_COLD  = _SV(rpm=900,  ect=15, iat=12, load=40,  timing=6,  lam=128, iac=150, batt=14.1)
_IDLE  = _SV(rpm=800,  ect=90, iat=32, load=24,  timing=10, lam=131, iac=120, batt=14.0)
_CRUISE= _SV(rpm=3000, ect=92, iat=36, load=90,  timing=28, lam=126, iac=0,   batt=13.9)
_BOOST = _SV(rpm=5800, ect=95, iat=48, load=185, timing=17, lam=110, iac=0,   batt=13.7)
_DECEL = _SV(rpm=2400, ect=92, iat=38, load=14,  timing=8,  lam=140, iac=0,   batt=14.1)


class _Scenario:
    def __init__(self, name, duration, start, end, osc=None):
        self.name, self.duration, self.start, self.end = name, float(duration), start, end
        self.osc = osc or {}


SCENARIOS = [
    _Scenario("Cold Start", 60, _COLD,   _IDLE,   osc={"rpm": (60, 0.9), "lam": (6, 0.6)}),
    _Scenario("Warm Idle",  60, _IDLE,   _IDLE,   osc={"rpm": (20, 1.4), "lam": (4, 0.8)}),
    _Scenario("Cruise",     60, _CRUISE, _CRUISE, osc={"rpm": (80, 3.0), "load": (6, 2.5)}),
    _Scenario("Boost Run",  45, _CRUISE, _BOOST,  osc={"rpm": (40, 0.4)}),
    _Scenario("Decel",      30, _BOOST,  _DECEL,  osc={"rpm": (90, 0.6), "lam": (8, 0.5)}),
]
SCENARIO_DURATION = sum(s.duration for s in SCENARIOS)


def _lerp(a, b, t):
    return a + (b - a) * max(0.0, min(1.0, t))


def _resolve(engine_t: float):
    t_loop = engine_t % SCENARIO_DURATION
    offset = 0.0
    for sc in SCENARIOS:
        if t_loop < offset + sc.duration:
            p = (t_loop - offset) / sc.duration
            s, e = sc.start, sc.end
            sv = _SV(**{k: _lerp(getattr(s, k), getattr(e, k), p) for k in _SV.__dataclass_fields__})
            for fld, (amp, period) in sc.osc.items():
                setattr(sv, fld, getattr(sv, fld) + amp * math.sin(2 * math.pi * engine_t / period))
            return sv, sc, p
        offset += sc.duration
    return SCENARIOS[-1].end, SCENARIOS[-1], 1.0


def _cell(idx, value, unit, label, raw=None):
    disp = f"{value:.1f} {unit}".strip() if unit else f"{value:.0f}"
    return {"index": idx, "formula": 0x00, "value": round(value, 3), "unit": unit,
            "display": disp, "label": label, "raw": raw}


# raw encodings of the firmware (ECU's own KW1281 formulas, see ecu_defs ECU_M23_3B)
def _ect_raw(c):   return int(max(0, min(255, round(c / 0.7 + 70))))
def _rpm10(rpm):   return int(min(255, rpm / 10))
def _rpm40(rpm):   return int(min(255, rpm / 40))
XRAM_5F_IDLE = 80          # correction term seen by the ABY formula; ~80 reproduces
                           # the tester's idle 53h = 35..37 for 8..12 deg BTDC
def _ign54_raw(deg):       # deg = 0.75*|54h + (127-5F) - 127|  ->  54h = 127 - (127-5F) - deg/0.75
    return int(max(0, min(255, round(XRAM_5F_IDLE - deg / 0.75))))
def _ign53_raw(deg):       # 53h = 54h * 144/256
    return int(round(_ign54_raw(deg) * 144 / 256))


def get_group(group: int, t: float = None, warmup_start: float = None) -> list[dict]:
    if t is None:
        t = time.time()
    engine_t = (t - warmup_start) if warmup_start else t
    sv, sc, _ = _resolve(engine_t)
    sv.rpm = max(0.0, sv.rpm)

    if group == 100:      # RAM window 36h..3Fh + 53h/54h, decoded as the bridge would
        return [
            _cell(1, sv.batt,                  "V",      "Battery voltage (36h)",     int(sv.batt / 0.068)),
            _cell(2, sv.iat,                   "°C",     "Intake air temp (37h)",     _ect_raw(sv.iat)),
            _cell(3, sv.ect,                   "°C",     "Coolant temp (38h)",        _ect_raw(sv.ect)),
            _cell(4, _rpm40(sv.rpm) * 40.0,    "RPM",    "Engine speed (3Ah ×40)",    _rpm40(sv.rpm)),
            _cell(5, sv.load,                  "",       "Engine load (3Fh)",         int(sv.load)),
            _cell(6, float(_ign53_raw(sv.timing)), "", "Ignition 53h (raw)",            _ign53_raw(sv.timing)),
            _cell(7, float(_ign54_raw(sv.timing)), "", "Ignition base 54h (raw)",       _ign54_raw(sv.timing)),
            _cell(8, float(XRAM_5F_IDLE),          "", "Ignition corr XRAM 5Fh (raw)",  XRAM_5F_IDLE),
            _cell(9, sv.timing,                    "° BTDC", "Ignition timing (computed)"),
        ]
    # group 0 (and any other number: the ECU always answers with the same block)
    return [
        _cell(1,  sv.ect,                 "°C",     "Coolant temperature",      _ect_raw(sv.ect)),
        _cell(2,  sv.load,                "",       "Engine load",              int(sv.load)),
        _cell(3,  _rpm10(sv.rpm) * 10.0,  "RPM",    "Engine speed (/10, max 2550)", _rpm10(sv.rpm)),
        _cell(4,  sv.iac,                 "",       "Idle stabiliser range",    int(sv.iac)),
        _cell(5,  100.0,                  "",       "Idle stabiliser zero point", 100),
        _cell(6,  128.0,                  "",       "Idle stabiliser load adj", 128),
        _cell(7,  sv.iac * 0.4,           "",       "Idle stabiliser control",  int(sv.iac * 0.4)),
        _cell(8,  sv.lam,                 "",       "Lambda control (128 = 0)", int(sv.lam)),
        _cell(9,  126.0,                  "",       "Lambda adaptation",        126),
        _cell(10, float(_ign53_raw(sv.timing)), "", "Ignition timing (53h, ECU units)", _ign53_raw(sv.timing)),
    ]


def get_group_0(t: float = None, warmup_start: float = None) -> list[dict]:
    return get_group(0, t, warmup_start)


def get_scenario_info(t: float = None, warmup_start: float = None) -> dict:
    if t is None:
        t = time.time()
    engine_t = (t - warmup_start) if warmup_start else t
    _, sc, p = _resolve(engine_t)
    return {"scenario": sc.name, "progress": p,
            "loop_time": engine_t % SCENARIO_DURATION, "loop_total": SCENARIO_DURATION}
