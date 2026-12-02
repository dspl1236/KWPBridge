"""Tests for kwp2000.py — header target addressing and fast-init break handling.

Covers KWPBridge issue #1: the ISO 14230 header target used to be the engine
address regardless of connect(address), and fast init called setBreak(),
which pyserial 3.x no longer provides.
"""

import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from kwpbridge import kwp2000 as k2
from kwpbridge.constants import (
    ADDR_ENGINE, ADDR_ABS, ADDR_INSTRUMENTS, CABLE_FTDI, CABLE_ROSS_TECH,
    KWP2000_FAST_INIT_LOW_MS, KWP2000_HEADER_TARGETS, KWP2000_TESTER_ADDR,
    KWP2000_FMT_PHYSICAL, KWP2000_SESSION_TYPES, KWP2000_START_SESSION,
    KWP2000_NEG_RESPONSE, KWP2000_START_COMM,
)
from kwpbridge.kwp2000 import KWP2000, KWP2000Error

ENGINE_ONLY = {0x01: b"8D0907551M"}

# 0x1A 0x9B record of the bench ME7.5, 2026-12-02 (46 bytes after 5A 9B)
BENCH_9B = bytes.fromhex(
    "30 36 41 55 4e 49 30 33 32 42 54 20 30 30 30 31 00 00 1d 56 00 00 00 01"
    "30 35 31 2e 38 4c 20 52 34 2f 38 37 30 20 20 20 20 20 47 30 39 20")
# 0x18 00 FF 00 reply of the same ECU: 58 0B then 11 x [hi lo status]
BENCH_DTCS = bytes.fromhex(
    "02 01 34 02 03 34 02 04 34 02 64 32 06 00 68 06 00 28 06 00 64 06 87 61"
    "01 13 62 01 18 62 15 23 64")


def ident_record(part_number: bytes, component: bytes = b"1.8L R4/5VT     G   ") -> bytes:
    """Build a 46-byte 0x9B record like the bench ECU's around a part number."""
    return (part_number.ljust(12) + b"0001" + bytes.fromhex("00 00 1d 56 00 00 00 01")
            + b"05" + component.ljust(20))


class FakeSerial:
    """Scripted K-line: answers a request only when its header target is in
    ``answers``; otherwise the read times out (returns short)."""

    answers = dict(ENGINE_ONLY)   # header target -> part number
    sessions = None               # session bytes accepted by 0x10 (None: any)
    key_bytes = (0xEF, 0x8F)      # KW 2031, as seen on an ME7.5 (issue #1)
    echo = True                   # KKL cable: TX comes back on RX first

    def __init__(self, *args, **kwargs):
        self.is_open = True
        self.writes: list[bytes] = []
        self.break_log: list[bool] = []
        self.sent_breaks: list[float] = []
        self._rx = b""
        self._break = False

    # -- pyserial surface used by KWP2000 --------------------------------
    @property
    def break_condition(self) -> bool:
        return self._break

    @break_condition.setter
    def break_condition(self, level: bool):
        self._break = bool(level)
        self.break_log.append(bool(level))

    def send_break(self, duration=0.25):
        self.sent_breaks.append(duration)

    def reset_input_buffer(self):
        pass

    long_header_reply = False     # answer responses with a separate length byte

    @staticmethod
    def split(frame: bytes):
        """(tgt, sid, data) of a request in either header form."""
        fmt = frame[0]
        if fmt & 0x3F:
            n, off = fmt & 0x3F, 3
        else:
            n, off = frame[3], 4
        payload = list(frame[off:off + n])
        return frame[1], payload[0], payload[1:]

    def write(self, data: bytes):
        data = bytes(data)
        self.writes.append(data)
        tgt, sid, req = self.split(data)
        echo = data if self.echo else b""
        if tgt not in self.answers:
            self._rx = echo          # silent module: only the echo comes back
            return
        if data[0] & 0x3F == 0:      # bench ME7.5: long header -> serviceNotSupported
            payload = [KWP2000_NEG_RESPONSE, sid, 0x11]
        elif sid == KWP2000_START_COMM:
            payload = [0xC1] + list(self.key_bytes)
        elif sid == KWP2000_START_SESSION and self.sessions is not None \
                and req[0] not in self.sessions:
            payload = [KWP2000_NEG_RESPONSE, sid, 0x12]   # subFunctionNotSupported
        elif sid == 0x1A:            # readEcuIdentification
            payload = [0x5A] + req + list(ident_record(self.answers[tgt]))
        elif sid == 0x18:            # readDTCByStatus: only 00 FF 00 is taken
            if req == [0x00, 0xFF, 0x00]:
                payload = [0x58, len(BENCH_DTCS) // 3] + list(BENCH_DTCS)
            else:
                payload = [KWP2000_NEG_RESPONSE, sid, 0x12]
        else:
            payload = [sid + 0x40] + req
        if self.long_header_reply:
            frame = [KWP2000_FMT_PHYSICAL, KWP2000_TESTER_ADDR, tgt, len(payload)] + payload
        else:
            frame = [KWP2000_FMT_PHYSICAL | len(payload), KWP2000_TESTER_ADDR, tgt] + payload
        self._rx = echo + bytes(frame + [sum(frame) & 0xFF])

    def read(self, n: int) -> bytes:
        out, self._rx = self._rx[:n], self._rx[n:]
        return out

    def close(self):
        self.is_open = False


class NoBreakConditionSerial(FakeSerial):
    """A port whose break_condition cannot be set (send_break only)."""

    @FakeSerial.break_condition.setter
    def break_condition(self, level):
        raise AttributeError("break_condition unsupported")


@pytest.fixture
def fake(monkeypatch):
    """Install a fake serial.Serial inside kwp2000, skip sleeps, and reset
    the scripted answers afterwards.  Returns install(cls, answers)."""
    created: list[FakeSerial] = []

    def install(cls=FakeSerial, answers=None, sessions=None):
        FakeSerial.answers = dict(answers if answers is not None else ENGINE_ONLY)
        FakeSerial.sessions = sessions

        def factory(*a, **kw):
            s = cls(*a, **kw)
            created.append(s)
            return s
        monkeypatch.setattr(k2.serial, "Serial", factory)
        return created

    monkeypatch.setattr(k2.time, "sleep", lambda s: None)
    yield install
    FakeSerial.answers = dict(ENGINE_ONLY)
    FakeSerial.sessions = None
    FakeSerial.key_bytes = (0xEF, 0x8F)
    FakeSerial.echo = True
    FakeSerial.long_header_reply = False


def _targets(ser: FakeSerial) -> list[int]:
    return [w[1] for w in ser.writes]


def _session_bytes(ser: FakeSerial) -> list[int]:
    out = []
    for w in ser.writes:
        _, sid, data = FakeSerial.split(w)
        if sid == KWP2000_START_SESSION:
            out.append(data[0])
    return out


def _sids(ser: FakeSerial, tgt: int) -> list[int]:
    return [FakeSerial.split(w)[1] for w in ser.writes if w[1] == tgt]


class TestHeaderTarget:

    def test_default_engine(self, fake):
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        ident = kwp.connect()
        try:
            assert kwp.target == ADDR_ENGINE
            assert set(_targets(ports[0])) == {ADDR_ENGINE}
            assert ident.part_number == "8D0907551M"
        finally:
            kwp.disconnect()

    def test_frame_carries_requested_address(self, fake):
        ports = fake(answers={ADDR_INSTRUMENTS: b"8D0920900"})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect(ADDR_INSTRUMENTS)
            assert kwp.target == ADDR_INSTRUMENTS
            first = ports[0].writes[0]
            assert first[1] == ADDR_INSTRUMENTS and first[2] == KWP2000_TESTER_ADDR
            assert set(_targets(ports[0])) == {ADDR_INSTRUMENTS}
        finally:
            kwp.disconnect()

    def test_abs_falls_through_to_0x28(self, fake):
        """MK60 case: 0x03 silent, 0x28 answers (confirmed, Audi TT 8N)."""
        ports = fake(answers={0x28: b"1J0907379"})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect(ADDR_ABS)
            tg = _targets(ports[0])
            assert tg[0] == ADDR_ABS              # probed the wake address first
            assert kwp.target == 0x28
            assert set(tg[1:]) == {0x28}
            # one fast init per header target tried
            assert ports[0].break_log == [True, False, True, False]
        finally:
            kwp.disconnect()

    def test_header_targets_override(self, fake):
        ports = fake(answers={0x28: b"1J0907379"})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect(ADDR_ABS, header_targets=[0x28])
            assert _targets(ports[0])[0] == 0x28
        finally:
            kwp.disconnect()

    def test_engine_falls_through_to_0x10(self, fake):
        """ME7.5 8N0906018CB case: 0x01 silent, 0x10 answers (one car)."""
        ports = fake(answers={0x10: b"8N0906018CB"})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            ident = kwp.connect()
            tg = _targets(ports[0])
            assert tg[0] == ADDR_ENGINE          # default path unchanged
            assert kwp.target == 0x10
            assert ident.part_number == "8N0906018CB"
            # silent 0x01 got one StartCommunication and nothing else
            assert _sids(ports[0], ADDR_ENGINE) == [KWP2000_START_COMM]
            assert _sids(ports[0], 0x10)[:2] == [KWP2000_START_COMM,
                                                 KWP2000_START_SESSION]
            assert _session_bytes(ports[0])[:1] == [0x89]
        finally:
            kwp.disconnect()

    def test_no_answer_raises_and_closes_port(self, fake):
        ports = fake(answers={})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        with pytest.raises(KWP2000Error) as ei:
            kwp.connect(ADDR_ABS)
        msg = str(ei.value)
        assert "0x03" in msg and "0x28" in msg
        assert ports[0].is_open is False
        assert kwp.connected is False

    def test_mapping_table(self):
        assert KWP2000_HEADER_TARGETS[ADDR_ABS] == (ADDR_ABS, 0x28)
        assert KWP2000_HEADER_TARGETS[ADDR_ENGINE] == (ADDR_ENGINE, 0x10)
        assert ADDR_INSTRUMENTS not in KWP2000_HEADER_TARGETS

    def test_build_frame_short_header(self):
        """Length rides in the format byte; what the bench ME7.5 accepts."""
        kwp = KWP2000("COMX")
        kwp._target = 0x17
        f = kwp._build_frame(0x21, [0x01])
        assert f == bytes([0x82, 0x17, 0xF1, 0x21, 0x01, (0x82 + 0x17 + 0xF1 + 0x22) & 0xFF])
        kwp._target = 0x10
        assert kwp._build_frame(0x81) == bytes.fromhex("81 10 f1 81 03")   # bench TX

    def test_build_frame_rejects_oversize(self):
        kwp = KWP2000("COMX")
        with pytest.raises(KWP2000Error):
            kwp._build_frame(0x3B, [0] * 63)


class TestSessionType:

    def test_default_accepts_0x89(self, fake):
        ports = fake(sessions={0x89})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            assert kwp.session_type == 0x89
            assert _session_bytes(ports[0]) == [0x89]
        finally:
            kwp.disconnect()

    def test_falls_back_to_0x81_after_nrc(self, fake):
        """ME7.5 8N0906018CB accepted 0x81/0x86 (issue #1 follow-up)."""
        ports = fake(answers={0x10: b"8N0906018CB"}, sessions={0x81, 0x86})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            assert kwp.target == 0x10 and kwp.session_type == 0x81
            at_0x10 = [FakeSerial.split(w)[2][0] for w in ports[0].writes
                       if w[1] == 0x10 and FakeSerial.split(w)[1] == KWP2000_START_SESSION]
            assert at_0x10 == [0x89, 0x81]
        finally:
            kwp.disconnect()

    def test_all_rejected_raises(self, fake):
        ports = fake(sessions=set())
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        with pytest.raises(KWP2000Error) as ei:
            kwp.connect()
        assert "0x89" in str(ei.value) and "0x86" in str(ei.value)
        assert _session_bytes(ports[0])[:3] == list(KWP2000_SESSION_TYPES)
        assert ports[0].is_open is False

    def test_restart_reuses_accepted_byte(self, fake):
        ports = fake(sessions={0x86})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            n = len(ports[0].writes)
            kwp._start_session()           # what the keep-alive restart calls
            assert _session_bytes(ports[0])[-1] == 0x86
            assert len(ports[0].writes) == n + 1
        finally:
            kwp.disconnect()

    def test_session_table(self):
        assert KWP2000_SESSION_TYPES == (0x89, 0x81, 0x86)


class TestEcho:
    """Bench 2026-12-02, FT232R: every TX frame came straight back on RX and
    was taken for the ECU's reply (StartCommunication 'answered' with 81)."""

    def test_echo_is_discarded(self, fake):
        fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            ident = kwp.connect()
            assert kwp.key_bytes == (0xEF, 0x8F)
            assert ident.part_number == "8D0907551M"
        finally:
            kwp.disconnect()

    def test_silent_target_with_echo_times_out(self, fake):
        ports = fake(answers={})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        with pytest.raises(KWP2000Error) as ei:
            kwp.connect(header_targets=[ADDR_ENGINE])
        assert "Timeout" in str(ei.value)
        assert ports[0].is_open is False

    def test_adapter_without_echo(self, fake):
        FakeSerial.echo = False
        fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            ident = kwp.connect()
            assert kwp.key_bytes == (0xEF, 0x8F)
            assert ident.part_number == "8D0907551M"
            assert kwp._rx_pending == b""
        finally:
            kwp.disconnect()

    def test_read_group_after_echo(self, fake):
        fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            resp = kwp._send_request(0x3E)        # testerPresent
            assert resp == [0x7E]
        finally:
            kwp.disconnect()


class TestIdentAndFaults:

    def test_bench_record_parsed(self):
        ident = KWP2000("COMX")._parse_ecu_id([0x5A, 0x9B] + list(BENCH_9B))
        assert ident.part_number == "06AUNI032BT"
        assert ident.component == "1.8L R4/870     G09"
        assert ident.coding == "07510" and ident.wsc == "00001"
        assert ident.extra == ["0001", "05"]

    def test_stock_8e0909518ak_record(self):
        rec = bytes.fromhex(
            "38 45 30 39 30 39 35 31 38 41 4b 20 30 30 30 36 03 00 41 47 00 00 13 00"
            "00 d2 31 2e 38 4c 20 52 34 2f 35 56 54 20 20 20 20 20 47 30 31 20")
        ident = KWP2000("COMX")._parse_ecu_id([0x5A, 0x9B] + list(rec))
        assert ident.part_number == "8E0909518AK"
        assert ident.coding == "16711" and ident.wsc == "04864"
        assert ident.component == "1.8L R4/5VT     G01"
        assert ident.extra == ["0006", "00d2"]

    def test_short_record_is_bare_part_number(self):
        ident = KWP2000("COMX")._parse_ecu_id([0x5A, 0x9B] + list(b"8D0907551M "))
        assert ident.part_number == "8D0907551M"

    def test_empty_record(self):
        assert KWP2000("COMX")._parse_ecu_id([]).part_number == "UNKNOWN"

    def test_read_faults_uses_00_ff_00(self, fake):
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            faults = kwp.read_faults()
            req = [FakeSerial.split(w) for w in ports[0].writes if FakeSerial.split(w)[1] == 0x18]
            assert req[-1][2] == [0x00, 0xFF, 0x00]
            assert len(faults) == 11
            assert faults[0].code == 0x0201 and faults[0].status == 0x34
            assert faults[0].fmt == "sae" and faults[0].code_str == "P0201"
            assert faults[-1].code_str == "P1523"
        finally:
            kwp.disconnect()

    def test_start_comm_refused_still_connects(self, fake):
        """Bench: reconnect inside the ECU's session timeout gets 7F 81 11
        on StartCommunication, then startDiagnosticSession works."""
        class AlreadyOpen(FakeSerial):
            def write(self, data):
                tgt, sid, _ = self.split(bytes(data))
                if sid == KWP2000_START_COMM and tgt in self.answers:
                    self.writes.append(bytes(data))
                    echo = bytes(data) if self.echo else b""
                    frame = [0x83, KWP2000_TESTER_ADDR, tgt, 0x7F, sid, 0x11]
                    self._rx = echo + bytes(frame + [sum(frame) & 0xFF])
                    return
                super().write(data)
        fake(AlreadyOpen)
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            ident = kwp.connect()
            assert ident.part_number == "8D0907551M"
            assert kwp.key_bytes is None
        finally:
            kwp.disconnect()


class TestDisconnect:

    def test_sends_stop_communication(self, fake):
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        kwp.connect()
        kwp.disconnect()
        sids = [FakeSerial.split(w)[1] for w in ports[0].writes]
        assert sids[-1] == 0x82 and 0x20 not in sids
        assert ports[0].is_open is False


class TestResponseHeaderForms:

    def test_short_header_reply(self, fake):
        """Bench ME7.5: 83 F1 10 C1 EF 8F C3."""
        ports = fake(answers={0x10: b"06A906032BT"})
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            ident = kwp.connect()
            assert kwp.target == 0x10 and kwp.keyword == 2031
            assert ident.part_number == "06A906032BT"
            assert ports[0].writes[0] == bytes.fromhex("81 01 f1 81 f4")
        finally:
            kwp.disconnect()

    def test_long_header_reply(self, fake):
        """An ECU that answers with a separate length byte is parsed too."""
        FakeSerial.long_header_reply = True
        fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            ident = kwp.connect()
            assert ident.part_number == "8D0907551M"
        finally:
            kwp.disconnect()

    def test_bench_frames_verbatim(self):
        """Replay of the 2026-12-02 bench exchange through the parser."""
        kwp = KWP2000("COMX")
        kwp._target = 0x10
        kwp._ser = type("S", (), {"read": staticmethod(
            iter([bytes.fromhex("83 f1 10"), bytes.fromhex("c1 ef 8f c3")]).__next__)})()
        kwp._ser.read = lambda n, it=iter([bytes.fromhex("83 f1 10"),
                                           bytes.fromhex("c1 ef 8f c3")]): next(it)
        assert kwp._recv_response(0x81) == [0xC1, 0xEF, 0x8F]


class TestStartCommunication:

    def test_sent_right_after_wakeup(self, fake):
        """Dumb cable: break low/high, then 0x81, then 0x10 (ISO 14230-2)."""
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            assert ports[0].break_log == [True, False]
            assert _sids(ports[0], ADDR_ENGINE)[:2] == [KWP2000_START_COMM,
                                                        KWP2000_START_SESSION]
            assert kwp.key_bytes == (0xEF, 0x8F)
            assert kwp.keyword == 2031
        finally:
            kwp.disconnect()

    def test_frame_has_no_data(self, fake):
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            first = ports[0].writes[0]
            assert first == bytes([0x81, ADDR_ENGINE, KWP2000_TESTER_ADDR,
                                   KWP2000_START_COMM, sum(first[:-1]) & 0xFF])
        finally:
            kwp.disconnect()

    def test_ross_tech_firmware_does_it(self, fake):
        """Ross-Tech cables init in firmware; we send no 0x81 ourselves."""
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_ROSS_TECH)
        try:
            kwp.connect()
            assert KWP2000_START_COMM not in _sids(ports[0], ADDR_ENGINE)
            assert kwp.key_bytes is None and kwp.keyword is None
        finally:
            kwp.disconnect()

    def test_bad_answer_raises(self, fake):
        ports = fake()
        FakeSerial.key_bytes = ()            # 0xC1 without key bytes
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        with pytest.raises(KWP2000Error) as ei:
            kwp.connect(header_targets=[ADDR_ENGINE])
        assert "StartCommunication" in str(ei.value)
        assert ports[0].is_open is False


class TestFastInitBreak:

    def test_uses_break_condition(self, fake):
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            assert ports[0].break_log == [True, False]
            assert ports[0].sent_breaks == []
        finally:
            kwp.disconnect()

    def test_falls_back_to_send_break(self, fake):
        ports = fake(NoBreakConditionSerial)
        kwp = KWP2000("COMX", cable_type=CABLE_FTDI)
        try:
            kwp.connect()
            assert ports[0].sent_breaks == [KWP2000_FAST_INIT_LOW_MS]
        finally:
            kwp.disconnect()

    def test_ross_tech_skips_break(self, fake):
        ports = fake()
        kwp = KWP2000("COMX", cable_type=CABLE_ROSS_TECH)
        try:
            kwp.connect()
            assert ports[0].break_log == [] and ports[0].sent_breaks == []
        finally:
            kwp.disconnect()

    def test_no_setbreak_call(self):
        """pyserial 3.x has no setBreak(); the code must not reach for it."""
        assert ".setBreak(" not in inspect.getsource(k2.KWP2000)
