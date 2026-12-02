"""
KWP1281 measuring block value decode formulas.

Each measuring block cell is three bytes: a formula byte and two data bytes
A and B.  The formula byte selects how (A, B) become a value with a unit.
This is the standard KW1281 formula table as documented across the VAG
diagnostic community (VAG-COM/VCDS label files, Blafusel, kw1281 projects);
the implementation here is our own.

Bench check 2026-12-02, Bosch ME7.5 over KW1281, engine off:
  group 1: 01 C8 00 -> 0 rpm         05 0A 34 -> -48 °C (open sensor floor)
           14 64 80 -> 0.0 %          10 FF 36 -> 00110110 (flags)
  group 4: 15 46 C4 -> 13.7 V (battery on the bench)
So formulas 1, 5, 16, 20 and 21 are verified against a real ECU; the rest
is the community table and has not been checked here.

Formula table: key = formula byte, value = FormulaEntry(name, fn(A,B), unit, fmt)
``fn`` may return a number or, for text-valued formulas, a (value, text) pair.
"""

from typing import Callable, NamedTuple, Union

Result = Union[float, tuple[float, str]]


class FormulaEntry(NamedTuple):
    name:    str
    fn:      Callable[[int, int], Result]
    unit:    str
    fmt:     str = "{:.1f}"   # display format string


def _bits(a, b):
    return float(b), (f"{b & a:08b}" if a else f"{b:08b}")


def _cold_warm(a, b):
    return float(b), ("COLD" if b == 0 else "WARM")


def _chars(a, b):
    return float(a * 256 + b), chr(a) + chr(b)


def _first_second(a, b):
    return float(b), ("1st" if b < a else "2nd")


def _mmss(a, b):
    return float(a * 60 + b), f"{a}:{b:02d}"


def _div(n, d):
    return n / d if d else 0.0


FORMULA: dict[int, FormulaEntry] = {
    1:  FormulaEntry("Engine speed",          lambda a, b: 0.2 * a * b,                  "rpm",   "{:.0f}"),
    2:  FormulaEntry("Load / duty",           lambda a, b: a * 0.002 * b,                "%",     "{:.1f}"),
    3:  FormulaEntry("Angle",                 lambda a, b: 0.002 * a * b,                "°",     "{:.1f}"),
    4:  FormulaEntry("Ignition timing",       lambda a, b: abs(b - 127) * 0.01 * a,      "° BTDC", "{:.1f}"),
    5:  FormulaEntry("Temperature",           lambda a, b: a * (b - 100) * 0.1,          "°C",    "{:.1f}"),
    6:  FormulaEntry("Voltage",               lambda a, b: 0.001 * a * b,                "V",     "{:.3f}"),
    7:  FormulaEntry("Speed",                 lambda a, b: 0.01 * a * b,                 "km/h",  "{:.0f}"),
    8:  FormulaEntry("Value x0.1",            lambda a, b: 0.1 * a * b,                  "",      "{:.1f}"),
    9:  FormulaEntry("Angle (signed)",        lambda a, b: (b - 127) * 0.02 * a,         "°",     "{:.1f}"),
    10: FormulaEntry("Cold / warm",           _cold_warm,                                "",      "{}"),
    11: FormulaEntry("Factor",                lambda a, b: 0.0001 * a * (b - 128) + 1,   "",      "{:.4f}"),
    12: FormulaEntry("Resistance",            lambda a, b: 0.001 * a * b,                "Ω",     "{:.3f}"),
    13: FormulaEntry("Distance (signed)",     lambda a, b: (b - 127) * 0.001 * a,        "mm",    "{:.3f}"),
    14: FormulaEntry("Pressure",              lambda a, b: 0.005 * a * b,                "bar",   "{:.3f}"),
    15: FormulaEntry("Time",                  lambda a, b: 0.01 * a * b,                 "ms",    "{:.2f}"),
    16: FormulaEntry("Bits",                  _bits,                                     "",      "{}"),
    17: FormulaEntry("Characters",            _chars,                                    "",      "{}"),
    18: FormulaEntry("Pressure",              lambda a, b: 0.04 * a * b,                 "mbar",  "{:.0f}"),
    19: FormulaEntry("Volume",                lambda a, b: a * b * 0.01,                 "l",     "{:.2f}"),
    20: FormulaEntry("Percent (signed)",      lambda a, b: a * (b - 128) / 128,          "%",     "{:.1f}"),
    21: FormulaEntry("Voltage",               lambda a, b: 0.001 * a * b,                "V",     "{:.2f}"),
    22: FormulaEntry("Time",                  lambda a, b: 0.001 * a * b,                "ms",    "{:.3f}"),
    23: FormulaEntry("Percent",               lambda a, b: b / 256 * a,                  "%",     "{:.1f}"),
    24: FormulaEntry("Current",               lambda a, b: 0.001 * a * b,                "A",     "{:.3f}"),
    25: FormulaEntry("Air mass",              lambda a, b: b * 1.421 + a / 182,          "g/s",   "{:.2f}"),
    26: FormulaEntry("Temperature diff",      lambda a, b: float(b - a),                 "°C",    "{:.0f}"),
    27: FormulaEntry("Angle",                 lambda a, b: abs(b - 128) * 0.01 * a,      "°",     "{:.1f}"),
    28: FormulaEntry("Difference",            lambda a, b: float(b - a),                 "",      "{:.0f}"),
    29: FormulaEntry("1st / 2nd",             _first_second,                             "",      "{}"),
    30: FormulaEntry("Time",                  lambda a, b: a * b / 12,                   "s",     "{:.1f}"),
    31: FormulaEntry("Temperature",           lambda a, b: a * b / 2560,                 "°C",    "{:.1f}"),
    33: FormulaEntry("Percent",               lambda a, b: _div(100 * b, a),             "%",     "{:.1f}"),
    34: FormulaEntry("Power (signed)",        lambda a, b: (b - 128) * 0.01 * a,         "kW",    "{:.2f}"),
    35: FormulaEntry("Flow",                  lambda a, b: 0.01 * a * b,                 "l/h",   "{:.2f}"),
    36: FormulaEntry("Distance",              lambda a, b: a * 2560 + b * 10,            "km",    "{:.0f}"),
    38: FormulaEntry("Knock retard",          lambda a, b: (b - 128) * 0.001 * a,        "° k/w", "{:.3f}"),
    39: FormulaEntry("Flow",                  lambda a, b: b / 256 * a,                  "mg/h",  "{:.1f}"),
    40: FormulaEntry("Current",               lambda a, b: b * 0.1 + 25.5 * a - 400,     "A",     "{:.1f}"),
    41: FormulaEntry("Charge",                lambda a, b: b + a * 255,                  "Ah",    "{:.0f}"),
    42: FormulaEntry("Power",                 lambda a, b: b * 0.1 + 25.5 * a - 400,     "kW",    "{:.1f}"),
    43: FormulaEntry("Voltage",               lambda a, b: b * 0.1 + 25.5 * a,           "V",     "{:.1f}"),
    44: FormulaEntry("Time mm:ss",            _mmss,                                     "",      "{}"),
    46: FormulaEntry("Knock retard",          lambda a, b: (a * b - 3200) * 0.0027,      "° k/w", "{:.2f}"),
    47: FormulaEntry("Flow (signed)",         lambda a, b: (b - 128) * a,                "mg/h",  "{:.0f}"),
    48: FormulaEntry("Count",                 lambda a, b: b + a * 255,                  "",      "{:.0f}"),
    49: FormulaEntry("Flow",                  lambda a, b: (b / 4) * a * 0.1,            "mg/h",  "{:.1f}"),
    50: FormulaEntry("Pressure (signed)",     lambda a, b: _div(b - 128, 0.01 * a),      "mbar",  "{:.0f}"),
    51: FormulaEntry("Flow (signed)",         lambda a, b: ((b - 128) / 255) * a,        "mg/h",  "{:.2f}"),
    52: FormulaEntry("Torque",                lambda a, b: b * 0.02 * a - a,             "Nm",    "{:.1f}"),
    53: FormulaEntry("Air mass (signed)",     lambda a, b: (b - 128) * 1.4222 + 0.006 * a, "g/s", "{:.2f}"),
    54: FormulaEntry("Count",                 lambda a, b: a * 256 + b,                  "",      "{:.0f}"),
    55: FormulaEntry("Time",                  lambda a, b: a * b / 200,                  "s",     "{:.2f}"),
    56: FormulaEntry("Workshop code",         lambda a, b: a * 256 + b,                  "",      "{:05.0f}"),
    57: FormulaEntry("Workshop code",         lambda a, b: a * 256 + b + 65536,          "",      "{:05.0f}"),
    59: FormulaEntry("Air mass",              lambda a, b: (a * 256 + b) / 32768,        "g/s",   "{:.4f}"),
    60: FormulaEntry("Time",                  lambda a, b: (a * 256 + b) * 0.01,         "s",     "{:.2f}"),
    61: FormulaEntry("Ratio",                 lambda a, b: _div(a - b, b) if b else float(a), "", "{:.3f}"),
    62: FormulaEntry("Conductance",           lambda a, b: 0.256 * a * b,                "S",     "{:.1f}"),
    64: FormulaEntry("Resistance",            lambda a, b: float(a + b),                 "Ω",     "{:.0f}"),
    65: FormulaEntry("Distance (signed)",     lambda a, b: 0.01 * a * (b - 127),         "mm",    "{:.2f}"),
    66: FormulaEntry("Voltage",               lambda a, b: a * b / 511.12,               "V",     "{:.2f}"),
    67: FormulaEntry("Angle",                 lambda a, b: 640 * a + b * 2.5,            "°",     "{:.1f}"),
    68: FormulaEntry("Angular rate",          lambda a, b: (256 * a + b) / 7.365,        "°/s",   "{:.2f}"),
    69: FormulaEntry("Pressure",              lambda a, b: (256 * a + b) * 0.3254,       "bar",   "{:.2f}"),
    70: FormulaEntry("Acceleration",          lambda a, b: (256 * a + b) * 0.192,        "m/s²",  "{:.2f}"),
}

# Formula bytes checked against a real ECU (see module docstring).
BENCH_VERIFIED = frozenset({1, 5, 16, 20, 21})


def decode_cell(formula: int, a: int, b: int) -> tuple[float, str, str]:
    """
    Decode a KWP1281 measuring block cell.

    Returns (value, unit, display_string).
    Falls back to the raw word for unknown formula bytes.
    """
    entry = FORMULA.get(formula)
    if entry is None:
        raw = a * 256 + b
        return float(raw), "", f"{raw} (formula=0x{formula:02X})"
    try:
        result = entry.fn(a, b)
        if isinstance(result, tuple):
            value, text = result
            return float(value), entry.unit, text
        value = float(result)
        display = entry.fmt.format(value)
        return value, entry.unit, f"{display} {entry.unit}".strip()
    except Exception:
        raw = a * 256 + b
        return float(raw), "", f"decode_err raw={raw}"
