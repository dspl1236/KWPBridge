"""Wire-level tests for the KWP1281 handler against a fake ECU on a fake
K-line.

Modelled on the bench session of 2026-12-02 (FT232R KKL cable, Bosch
ME7.5 answering KW 1281 at address 0x01): 5-baud init with 7 data bits and
odd parity, sync 55 01 8A, complement of key byte 2, then blocks whose
bytes are each acknowledged with their complement and end in 0x03.  The
fake echoes every byte the tester sends, as the single-wire K-line does.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from kwpbridge import protocol as proto
from kwpbridge.constants import (
    ADDR_ENGINE, ADDR_INSTRUMENTS, CABLE_FTDI, BLK_ACK, BLK_READ_GROUP,
    BLK_MEAS_VALUE, BLK_READ_DTC, BLK_DTC_RESP, BLK_ID, BLK_ETX, BLK_END,
)
from kwpbridge.protocol import KWP1281, KWPError

# first byte carries bit 7 as the bench ME7.5 sends it (B0 = '0' | 0x80)
IDENT = [b"\xb06A906032BT ", b"1.8L R4/5VT     G   ", b"0001", b"\x00:\xad05"]
GROUP1 = [0x01, 0xC8, 0x00, 0x05, 0x0A, 0x34, 0x14, 0x64, 0x80, 0x10, 0xFF, 0x36]


def init_levels(addr: int) -> list[bool]:
    """break_condition values a correct 7O1 init sets for ``addr``."""
    bits = [(addr >> i) & 1 for i in range(7)]
    parity = 1 - (sum(bits) & 1)
    return [lvl == 0 for lvl in [0] + bits + [parity] + [1]] + [False]


class FakeECU:
    """Fake serial port with a KWP1281 ECU on the far end.

    Tester bytes are echoed (``echo``), then handled: during an ECU block
    the byte must be the complement of the last byte the ECU sent; between
    blocks the bytes form the tester's block, each answered with its
    complement, and the whole block is answered after the 0x03.
    """

    answers_at = {ADDR_ENGINE}
    echo = True
    faults: list[tuple[int, int, int]] = []     # (hi, lo, status)
    ident = IDENT
    keys = bytes([0x01, 0x8A])                   # what the 5-baud init answers

    def __init__(self, *a, **kw):
        self.is_open = True
        self.timeout = kw.get("timeout", 1.0)
        self.break_log: list[bool] = []
        self.tester_blocks: list[tuple[int, int, list[int]]] = []
        self._rx = b""              # bytes waiting for the tester to read
        self._deferred = b""        # sync bytes, delivered on the next read
        self._sending: list[int] = []   # rest of the ECU block being sent
        self._await: int | None = None  # byte whose complement we expect
        self._inbuf: list[int] = []     # tester block under construction
        self._phase = "idle"            # idle -> init -> ident -> cmd
        self._ident_i = 0
        self._counter = 0

    # pyserial surface --------------------------------------------------
    @property
    def break_condition(self):
        return self.break_log[-1] if self.break_log else False

    @break_condition.setter
    def break_condition(self, level):
        self.break_log.append(bool(level))
        # init complete: 10 bit levels then the final release
        if len(self.break_log) == 11 and not level:
            addr = self._decode_addr()
            if addr in self.answers_at:
                # the real ECU answers 60-300 ms later, after the tester has
                # flushed the stray byte the break produced on RX
                self._deferred = b"\x55" + self.keys
                self._phase = "init"

    receiver = "7O1"    # "8N1": Bosch ME7 style, 8 bits compared, parity ignored

    def _decode_addr(self):
        lv = [0 if b else 1 for b in self.break_log[:10]]
        if lv[0] != 0 or lv[9] != 1:
            return None
        if self.receiver == "8N1":
            return sum(b << i for i, b in enumerate(lv[1:9]))     # whole byte, bit 7 included
        bits = lv[1:8]
        if (sum(bits) + lv[8]) % 2 != 1:
            return None                     # bad parity
        return sum(b << i for i, b in enumerate(bits))

    def reset_input_buffer(self):
        self._rx = b""

    def flush(self):
        pass

    def read(self, n=1):
        if not self._rx and self._deferred:
            self._rx, self._deferred = self._deferred, b""
        out, self._rx = self._rx[:n], self._rx[n:]
        return out

    def close(self):
        self.is_open = False

    # ECU behaviour -----------------------------------------------------
    def write(self, data):
        for v in bytes(data):
            if self.echo:
                self._rx += bytes([v])
            self._on_byte(v)

    def _on_byte(self, v):
        if self._phase == "init":
            assert v == (~0x8A & 0xFF), f"expected ~KB2, got {v:02X}"
            self._phase = "ident"
            self._start_block(BLK_ID, list(self.ident[0]))
            self._ident_i = 1
            return
        if self._await is not None:
            assert v == (~self._await & 0xFF), \
                f"expected complement of {self._await:02X}, got {v:02X}"
            self._await = None
            self._push_next()
            return
        # tester block byte
        self._inbuf.append(v)
        if len(self._inbuf) >= 1 and len(self._inbuf) == self._inbuf[0] + 1:
            assert v == BLK_ETX, f"block end was {v:02X}"
            self._handle_tester_block()
            self._inbuf = []
        else:
            self._rx += bytes([~v & 0xFF])

    def _start_block(self, title, data):
        self._counter = (self._counter + 1) & 0xFF
        self._sending = [3 + len(data), self._counter, title, *data, BLK_ETX]
        self._push_next()

    def _push_next(self):
        if not self._sending:
            return
        b = self._sending.pop(0)
        self._rx += bytes([b])
        self._await = None if b == BLK_ETX and not self._sending else b

    def _handle_tester_block(self):
        length, counter, title, *data = self._inbuf[:-1]
        self.tester_blocks.append((counter, title, data))
        assert counter == (self._counter + 1) & 0xFF, "counter out of step"
        self._counter = counter
        if title == BLK_ACK and self._phase == "ident":
            if self._ident_i < len(self.ident):
                self._start_block(BLK_ID, list(self.ident[self._ident_i]))
                self._ident_i += 1
            else:
                self._phase = "cmd"
                self._start_block(BLK_ACK, [])
        elif title == BLK_READ_GROUP:
            self._start_block(BLK_MEAS_VALUE, GROUP1 if data == [1] else [0x01, 0x00, 0x00])
        elif title == BLK_READ_DTC:
            self._fault_i = 0
            self._next_fault()
        elif title == BLK_ACK and getattr(self, "_fault_i", None) is not None:
            self._next_fault()
        elif title == BLK_ACK:
            self._start_block(BLK_ACK, [])
        elif title == BLK_END:
            pass
        else:
            self._start_block(0x0A, [])          # NAK

    def _next_fault(self):
        if self._fault_i < len(self.faults):
            hi, lo, st = self.faults[self._fault_i]
            self._fault_i += 1
            self._start_block(BLK_DTC_RESP, [hi, lo, st])
        else:
            self._fault_i = None
            self._start_block(BLK_ACK, [])


@pytest.fixture
def ecu(monkeypatch):
    created = []

    def install(cls=FakeECU, **attrs):
        for k, v in attrs.items():
            setattr(FakeECU, k, v)

        def factory(*a, **kw):
            e = cls(*a, **kw)
            created.append(e)
            return e
        monkeypatch.setattr(proto.serial, "Serial", factory)
        return created

    monkeypatch.setattr(proto.time, "sleep", lambda s: None)
    clock = [0.0]

    def tick():
        clock[0] += 0.1
        return clock[0]
    monkeypatch.setattr(proto.time, "monotonic", tick)
    yield install
    FakeECU.answers_at = {ADDR_ENGINE}
    FakeECU.echo = True
    FakeECU.faults = []
    FakeECU.ident = IDENT
    FakeECU.keys = bytes([0x01, 0x8A])


class TestSlowInit:

    def test_address_is_7o1(self, ecu):
        ports = ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        assert ports[0].break_log == init_levels(ADDR_ENGINE)
        kwp.disconnect()

    def test_odd_parity_for_0x17(self, ecu):
        ports = ecu(answers_at={ADDR_INSTRUMENTS})
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect(ADDR_INSTRUMENTS)
        levels = init_levels(ADDR_INSTRUMENTS)
        assert levels[8] is False            # 0x17 has four 1s -> parity bit 1 (line high)
        assert ports[0].break_log == levels
        kwp.disconnect()

    def test_key_bytes_and_keyword(self, ecu):
        ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        assert kwp.key_bytes == (0x01, 0x8A)
        assert kwp.keyword == 1281
        kwp.disconnect()

    def test_no_answer(self, ecu):
        ports = ecu(answers_at=set())
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        with pytest.raises(KWPError):
            kwp.connect()
        assert ports[0].is_open is False

    def test_kwp2000_key_bytes_are_refused(self, ecu):
        """Stock ME7.5 8E0909518AK: 5-baud init at 0x01 answers EF 8F."""
        ports = ecu(keys=bytes([0xEF, 0x8F]))
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        with pytest.raises(KWPError) as ei:
            kwp.connect()
        assert "KW 2031" in str(ei.value) and "kwp2000" in str(ei.value)
        assert ports[0].is_open is False
        # no ~KB2 was sent to an ECU we are not going to talk KW1281 to
        assert all(len(w) != 1 for w in getattr(ports[0], "writes", []))

    def test_port_not_reopened(self, ecu):
        """Reopening after the init would lose the sync byte."""
        ports = ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        assert len(ports) == 1
        kwp.disconnect()


class TestBlocks:

    def test_identification(self, ecu):
        ports = ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        ident = kwp.connect()
        assert ident.part_number == "06A906032BT"      # bit 7 of 'B0' dropped
        assert ident.component == "1.8L R4/5VT     G"
        assert ident.extra == ["0001", "\x00:-05"]
        # one ACK per ident block, counters 2, 4, 6, 8
        acks = [(c, t) for c, t, _ in ports[0].tester_blocks if t == BLK_ACK]
        assert acks == [(2, BLK_ACK), (4, BLK_ACK), (6, BLK_ACK), (8, BLK_ACK)]
        kwp.disconnect()

    def test_read_group(self, ecu):
        ports = ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        blk = kwp.read_group(1)
        assert [(c.formula, c.raw_a, c.raw_b) for c in blk.cells] == [
            (0x01, 0xC8, 0x00), (0x05, 0x0A, 0x34), (0x14, 0x64, 0x80), (0x10, 0xFF, 0x36)]
        assert ports[0].tester_blocks[-1] == (0x0A, BLK_READ_GROUP, [1])
        kwp.disconnect()

    def test_read_faults_acks_between_blocks(self, ecu):
        ecu(faults=[(0x01, 0x2C, 0x23), (0x43, 0x21, 0x35)])
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        faults = kwp.read_faults()
        assert [(f.code, f.status) for f in faults] == [(0x012C, 0x23), (0x4321, 0x35)]
        kwp.disconnect()

    def test_no_faults(self, ecu):
        ecu(faults=[(0xFF, 0xFF, 0x88)])
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        assert kwp.read_faults() == []
        kwp.disconnect()

    def test_keep_alive(self, ecu):
        ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        kwp.keep_alive()
        assert kwp.connected
        kwp.disconnect()

    def test_adapter_without_echo(self, ecu):
        ecu(echo=False)
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        ident = kwp.connect()
        assert ident.part_number == "06A906032BT"
        assert kwp.read_group(1).cells[0].raw_a == 0xC8
        kwp.disconnect()

    def test_disconnect_sends_end_block(self, ecu):
        ports = ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        kwp.disconnect()
        assert ports[0].tester_blocks[-1][1] == BLK_END
        assert ports[0].is_open is False


class TestAddressFraming:
    """7O1 stays the default; 8N1 for the Bosch ME7 receiver (NefMoto#125)."""

    def test_frames(self):
        from kwpbridge.protocol import address_frame
        assert address_frame(0x01, "7O1") == address_frame(0x01, "8N1")      # odd 1-count: same
        seven, eight = address_frame(0x33, "7O1"), address_frame(0x33, "8N1")
        assert seven[8] == 1 and eight[8] == 0                              # bit 7: parity vs 0
        assert sum(b << i for i, b in enumerate(eight[1:9])) == 0x33
        with pytest.raises(ValueError):
            address_frame(0x91, "8N1")
        with pytest.raises(ValueError):
            address_frame(0x01, "7E1")

    def test_default_unchanged(self, ecu):
        ports = ecu()
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI)
        assert kwp.address_framing == "7O1"
        kwp.connect()
        assert ports[0].break_log == init_levels(ADDR_ENGINE)
        kwp.disconnect()

    def test_me7_receiver_needs_8n1_at_0x11(self, ecu, monkeypatch):
        monkeypatch.setattr(FakeECU, "receiver", "8N1")
        ecu(answers_at={0x11})
        with pytest.raises(Exception):
            KWP1281("COMX", cable_type=CABLE_FTDI).connect(0x11)           # 7O1 sends 0x91
        ecu(answers_at={0x11})
        kwp = KWP1281("COMX", cable_type=CABLE_FTDI, address_framing="8N1")
        kwp.connect(0x11)
        kwp.disconnect()

    def test_bad_framing_refused(self):
        with pytest.raises(ValueError):
            KWP1281("COMX", address_framing="7N1")
