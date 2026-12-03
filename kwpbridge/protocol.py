"""
KWP1281 protocol implementation.

Handles the serial communication layer:
  - Connection / slow init (5-baud address byte, 7 data bits + odd parity)
  - Block send / receive: every byte except the trailing 0x03 is answered
    by the receiver with its bitwise complement; there is no checksum
  - High-level commands: read group, read faults, clear faults, basic setting

Cable notes:
  - FTDI-based KKL cables (recommended): require software 5-baud init.
    The address byte is bit-banged with the serial break (200 ms per bit);
    an FTDI cannot run at 5 baud and reopening the port after the init
    would throw away the ECU's sync byte.  Bench-verified on an FT232R
    against a Bosch ME7.5 (KW 1281) on 2026-12-02.
  - CH340-based KKL cables: same approach; if the driver cannot hold a
    break, the baud=5 write is tried instead (untested).
  - K-line is one wire: everything we send comes back on RX as an echo
    before the ECU's reply.  The echo is detected and discarded per byte,
    so adapters without loop-back work too.
  - Legacy Ross-Tech KKL-USB (discontinued): cable firmware handles 5-baud
    init. Open COM port at 10400 baud and send address byte directly.
  - Ross-Tech HEX-V2 (current): NOT compatible — no COM port, proprietary USB.

References:
  - KWP1281 community docs: https://github.com/mnaberez/vwradio
  - NefMoto measuring block formulas
  - Ross-Tech VCDS documentation
"""

import time
import threading
import logging

import serial
import serial.tools.list_ports

from .constants  import (
    KWP_BAUD, INTER_BYTE_DELAY, INTER_BLOCK_DELAY,
    BYTE_TIMEOUT, INIT_TIMEOUT,
    BLK_ACK, BLK_READ_GROUP, BLK_MEAS_VALUE,
    BLK_READ_DTC, BLK_DTC_RESP, BLK_CLEAR_DTC,
    BLK_BASIC_SET, BLK_BASIC_RESP, BLK_END, BLK_ID, BLK_ETX,
    KWP1281_W4_DELAY, KWP1281_BIT_TIME, KWP1281_READ_POLL,
    BLK_READ_RAM, BLK_RAM_RESP,
    CABLE_ROSS_TECH, CABLE_FTDI, CABLE_CH340, CABLE_AUTO,
    ADDR_ENGINE,
)
from .models     import MeasuringBlock, MeasuringCell, FaultCode, ECUIdentification
from .formula    import decode_cell
from .ecu_defs   import find_ecu_def, get_cell_label, get_fault_description

log = logging.getLogger(__name__)


# 5-baud address framing.  7O1 (7 data bits, odd parity) is the ISO 9141 /
# KW1281 convention and stays the default for all modules.  The Bosch ME7
# 5-baud receiver instead samples start + 8 bit times and compares the whole
# byte with its address table, ignoring parity (NefMoto/NefMotoOpenSource#125,
# docs/KWP2000.md), so ME7 needs 8N1 (bit 7 = 0).  The two differ only for
# addresses with an even number of 1 bits: 0x01, 0x02, 0x15, 0x25 are the
# same either way; 0x03, 0x11, 0x17, 0x33 are not.  Bench, VAGFlasher on a
# 4B0906018CM: 0x33 as 7O1 (= 0xB3 on the wire) got no sync, as 8N1 it woke
# with key bytes E9 8F.
ADDRESS_FRAMINGS = ("7O1", "8N1")


def address_frame(address: int, framing: str = "7O1") -> list[int]:
    """Line levels (1 = idle/high) for one 5-baud address byte, start to stop."""
    if not 0 <= address <= 0x7F:
        raise ValueError(f"5-baud address 0x{address:02X} out of range (0x00-0x7F)")
    if framing == "8N1":
        return [0] + [(address >> i) & 1 for i in range(8)] + [1]
    if framing == "7O1":
        bits = [(address >> i) & 1 for i in range(7)]
        return [0] + bits + [1 - (sum(bits) & 1)] + [1]
    raise ValueError(f"address framing must be one of {ADDRESS_FRAMINGS}")


class KWPError(Exception):
    """KWP1281 communication error."""


class KWP1281:
    """
    KWP1281 protocol handler.

    Usage:
        kwp = KWP1281(port="COM3", cable_type=CABLE_FTDI)
        kwp.connect(address=ADDR_ENGINE)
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
        address_framing: str = "7O1",
    ):
        if address_framing not in ADDRESS_FRAMINGS:
            raise ValueError(f"address_framing must be one of {ADDRESS_FRAMINGS}")
        self.address_framing = address_framing
        self.port       = port
        self.cable_type = cable_type
        self.baud       = baud
        self.timeout    = timeout
        self._ser:      serial.Serial | None = None
        self._counter:  int  = 0   # block counter, increments each block
        self._rx_pending: bytes = b""   # byte read while looking for an echo
        self._echo: bool | None = None  # does TX come back on RX? decided at init
        self._key_bytes: tuple[int, int] | None = None
        self._ecu_def            = None
        self._ecu_id:   ECUIdentification | None = None
        self._connected: bool    = False
        self._lock       = threading.Lock()

    # ── Connection ────────────────────────────────────────────────────────────

    def connect(self, address: int = ADDR_ENGINE) -> ECUIdentification:
        """
        Connect to an ECU module.

        For Ross-Tech cables: opens port and sends normally (cable handles init).
        For dumb FTDI/CH340 cables: performs software 5-baud init.

        Returns ECUIdentification on success.
        Raises KWPError on failure.
        """
        with self._lock:
            if self._connected:
                self.disconnect()

            cable = self._detect_cable() if self.cable_type == CABLE_AUTO \
                    else self.cable_type

            log.info(f"Connecting to ECU 0x{address:02X} on {self.port} "
                     f"(cable={cable}, baud={self.baud})")

            try:
                if cable == CABLE_ROSS_TECH:
                    self._connect_ross_tech(address)
                else:
                    self._connect_dumb_cable(address, cable)

                self._ecu_id = self._read_identification()
                self._connected = True
                log.info(f"Connected: {self._ecu_id.part_number} — "
                         f"{self._ecu_id.component}")

                # Look up ECU definition
                self._ecu_def = find_ecu_def(self._ecu_id.part_number)

                return self._ecu_id

            except Exception as e:
                self._cleanup()
                raise KWPError(f"Connection failed: {e}") from e

    def _connect_ross_tech(self, address: int):
        """
        Open serial port for legacy Ross-Tech KKL-USB cable (discontinued).

        These older cables had FTDI chips with Ross-Tech firmware that handled
        5-baud init internally — we just send the address byte at 10400 baud
        and the cable firmware converts it to 5-baud on the K-line.

        NOTE: Current Ross-Tech HEX-V2 cables do NOT create COM ports and
        are NOT compatible with this code path. Use a generic FTDI KKL cable.
        Not bench-tested; the dumb-cable path is.
        """
        self._ser = serial.Serial(
            port=self.port, baudrate=self.baud,
            bytesize=8, parity=serial.PARITY_NONE,
            stopbits=1, timeout=KWP1281_READ_POLL)
        self._rx_pending = b""
        # Some Ross-Tech cables need the port to be opened then the ECU
        # address sent — the cable firmware handles the 5-baud timing
        time.sleep(0.300)
        self._ser.reset_input_buffer()
        self._echo = None
        self._ser.write(bytes([address]))
        self._ser.flush()
        self._finish_init()

    def _connect_dumb_cable(self, address: int, cable_type: str):
        """
        5-baud software init for dumb KKL cables (FTDI / CH340).

        The port is opened once at the working baud rate and stays open:
        the ECU's sync byte arrives 60-300 ms after the stop bit, and
        reopening the port would discard it.  The address byte is bit-
        banged through the break condition (``address_framing``: 7O1 by
        default, or 8N1; 200 ms per bit).  If the driver cannot hold a break, a write at 5 baud is
        tried instead (an FTDI cannot do that; some CH340 drivers can).
        """
        log.info("Performing 5-baud software init (dumb cable)")
        self._ser = serial.Serial(
            port=self.port, baudrate=self.baud,
            bytesize=8, parity=serial.PARITY_NONE,
            stopbits=1, timeout=KWP1281_READ_POLL)
        self._rx_pending = b""
        self._echo = None
        self._ser.reset_input_buffer()
        try:
            self._slow_init_break(address)
        except (AttributeError, NotImplementedError, OSError) as e:
            log.warning(f"break condition unavailable ({e}) — trying baud=5 write")
            self._slow_init_baud5(address)
        self._ser.reset_input_buffer()
        self._finish_init()

    def _slow_init_break(self, address: int):
        """Bit-bang the 5-baud address byte, LSB first; break=True pulls the
        K-line low.  7O1: start, 7 data bits, odd parity, stop.  8N1: start,
        8 data bits (bit 7 = 0), stop."""
        for level in address_frame(address, self.address_framing):
            self._ser.break_condition = (level == 0)
            time.sleep(KWP1281_BIT_TIME)
        self._ser.break_condition = False

    def _slow_init_baud5(self, address: int):
        """Fallback: write the address at 5 baud in ``address_framing``.
        Reopens the port, so the sync byte can be lost on slow drivers."""
        self._ser.close()
        seven = self.address_framing == "7O1"
        self._ser = serial.Serial(
            port=self.port, baudrate=5,
            bytesize=7 if seven else 8,
            parity=serial.PARITY_ODD if seven else serial.PARITY_NONE,
            stopbits=1, timeout=INIT_TIMEOUT)
        self._ser.write(bytes([address]))
        self._ser.flush()
        time.sleep(10 * KWP1281_BIT_TIME + 0.05)
        self._ser.close()
        self._ser = serial.Serial(
            port=self.port, baudrate=self.baud,
            bytesize=8, parity=serial.PARITY_NONE,
            stopbits=1, timeout=KWP1281_READ_POLL)

    def _finish_init(self):
        """Sync byte 0x55, two key bytes, then the complement of key byte 2
        after W4 (25-50 ms).  Leaves the ECU about to send its first block."""
        sync = self._read_byte_timeout(INIT_TIMEOUT)
        if sync != 0x55:
            raise KWPError(f"Expected sync 0x55, got 0x{sync:02X} "
                           f"(5-baud init may have failed)")
        kw1 = self._read_byte_timeout(INIT_TIMEOUT)
        kw2 = self._read_byte_timeout(INIT_TIMEOUT)
        self._key_bytes = (kw1, kw2)
        log.debug(f"Keywords: 0x{kw1:02X} 0x{kw2:02X} (KW {self.keyword})")
        if (kw1 & 0x7F, kw2 & 0x7F) != (0x01, 0x0A):
            # Bench 2026-12-02: a stock ME7.5 8E0909518AK answers the 5-baud
            # init at 0x01 with EF 8F (KW 2031 = KWP2000).  Its blocks never
            # come, so this handler must fail here and let detection move
            # on to KWP2000 rather than report a connection with no ident.
            raise KWPError(
                f"5-baud init answered KW {self.keyword} (key bytes {kw1:02X} {kw2:02X}): this "
                "ECU speaks KWP2000, not KW1281 — use --protocol kwp2000 (auto mode tries it next)")
        time.sleep(KWP1281_W4_DELAY)
        self._write_byte(~kw2 & 0xFF)
        self._counter = 0

    @property
    def key_bytes(self) -> tuple[int, int] | None:
        """(KB1, KB2) from the slow init; (0x01, 0x8A) for KW 1281."""
        return self._key_bytes

    @property
    def keyword(self) -> int | None:
        if self._key_bytes is None:
            return None
        kb1, kb2 = self._key_bytes
        return ((kb2 & 0x7F) << 7) | (kb1 & 0x7F)

    def disconnect(self):
        """Send end-of-communication block and close serial port."""
        with self._lock:
            if self._connected and self._ser and self._ser.is_open:
                try:
                    self._send_block(BLK_END, [])
                except Exception:
                    pass
            self._cleanup()
            log.info("Disconnected")

    def _cleanup(self):
        self._connected = False
        if self._ser and self._ser.is_open:
            self._ser.close()
        self._ser = None
        self._counter = 0
        self._rx_pending = b""
        self._echo = None

    # ── Low-level byte I/O ───────────────────────────────────────────────────

    def _write_byte(self, value: int):
        """Write one byte and swallow its K-line echo.

        A KKL cable's RX sees its own TX, so the byte comes straight back.
        Whether this adapter echoes is decided on the first byte written
        after the sync (the key byte complement, which no ECU block starts
        with) and then trusted, so a reply that happens to begin with the
        byte we just sent is not mistaken for an echo.
        """
        self._ser.write(bytes([value]))
        if self._echo is False:
            return
        got = self._ser.read(1)
        if got == bytes([value]):
            if self._echo is None:
                self._echo = True
                log.debug("K-line echo present")
            return
        if self._echo is None:
            self._echo = False
            log.debug("no K-line echo on this adapter")
        self._rx_pending += got

    def _read_byte_timeout(self, timeout: float) -> int:
        """Read a single byte, raise KWPError on timeout."""
        if self._rx_pending:
            b, self._rx_pending = self._rx_pending[0], self._rx_pending[1:]
            return b
        # The port keeps one short timeout (KWP1281_READ_POLL) and this
        # loops up to ``timeout``: changing Serial.timeout per read
        # reconfigures the port (termios on Linux) and lost the ECU's first
        # block on an FT232R.
        deadline = time.monotonic() + timeout
        while True:
            b = self._ser.read(1)
            if b:
                return b[0]
            if time.monotonic() >= deadline:
                raise KWPError(f"Timeout waiting for byte ({timeout:.1f}s)")

    def _rx_byte_ack(self) -> int:
        """Read one block byte from the ECU and answer with its complement."""
        v = self._read_byte_timeout(self.timeout)
        time.sleep(INTER_BYTE_DELAY)
        self._write_byte(~v & 0xFF)
        return v

    def _tx_byte_ack(self, value: int):
        """Send one block byte and wait for the ECU's complement."""
        self._write_byte(value)
        c = self._read_byte_timeout(self.timeout)
        if c != (~value & 0xFF):
            raise KWPError(f"Bad complement for 0x{value:02X}: got 0x{c:02X}")
        time.sleep(INTER_BYTE_DELAY)

    # ── Block I/O ─────────────────────────────────────────────────────────────

    def _send_block(self, block_type: int, data: list[int]):
        """
        Send a KWP1281 block.

        Block format:
          [length] [counter] [title] [data...] [0x03]

        Length counts every byte except the trailing 0x03.  The ECU answers
        each byte with its complement; the 0x03 is not acknowledged.  The
        counter continues from the last block received.
        """
        self._counter = (self._counter + 1) & 0xFF
        block = [3 + len(data), self._counter, block_type] + list(data)
        time.sleep(INTER_BLOCK_DELAY)
        for byte in block:
            self._tx_byte_ack(byte)
        self._write_byte(BLK_ETX)
        log.debug(f"SEND ctr={self._counter:02X} type=0x{block_type:02X} "
                  f"data={[f'{b:02X}' for b in data]}")

    def _receive_block(self) -> tuple[int, list[int]]:
        """
        Receive a KWP1281 block from the ECU, complementing every byte
        except the trailing 0x03.

        Returns (block_type, data_bytes).
        Raises KWPError on timeout or a malformed block.
        """
        length     = self._rx_byte_ack()
        if length < 3:
            raise KWPError(f"Bad block length {length}")
        counter    = self._rx_byte_ack()
        block_type = self._rx_byte_ack()
        data = [self._rx_byte_ack() for _ in range(length - 3)]
        etx = self._read_byte_timeout(self.timeout)
        if etx != BLK_ETX:
            raise KWPError(f"Block end: expected 0x03, got 0x{etx:02X}")
        self._counter = counter
        log.debug(f"RECV ctr={counter:02X} type=0x{block_type:02X} "
                  f"data={[f'{b:02X}' for b in data]}")
        return block_type, data

    # ── Identification ────────────────────────────────────────────────────────

    def _read_identification(self) -> ECUIdentification:
        """Read ECU identification strings after connection."""
        ident = ECUIdentification()
        strings = []

        for _ in range(10):  # read up to 10 identification blocks
            try:
                block_type, data = self._receive_block()
            except KWPError as e:
                log.warning(f"Identification stopped: {e}")
                break

            if block_type == BLK_ID:
                # Identification string block — 7-bit ASCII.  The bench
                # ME7.5 sets bit 7 on the first byte (B0 for '0'); over
                # KWP2000 the same ECU sends 30, so the bit is not data.
                s = bytes(b & 0x7F for b in data).decode('ascii', errors='replace').strip()
                strings.append(s)
                log.debug(f"ID string: {s!r}")
                self._send_block(BLK_ACK, [])     # ECU sends the next one
            elif block_type == BLK_ACK:
                break  # end of identification, ECU waits for a command
            else:
                break

        # Parse strings into fields
        # Typical format:
        #   strings[0] = part number  "893906266D      "
        #   strings[1] = component    "2.3 20V MOTRONIC"
        #   strings[2] = extra info
        if len(strings) >= 1:
            ident.part_number = strings[0].strip()
        if len(strings) >= 2:
            ident.component = strings[1].strip()
        if len(strings) > 2:
            ident.extra = [s.strip() for s in strings[2:]]

        return ident

    # ── Commands ──────────────────────────────────────────────────────────────

    def read_group(self, group: int) -> MeasuringBlock:
        """
        Read one measuring block group.

        Returns a MeasuringBlock with decoded cell values and labels.
        Raises KWPError on communication failure.
        """
        with self._lock:
            if not self._connected:
                raise KWPError("Not connected")

            ecu = self._ecu_def
            # Pseudo-group served by read-RAM (early Bosch M2.3 ECUs)
            if ecu is not None and group in ecu.ram_groups:
                return self._read_ram_group(group, ecu.ram_groups[group])

            title = ecu.group_read_title if ecu is not None else BLK_READ_GROUP
            self._send_block(title, [group])
            block_type, data = self._receive_block()

            # Raw 0xF4 block (early dialect: one byte per cell, no formula).
            # These ECUs answer every group number with their one block, so
            # fall back to the group-0 definition for any other number.
            if block_type == BLK_BASIC_RESP and ecu is not None and ecu.raw_groups:
                defs = ecu.raw_groups.get(group) or ecu.raw_groups.get(0) or []
                cells = []
                for i, raw in enumerate(data):
                    d = defs[i] if i < len(defs) else None
                    value = d.decode(raw) if d else float(raw)
                    unit = d.unit if d else ""
                    disp = f"{value:.1f} {unit}".strip() if unit else f"{value:.0f}"
                    cells.append(MeasuringCell(
                        index=i + 1, formula=0x00, raw_a=raw, raw_b=0,
                        value=value, unit=unit, display=disp,
                        label=d.label if d else f"Group {group} Cell {i + 1}"))
                return MeasuringBlock(group=group, cells=cells)

            if block_type != BLK_MEAS_VALUE:
                raise KWPError(f"Expected meas value block 0xE7, "
                               f"got 0x{block_type:02X}")

            # Parse cells: each cell is 3 bytes [formula, A, B]
            cells = []
            for i in range(len(data) // 3):
                offset = i * 3
                formula = data[offset]
                a       = data[offset + 1]
                b       = data[offset + 2]
                value, unit, display = decode_cell(formula, a, b)
                label = get_cell_label(self._ecu_def, group, i + 1)
                cells.append(MeasuringCell(
                    index=i + 1, formula=formula,
                    raw_a=a, raw_b=b,
                    value=value, unit=unit, display=display,
                    label=label,
                ))

            return MeasuringBlock(group=group, cells=cells)

    def read_ram(self, page: int, addr: int, count: int) -> list[int]:
        """
        KW1281 read RAM (title 0x01, data [count, page, addr]) -> 0xFE block.

        Early Bosch M2.3 ECUs answer at most 13 bytes per block and page
        through a longer request on repeated calls; this reads in <=13-byte
        windows so each call is self-contained.  Caller must hold the lock.
        """
        out: list[int] = []
        while len(out) < count:
            n = min(13, count - len(out))
            self._send_block(BLK_READ_RAM, [n, page & 0xFF, (addr + len(out)) & 0xFF])
            block_type, data = self._receive_block()
            if block_type != BLK_RAM_RESP:
                raise KWPError(f"Expected RAM block 0xFE, got 0x{block_type:02X}")
            if not data:
                break
            out.extend(data[:n])
        return out

    def _read_ram_group(self, group: int, defs) -> MeasuringBlock:
        """Serve a pseudo-group from one read-RAM window per memory page."""
        by_page: dict[int, tuple[int, int]] = {}
        for d in defs:
            lo, hi = by_page.get(d.page, (d.addr, d.addr))
            by_page[d.page] = (min(lo, d.addr), max(hi, d.addr))
        mem: dict[tuple[int, int], int] = {}
        for page, (lo, hi) in by_page.items():
            data = self.read_ram(page, lo, hi - lo + 1)
            for i, b in enumerate(data):
                mem[(page, lo + i)] = b
        cells = []
        for i, d in enumerate(defs):
            raw = mem.get((d.page, d.addr), 0)
            value = d.decode(raw)
            disp = f"{value:.1f} {d.unit}".strip() if d.unit else f"{value:.0f}"
            cells.append(MeasuringCell(index=i + 1, formula=0x00, raw_a=raw, raw_b=0,
                                       value=value, unit=d.unit, display=disp, label=d.label))
        fn = self._ecu_def.derived.get(group) if self._ecu_def is not None else None
        if fn is not None:
            for label, unit, value in fn(mem):
                disp = f"{value:.1f} {unit}".strip() if unit else f"{value:.0f}"
                cells.append(MeasuringCell(index=len(cells) + 1, formula=0x00, raw_a=0, raw_b=0,
                                           value=float(value), unit=unit, display=disp, label=label))
        return MeasuringBlock(group=group, cells=cells)

    def read_faults(self) -> list[FaultCode]:
        """
        Read all stored fault codes.

        Returns list of FaultCode objects.
        Returns empty list if no faults stored.
        """
        with self._lock:
            if not self._connected:
                raise KWPError("Not connected")

            self._send_block(BLK_READ_DTC, [])
            faults = []

            while True:
                block_type, data = self._receive_block()
                if block_type == BLK_ACK:
                    break
                if block_type != BLK_DTC_RESP:
                    break

                # Each fault is 3 bytes: [code_hi, code_lo, status]
                for i in range(len(data) // 3):
                    offset = i * 3
                    code   = (data[offset] << 8) | data[offset + 1]
                    status = data[offset + 2]
                    if code == 0xFFFF:
                        continue  # no fault placeholder
                    desc = get_fault_description(self._ecu_def, code)
                    faults.append(FaultCode(code=code, status=status,
                                            description=desc))
                self._send_block(BLK_ACK, [])  # ECU then sends the next FC or ACK

            return faults

    def clear_faults(self) -> bool:
        """
        Clear all stored fault codes.

        Returns True if successful.
        """
        with self._lock:
            if not self._connected:
                raise KWPError("Not connected")

            self._send_block(BLK_CLEAR_DTC, [])
            block_type, _ = self._receive_block()
            return block_type == BLK_ACK

    def basic_setting(self, group: int) -> MeasuringBlock | None:
        """
        Enter basic setting mode for a group.

        Group 8 = CO pot calibration (7A ECU).
        Returns the resulting measuring block, or None on failure.
        """
        with self._lock:
            if not self._connected:
                raise KWPError("Not connected")

            self._send_block(BLK_BASIC_SET, [group])
            block_type, data = self._receive_block()

            if block_type not in (BLK_BASIC_RESP, BLK_MEAS_VALUE):
                return None

            cells = []
            for i in range(len(data) // 3):
                offset = i * 3
                formula = data[offset]
                a, b    = data[offset + 1], data[offset + 2]
                value, unit, display = decode_cell(formula, a, b)
                label = get_cell_label(self._ecu_def, group, i + 1)
                cells.append(MeasuringCell(
                    index=i + 1, formula=formula,
                    raw_a=a, raw_b=b,
                    value=value, unit=unit, display=display,
                    label=label,
                ))

            return MeasuringBlock(group=group, cells=cells)

    def keep_alive(self):
        """
        Send ACK to keep the connection alive.

        KWP1281 requires periodic communication — call this if no
        other commands have been sent for >1 second.
        """
        with self._lock:
            if self._connected and self._ser and self._ser.is_open:
                try:
                    self._send_block(BLK_ACK, [])
                    self._receive_block()
                except KWPError:
                    self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def ecu_id(self) -> ECUIdentification | None:
        return self._ecu_id

    # ── Cable detection ───────────────────────────────────────────────────────

    def _detect_cable(self) -> str:
        """
        Detect cable type from USB VID/PID.

        Legacy Ross-Tech KKL-USB: VID=0x0403, PID=0xC33A (or similar)
        FTDI generic KKL:         VID=0x0403, PID=0x6001 (standard)
        CH340 KKL:                VID=0x1A86, PID=0x7523

        Note: current Ross-Tech HEX-V2 cables do NOT create COM ports
        and will never appear in this scan.
        """
        try:
            ports = serial.tools.list_ports.comports()
            for p in ports:
                if p.device == self.port:
                    vid = p.vid or 0
                    pid = p.pid or 0
                    log.debug(f"Cable VID={vid:#06x} PID={pid:#06x}")

                    # Legacy Ross-Tech KKL-USB cables (discontinued)
                    if vid == 0x0403 and pid in (0xC33A, 0xC33B, 0xC33C, 0xC33D, 0xFF00):
                        return CABLE_ROSS_TECH
                    # Generic FTDI KKL (recommended cable)
                    if vid == 0x0403:
                        return CABLE_FTDI
                    # CH340
                    if vid == 0x1A86:
                        return CABLE_CH340
        except Exception:
            pass

        log.warning(f"Could not detect cable type for {self.port}, "
                    "defaulting to FTDI")
        return CABLE_FTDI
