"""
KWP2000 / ISO 14230 protocol implementation for Bosch ME7.x ECUs.

Handles the serial communication layer:
  - Fast init (K-line timing trick via DTR/RTS or break signal)
  - KWP2000 header framing (fmt + tgt + src + len + data + checksum)
  - 0x10 startDiagnosticSession (ME7 uses ecuDefault = 0x89)
  - 0x3E testerPresent keep-alive (background thread, every 1.5s)
  - 0x21 readDataByLocalIdentifier (measuring blocks 001-250)
  - 0x18 readDTCByStatus / 0x14 clearDiagnosticInfo
  - 0x1A readEcuIdentification (part number, SW version)

ME7 measuring block cell encoding (identical to KWP1281):
  Each response to 0x21 contains N cells of 3 bytes each:
    [formula_byte][value_high][value_low]
  Use formula.decode_cell(formula, a, b) — same table as KWP1281.

Cable notes:
  - Ross-Tech HEX+CAN / HEX+KKL: handles fast init in firmware.
    Just open 10400 baud and begin; cable asserts K-line timing.
  - FTDI / CH340 dumb cables: must bit-bang the fast init via
    serial break signal or set baud=5 + send byte 0x00 trick.
    We hold a break for 25ms then release it, through pyserial's
    ``break_condition`` property (``send_break`` as the fallback);
    the pre-3.0 ``setBreak()`` method no longer exists in pyserial 3.x.
    K-line is one wire, so a KKL cable's RX sees every byte TX sends:
    each request comes back as an echo before the ECU's reply.  The echo
    is read and discarded (bench-verified on an FT232R, 2026-12-02);
    an adapter that does not echo is handled too.
    Right after the 25ms high period the ISO 14230-2 StartCommunication
    request (0x81) goes out; the ECU answers 0xC1 + two key bytes
    (KW 2031 on an ME7.5) and only then does startDiagnosticSession
    follow.  Confirmed order on an Audi TT 8N (issue #1 / PR #3) and on
    the bench ME7.5 (2026-12-02).

Frame format:
  - Requests use the short ISO 14230 header, [0x80|len][tgt][0xF1]: the
    bench ME7.5 rejects the separate-length-byte form with 7F 81 11.
    Responses in either form are parsed.

Addressing:
  - ``connect(address)`` takes the module's K-line address (0x01 engine,
    0x03 ABS, 0x17 instruments ...) and puts it in the ISO 14230 header
    as the target byte, so non-engine KWP2000 modules can be addressed.
  - Some modules answer under a different header target than the address
    they are woken at; KWP2000_HEADER_TARGETS lists the known cases and
    connect() tries them in order (first one that starts a session wins).
    Confirmed on an Audi TT 8N (issue #1): MK60 ABS 0x03 -> 0x28; its
    ME7.5 engine answers at 0x10 rather than 0x01.
  - startDiagnosticSession offers the bytes in KWP2000_SESSION_TYPES
    (0x89, 0x81, 0x86) until the ECU accepts one.  A header target that
    stays silent is not retried with other session bytes.

References:
  - ISO 14230-3 (KWP2000 application layer)
  - NefMoto forums ME7 protocol documentation
  - VCDS and VagCom source community research
  - OpenDiag project (GPL) for timing constants
"""

import time
import threading
import logging
from typing import Optional

import serial

from .constants import (
    KWP_BAUD,
    BYTE_TIMEOUT,
    CABLE_ROSS_TECH, CABLE_AUTO,
    ADDR_ENGINE,
    KWP2000_START_COMM, KWP2000_START_SESSION, KWP2000_STOP_SESSION,
    KWP2000_STOP_COMM,
    KWP2000_TESTER_PRESENT, KWP2000_READ_DATA_LOCAL,
    KWP2000_READ_DTC_STATUS, KWP2000_CLEAR_DTC,
    KWP2000_READ_ECU_ID,
    KWP2000_SESSION_DEFAULT, KWP2000_SESSION_TYPES,
    KWP2000_POS_OFFSET, KWP2000_NEG_RESPONSE,
    KWP2000_TESTER_ADDR, KWP2000_ECU_ADDR, KWP2000_HEADER_TARGETS,
    KWP2000_FMT_PHYSICAL, KWP2000_FMT_LEN_MASK,
    KWP2000_FAST_INIT_IDLE_S,
    KWP2000_FAST_INIT_LOW_MS, KWP2000_FAST_INIT_HIGH_MS,
    KWP2000_KEEPALIVE_S,
    KWP2000_ID_ECU_PARTNUM,
)
from .models  import MeasuringBlock, MeasuringCell, FaultCode, ECUIdentification
from .formula import decode_cell
from .ecu_defs import find_ecu_def, get_cell_label

log = logging.getLogger(__name__)


class KWP2000Error(Exception):
    """KWP2000 communication or protocol error."""


class NegativeResponseError(KWP2000Error):
    """ECU returned a negative response (0x7F)."""
    def __init__(self, service_id: int, nrc: int):
        self.service_id = service_id
        self.nrc        = nrc
        NRC_NAMES = {
            0x10: "generalReject",
            0x11: "serviceNotSupported",
            0x12: "subFunctionNotSupported",
            0x21: "busyRepeatRequest",
            0x22: "conditionsNotCorrect",
            0x31: "requestOutOfRange",
            0x33: "securityAccessDenied",
            0x35: "invalidKey",
            0x36: "exceededNumberOfAttempts",
            0x37: "requiredTimeDelayNotExpired",
        }
        name = NRC_NAMES.get(nrc, f"0x{nrc:02X}")
        super().__init__(
            f"Negative response to service 0x{service_id:02X}: {name}")


class KWP2000:
    """
    KWP2000 / ISO 14230 protocol handler for Bosch ME7.x ECUs.

    Usage:
        kwp = KWP2000(port="COM3", cable_type=CABLE_ROSS_TECH)
        kwp.connect()                 # engine, header target 0x01
        kwp.connect(ADDR_ABS)         # ABS: tries 0x03, then 0x28
        block = kwp.read_group(1)
        faults = kwp.read_faults()
        kwp.disconnect()
    """

    def __init__(
        self,
        port:       str,
        cable_type: str   = CABLE_AUTO,
        baud:       int   = KWP_BAUD,
        timeout:    float = BYTE_TIMEOUT,
    ):
        self.port       = port
        self.cable_type = cable_type
        self.baud       = baud
        self.timeout    = timeout

        self._ser:        serial.Serial | None = None
        self._target:     int   = KWP2000_ECU_ADDR   # ISO 14230 header target
        self._session_type: int = KWP2000_SESSION_DEFAULT  # byte accepted by 0x10
        self._key_bytes: tuple[int, int] | None = None     # from StartCommunication
        self._rx_pending: bytes = b""                      # bytes read past the echo
        self._ecu_def                         = None
        self._ecu_id:     ECUIdentification | None = None
        self._connected:  bool  = False
        self._session_ok: bool  = False
        self._lock        = threading.Lock()

        # Keep-alive thread
        self._keepalive_thread: threading.Thread | None = None
        self._keepalive_stop    = threading.Event()

    # ── Public API ────────────────────────────────────────────────────────────

    def connect(self, address: int = ADDR_ENGINE,
                header_targets: Optional[list[int]] = None) -> ECUIdentification:
        """
        Initialise K-line, start diagnostic session, identify ECU.

        ``address`` is the module's K-line address (ADDR_ENGINE, ADDR_ABS,
        ...).  The ISO 14230 header target is normally the same byte; for
        modules listed in KWP2000_HEADER_TARGETS every listed target is
        tried in order (fast init + startDiagnosticSession) until one
        answers.  ``header_targets`` overrides that list.

        Returns ECUIdentification with part number and component string.
        Raises KWP2000Error on failure (the port is closed again).
        """
        if header_targets:
            candidates = [int(t) for t in header_targets]
        else:
            candidates = list(KWP2000_HEADER_TARGETS.get(address, (address,)))

        self._ser = serial.Serial(
            port=self.port, baudrate=self.baud,
            bytesize=8, parity='N', stopbits=1,
            timeout=self.timeout,
        )

        errors = []
        for tgt in candidates:
            self._target = tgt
            log.info(f"KWP2000: address 0x{address:02X}, header target 0x{tgt:02X}")
            try:
                self._fast_init()
                self._start_session()
                break
            except KWP2000Error as e:
                errors.append(f"target 0x{tgt:02X}: {e}")
                log.debug(f"KWP2000: no session at header target 0x{tgt:02X}: {e}")
        else:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
            tried = ", ".join(f"0x{t:02X}" for t in candidates)
            raise KWP2000Error(
                f"No KWP2000 session with address 0x{address:02X} "
                f"(header targets tried: {tried}). " + "; ".join(errors))

        ecu_id = self._read_ecu_id()
        self._ecu_id = ecu_id
        self._ecu_def = find_ecu_def(ecu_id.part_number)
        self._connected  = True
        self._session_ok = True

        self._keepalive_stop.clear()
        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop,
            daemon=True,
            name="kwp2000-keepalive",
        )
        self._keepalive_thread.start()
        log.info(f"KWP2000 connected: {ecu_id.part_number} — {ecu_id.component}")
        return ecu_id

    def disconnect(self):
        """End diagnostic session and close serial port."""
        self._keepalive_stop.set()
        if self._keepalive_thread:
            self._keepalive_thread.join(timeout=3)

        if self._ser and self._ser.is_open:
            try:
                # StopCommunication (0x82) ends the link: the bench ME7.5
                # answers C2 and takes a 5-baud init right after.  It
                # refuses stopDiagnosticSession (0x20, NRC 0x11) and would
                # otherwise stay in the session for several seconds.
                try:
                    self._send_request(KWP2000_STOP_COMM)
                except NegativeResponseError:
                    self._send_request(KWP2000_STOP_SESSION)
            except Exception:
                pass
            try:
                self._ser.close()
            except Exception:
                pass

        self._connected  = False
        self._session_ok = False
        log.info("KWP2000 disconnected")

    @property
    def connected(self) -> bool:
        return self._connected and self._session_ok

    @property
    def ecu_id(self) -> Optional[ECUIdentification]:
        return self._ecu_id

    @property
    def target(self) -> int:
        """ISO 14230 header target byte in use (set by connect())."""
        return self._target

    @property
    def session_type(self) -> int:
        """startDiagnosticSession byte the ECU accepted (set by connect())."""
        return self._session_type

    @property
    def key_bytes(self) -> Optional[tuple[int, int]]:
        """(KB1, KB2) from the StartCommunication response; None when the
        cable did the init in firmware and no 0xC1 was seen by us."""
        return self._key_bytes

    @property
    def keyword(self) -> Optional[int]:
        """Keyword decoded from the key bytes (2031 for KWP2000 fast init)."""
        if self._key_bytes is None:
            return None
        kb1, kb2 = self._key_bytes
        return ((kb2 & 0x7F) << 7) | (kb1 & 0x7F)

    def read_group(self, group: int) -> MeasuringBlock:
        """
        Read a measuring block by group number (1-250).

        Returns a MeasuringBlock with decoded cells.
        """
        if not self.connected:
            raise KWP2000Error("Not connected")
        if not (1 <= group <= 250):
            raise KWP2000Error(f"Group number out of range: {group}")

        with self._lock:
            response = self._send_request(
                KWP2000_READ_DATA_LOCAL, data=[group])

        # Response: [0x61][group][n_cells × 3 bytes each]
        # Positive response SID = 0x21 + 0x40 = 0x61
        if not response or response[0] != (KWP2000_READ_DATA_LOCAL + KWP2000_POS_OFFSET):
            raise KWP2000Error(f"Unexpected response to group {group}: {response!r}")

        raw_cells = response[2:]   # skip 0x61 and echo of group byte
        cells = []
        for i in range(0, len(raw_cells) - 2, 3):
            formula = raw_cells[i]
            a       = raw_cells[i + 1]
            b       = raw_cells[i + 2]
            cell_idx = (i // 3) + 1

            value, unit, display = decode_cell(formula, a, b)
            label = (get_cell_label(self._ecu_def, group, cell_idx)
                     if self._ecu_def else f"Cell {cell_idx}")

            cells.append(MeasuringCell(
                index   = cell_idx,
                formula = formula,
                raw_a   = a,
                raw_b   = b,
                value   = value,
                unit    = unit,
                display = display,
                label   = label,
            ))

        return MeasuringBlock(group=group, cells=cells)

    def read_faults(self) -> list[FaultCode]:
        """Read stored fault codes (DTCs)."""
        if not self.connected:
            raise KWP2000Error("Not connected")

        with self._lock:
            # readDTCByStatus: status mask 0x00 (all), DTC group FF00.
            # The bench ME7.5 answers this one (58 0B + 11 x 3 bytes) and
            # rejects 0x82 FF FF (NRC 0x12), as did lkusinski's TT 8N.
            response = self._send_request(
                KWP2000_READ_DTC_STATUS,
                data=[0x00, 0xFF, 0x00],
            )

        if not response:
            return []
        # Response: [0x58][n_dtcs][dtc_high][dtc_low][status] × n_dtcs
        if response[0] != (KWP2000_READ_DTC_STATUS + KWP2000_POS_OFFSET):
            return []

        faults = []
        count  = response[1] if len(response) > 1 else 0
        for i in range(count):
            base = 2 + i * 3
            if base + 2 >= len(response):
                break
            dtc_hi  = response[base]
            dtc_lo  = response[base + 1]
            status  = response[base + 2]
            code    = (dtc_hi << 8) | dtc_lo
            # KWP2000 reports SAE P-codes (02 01 -> P0201), not the VAG
            # 5-digit numbers the DIDB is keyed by, so no DIDB lookup here.
            desc    = (self._ecu_def.faults.get(code) if self._ecu_def else None) \
                      or f"P{code:04X}"
            faults.append(FaultCode(
                code=code, description=desc,
                status=status, fmt="sae",
            ))

        return faults

    def clear_faults(self) -> bool:
        """Clear all stored fault codes."""
        if not self.connected:
            raise KWP2000Error("Not connected")
        with self._lock:
            response = self._send_request(
                KWP2000_CLEAR_DTC, data=[0xFF, 0xFF])
        return bool(response and
                    response[0] == (KWP2000_CLEAR_DTC + KWP2000_POS_OFFSET))

    # ── Connection internals ──────────────────────────────────────────────────

    def _fast_init(self):
        """
        Perform ISO 14230 fast init on the K-line.

        Ross-Tech genuine cable: handles this in firmware — just open
        the port and proceed. We still wait briefly for sync.

        FTDI/CH340 dumb cable: use serial break signal to pull K-line
        low for 25ms, then release for 25ms, then send StartCommunication
        (0x81) at 10400 baud and expect 0xC1 + key bytes.  The break
        signal is a clean portable way to generate the timing.

        pyserial 3.x exposes the break as the ``break_condition`` property
        (``setBreak()`` was removed in 3.0 and raises AttributeError on
        3.5, Windows and Linux alike).  Where the port object cannot hold
        a break level, ``send_break(duration)`` is used instead.
        """
        if not self._ser:
            raise KWP2000Error("Serial port not open")

        if self.cable_type == CABLE_ROSS_TECH:
            # Ross-Tech cable handles fast init in firmware
            # Just wait a moment for any prior session to clear
            time.sleep(0.050)
            return

        # FTDI/CH340 or AUTO: bit-bang fast init via break signal
        # break_condition=True pulls TX/K-line low; False releases it
        time.sleep(KWP2000_FAST_INIT_IDLE_S)          # W5: bus idle first
        log.debug("Fast init: K-line low 25ms")
        if self._set_break(True):
            time.sleep(KWP2000_FAST_INIT_LOW_MS)
            self._set_break(False)
        else:
            # send_break holds the line low for `duration`, then releases it
            log.debug("Fast init: break_condition unavailable, using send_break")
            self._ser.send_break(KWP2000_FAST_INIT_LOW_MS)

        log.debug("Fast init: K-line high 25ms")
        time.sleep(KWP2000_FAST_INIT_HIGH_MS)

        # ISO 14230-2: the StartCommunication request follows the wake-up
        # pattern immediately (Twup = 50ms from the falling edge).
        self._start_communication()
        log.debug("Fast init complete")

    def _start_communication(self):
        """Send StartCommunication (0x81); expect 0xC1 KB1 KB2.

        A silent target raises KWP2000Error from the read timeout, which
        connect() uses to move on to the next header target.  A negative
        response means the ECU already has communication open (bench: a
        second connect within the ECU's session timeout gets 7F 81 11 and
        then accepts startDiagnosticSession normally), so it is logged and
        the session request goes ahead without key bytes.
        """
        try:
            response = self._send_request(KWP2000_START_COMM)
        except NegativeResponseError as e:
            log.debug(f"StartCommunication refused ({e}); communication "
                      "probably already open, continuing")
            self._key_bytes = None
            return
        expected = KWP2000_START_COMM + KWP2000_POS_OFFSET  # 0xC1
        if len(response) < 3 or response[0] != expected:
            raise KWP2000Error(
                f"StartCommunication failed. Response: {response!r}")
        self._key_bytes = (response[1], response[2])
        log.debug(f"StartCommunication OK: key bytes "
                  f"{response[1]:02X} {response[2]:02X} (KW {self.keyword})")

    def _set_break(self, level: bool) -> bool:
        """Set the serial break level; False when this port cannot hold one."""
        try:
            self._ser.break_condition = level
        except (AttributeError, NotImplementedError) as e:
            log.debug(f"break_condition not supported on this port: {e}")
            return False
        return True

    def _start_session(self, session_types=None):
        """Send startDiagnosticSession (0x10 <type>) and verify the response.

        Offers each byte of ``session_types`` (default: the accepted byte
        from a previous call first, then KWP2000_SESSION_TYPES) and keeps
        the first one the ECU takes.  A negative response moves on to the
        next byte; a timeout (silent target) raises straight away so that
        connect() can move to the next header target.
        """
        if session_types is None:
            session_types = [self._session_type] + [
                t for t in KWP2000_SESSION_TYPES if t != self._session_type]
        expected = KWP2000_START_SESSION + KWP2000_POS_OFFSET  # 0x50
        rejected = []
        for stype in session_types:
            try:
                response = self._send_request(
                    KWP2000_START_SESSION, data=[stype])
            except NegativeResponseError as e:
                rejected.append(f"0x{stype:02X} (NRC 0x{e.nrc:02X})")
                log.debug(f"Session type 0x{stype:02X} rejected: {e}")
                continue
            if not response or response[0] != expected:
                raise KWP2000Error(
                    f"Session start failed. Response: {response!r}")
            self._session_type = stype
            log.debug(f"Diagnostic session started (type 0x{stype:02X})")
            return
        raise KWP2000Error(
            "Session start failed: every session type rejected: "
            + ", ".join(rejected))

    def _read_ecu_id(self) -> ECUIdentification:
        """Read ECU identification (readEcuIdentification 0x1A, local ID 0x9B).

        Record layout as the bench ME7.5 sends it (46 bytes after 5A 9B,
        2026-12-02); the TT 8N report used the same request:
          [0:12]  part number, ASCII, space padded   "06AUNI032BT "
          [12:16] software version, ASCII            "0001"
          [16]    flag byte                           00 (bench ME7.5) / 03 (stock 8E0909518AK)
          [17:20] coding, big-endian                  00 1D 56 -> 07510; 00 41 47 -> 16711
          [20:24] workshop code, big-endian           00 00 00 01 -> 00001; 00 00 13 00 -> 04864
          [24:26] two bytes, meaning unknown          "05" / 00 D2
          [26:46] component / system name, ASCII     "1.8L R4/870     G09 "
        Coding and WSC split is PROVISIONAL (two ECUs, both plausible VAG
        codings).  Shorter records are taken as a bare part-number string.
        """
        try:
            response = self._send_request(
                KWP2000_READ_ECU_ID, data=[KWP2000_ID_ECU_PARTNUM])
        except Exception as e:
            log.debug(f"ECU ID read failed: {e}")
            response = []
        return self._parse_ecu_id(response)

    def _parse_ecu_id(self, response: list[int]) -> ECUIdentification:
        rec = bytes(response[2:]) if response and len(response) > 2 else b""

        def txt(b: bytes) -> str:
            return b.decode('latin-1').replace('\x00', '').strip()

        pn, component, coding, wsc, extra = "UNKNOWN", "", "", "", []
        if len(rec) >= 46:
            pn        = txt(rec[0:12])
            extra.append(txt(rec[12:16]))                 # software version
            coding    = f"{int.from_bytes(rec[17:20], 'big'):05d}"
            wsc       = f"{int.from_bytes(rec[20:24], 'big'):05d}"
            tag = rec[24:26]
            extra.append(txt(tag) if all(0x20 <= b < 0x7F for b in tag) else tag.hex())
            component = txt(rec[26:46])
            if len(rec) > 46:
                extra.append(txt(rec[46:]))
        elif rec:
            pn = txt(rec) or "UNKNOWN"

        ecu_def = find_ecu_def(pn)
        if ecu_def:
            component = component or ecu_def.name
        elif not component:
            component = "ME7.5 Engine ECU"
        return ECUIdentification(part_number=pn, component=component,
                                 extra=extra, coding=coding, wsc=wsc)

    # ── Frame construction and I/O ────────────────────────────────────────────

    def _build_frame(self, service_id: int, data: list[int] = None) -> bytes:
        """
        Build a KWP2000 ISO 14230 request frame (short header).

        Format: [0x80|len][tgt][src][sid][data...][checksum]
          len = number of payload bytes (sid + data), 1..63
          tgt = ECU header target chosen by connect() (0x01 engine, ...)
          src = 0xF1 (tester)
          checksum = sum of all bytes mod 256
        The form with a separate length byte is not used: the bench ME7.5
        answers it with 7F 81 11.
        """
        payload = [service_id] + (data or [])
        if not 1 <= len(payload) <= KWP2000_FMT_LEN_MASK:
            raise KWP2000Error(f"Payload length {len(payload)} out of range")
        frame = [KWP2000_FMT_PHYSICAL | len(payload), self._target,
                 KWP2000_TESTER_ADDR] + payload
        frame.append(sum(frame) & 0xFF)
        return bytes(frame)

    def _send_request(self, service_id: int,
                      data: list[int] = None) -> list[int]:
        """
        Send a KWP2000 request and receive the response.

        Returns the response payload (after the header), or raises
        KWP2000Error / NegativeResponseError.
        """
        if not self._ser or not self._ser.is_open:
            raise KWP2000Error("Serial port closed")

        frame = self._build_frame(service_id, data)
        self._ser.reset_input_buffer()
        self._rx_pending = b""
        self._ser.write(frame)
        log.debug(f"TX: {frame.hex(' ')}")
        self._discard_echo(frame)

        return self._recv_response(service_id)

    def _discard_echo(self, frame: bytes):
        """Swallow the K-line echo of ``frame``.

        A KKL cable's RX line sees its own TX, so the request comes back
        byte for byte before the ECU answers.  If what comes back is not
        the echo (adapter without loop-back), the bytes belong to the
        response and are kept for _recv_response().
        """
        got = self._ser.read(len(frame))
        if got == frame:
            return
        if got:
            log.debug(f"RX (no echo, kept): {got.hex(' ')}")
        self._rx_pending = got

    def _read(self, n: int) -> bytes:
        """Read ``n`` bytes, serving bytes kept by _discard_echo() first."""
        out = self._rx_pending[:n]
        self._rx_pending = self._rx_pending[n:]
        if len(out) < n:
            out += self._ser.read(n - len(out))
        return out

    def _recv_response(self, request_sid: int) -> list[int]:
        """
        Read and validate a KWP2000 response frame.

        Returns the payload (SID + data bytes, no header/checksum).
        """
        # Header: fmt + tgt + src, then a length byte only when the format
        # byte carries no length (low 6 bits zero).
        header = self._read(3)
        if len(header) < 3:
            raise KWP2000Error(
                f"Timeout reading response header (got {len(header)} bytes)")
        fmt, tgt, src = header
        length = fmt & KWP2000_FMT_LEN_MASK
        if length == 0:
            lb = self._read(1)
            if not lb:
                raise KWP2000Error("Timeout reading response length byte")
            length = lb[0]
            header += lb
        log.debug(f"RX header: fmt=0x{fmt:02X} tgt=0x{tgt:02X} "
                  f"src=0x{src:02X} len={length}")

        # Read payload + checksum
        body = self._read(length + 1)   # +1 for checksum
        if len(body) < length + 1:
            raise KWP2000Error(
                f"Timeout reading response body (expected {length+1}, got {len(body)})")

        payload  = list(body[:length])
        checksum = body[length]
        expected_cs = (sum(header) + sum(payload)) & 0xFF

        if checksum != expected_cs:
            raise KWP2000Error(
                f"Checksum mismatch: got 0x{checksum:02X}, "
                f"expected 0x{expected_cs:02X}")

        log.debug(f"RX payload: {bytes(payload).hex(' ')}")

        # Check for negative response
        if payload and payload[0] == KWP2000_NEG_RESPONSE:
            sid  = payload[1] if len(payload) > 1 else 0
            nrc  = payload[2] if len(payload) > 2 else 0
            raise NegativeResponseError(sid, nrc)

        return payload

    # ── Keep-alive loop ───────────────────────────────────────────────────────

    def _keepalive_loop(self):
        """Background thread: send testerPresent every KWP2000_KEEPALIVE_S."""
        while not self._keepalive_stop.is_set():
            self._keepalive_stop.wait(KWP2000_KEEPALIVE_S)
            if self._keepalive_stop.is_set():
                break
            if not self._connected or not self._ser or not self._ser.is_open:
                break
            try:
                with self._lock:
                    self._send_request(KWP2000_TESTER_PRESENT)
                log.debug("KWP2000 keep-alive sent")
            except Exception as e:
                log.warning(f"Keep-alive failed: {e}")
                self._session_ok = False
                # Attempt session restart
                try:
                    with self._lock:
                        self._start_session()
                    self._session_ok = True
                    log.info("KWP2000 session restarted after keep-alive failure")
                except Exception as e2:
                    log.error(f"Session restart failed: {e2}")
                    self._connected = False
                    break
