"""
KWPBridge constants.
"""

# TCP port for IPC — derived from ECU part number 266
DEFAULT_PORT = 50266

# K-line baud rate for KWP1281
KWP_BAUD = 10400
KWP1281_BAUDS = [10400, 9600]   # detection order; early Bosch M2.3 (3B/RR) may answer at 9600

# ECU module addresses (KWP1281 logical IDs)
ADDR_ENGINE      = 0x01
ADDR_GEARBOX     = 0x02
ADDR_ABS         = 0x03
ADDR_AIRBAG      = 0x15
ADDR_INSTRUMENTS = 0x17
ADDR_IMMOBILISER = 0x25

# KWP1281 block types
BLK_ACK          = 0x09   # acknowledge
BLK_NACK         = 0x0A   # negative acknowledge  
BLK_READ_GROUP   = 0x29   # read measuring block
BLK_MEAS_VALUE   = 0xE7   # measuring value response
BLK_READ_DTC     = 0x07   # read fault codes
BLK_DTC_RESP     = 0xFC   # fault code response
BLK_CLEAR_DTC    = 0x05   # clear fault codes
BLK_BASIC_SET    = 0x28   # basic setting
BLK_BASIC_RESP   = 0xF4   # basic setting response
BLK_END          = 0x06   # end communication
BLK_ETX          = 0x03   # block terminator (not acknowledged, no checksum in KWP1281)
BLK_ID           = 0xF6   # identification string
BLK_READ_RAM     = 0x01   # read RAM: data [count, page, addr]
BLK_RAM_RESP     = 0xFE   # RAM contents response
BLK_READ_GROUP_OLD = 0x12 # early-dialect group read (Bosch M2.3 3B/RR, 1989-91) -> 0xF4 block
BLK_BASIC_SET_OLD  = 0x11 # early-dialect basic setting

# Timing constants (seconds)
INTER_BYTE_DELAY  = 0.003   # pause before answering a byte with its complement
INTER_BLOCK_DELAY = 0.030   # pause after the ECU's block before we start ours
KWP1281_W4_DELAY  = 0.030   # W4: 25-50 ms between key byte 2 and its complement
KWP1281_BIT_TIME  = 0.200   # 5 baud
KWP1281_READ_POLL = 0.050   # fixed Serial.timeout; byte deadlines are loops over it
BYTE_TIMEOUT      = 1.0     # timeout waiting for a byte
INIT_TIMEOUT      = 2.0     # timeout during slow init

# IPC update interval
IPC_UPDATE_HZ = 10          # target broadcast rate (actual may be lower)

# Cable types
CABLE_ROSS_TECH  = "ross_tech"   # legacy Ross-Tech KKL-USB (discontinued) — had firmware 5-baud init
CABLE_FTDI       = "ftdi"        # FTDI-based dumb KKL cable
CABLE_CH340      = "ch340"       # CH340-based dumb KKL cable
CABLE_AUTO       = "auto"        # detect from USB VID/PID

# ── KWP2000 / ISO 14230 service identifiers ──────────────────────────────────

# Service request IDs
KWP2000_START_COMM          = 0x81   # startCommunication (ISO 14230-2; first request after fast init)
KWP2000_START_SESSION       = 0x10   # startDiagnosticSession
KWP2000_STOP_SESSION        = 0x20   # stopDiagnosticSession (ME7.5 answers NRC 0x11)
KWP2000_STOP_COMM           = 0x82   # stopCommunication: ME7.5 answers C2 and is free at once
KWP2000_ECU_RESET           = 0x11   # ecuReset
KWP2000_SECURITY_ACCESS     = 0x27   # securityAccess (seed/key)
KWP2000_TESTER_PRESENT      = 0x3E   # testerPresent (keep-alive)
KWP2000_READ_DATA_LOCAL     = 0x21   # readDataByLocalIdentifier (measuring blocks)
KWP2000_READ_DTC_STATUS     = 0x18   # readDTCByStatus
KWP2000_CLEAR_DTC           = 0x14   # clearDiagnosticInfo
KWP2000_READ_ECU_ID         = 0x1A   # readEcuIdentification
KWP2000_READ_DATA_PID       = 0x22   # readDataByCommonIdentifier

# Session types (used with 0x10)
KWP2000_SESSION_DEFAULT     = 0x89   # ecuDefault — ME7 uses this, not 0x01
KWP2000_SESSION_STANDARD    = 0x81   # standardDiagnostic
KWP2000_SESSION_EXTENDED    = 0x86   # extendedDiagnostic

# Session bytes connect() offers to 0x10, in order.  The first one the ECU
# accepts is kept (and reused for keep-alive session restarts).  A silent
# header target is given up after the first byte; only a negative response
# moves on to the next byte.  Field reports (issue #1, Audi TT 8N 2003):
# MK60 ABS accepts 0x89; ME7.5 8N0906018CB accepts 0x81 and 0x86.
KWP2000_SESSION_TYPES       = (KWP2000_SESSION_DEFAULT,
                               KWP2000_SESSION_STANDARD,
                               KWP2000_SESSION_EXTENDED)

# Positive response offset (response SID = request SID + 0x40)
KWP2000_POS_OFFSET          = 0x40

# Negative response service ID
KWP2000_NEG_RESPONSE        = 0x7F

# KWP2000 tester/ECU addresses
KWP2000_TESTER_ADDR         = 0xF1
KWP2000_ECU_ADDR            = 0x01   # engine ECU (same as KWP1281); default header target

# ISO 14230 header target(s) to try for a given module address, in order.
# connect() runs fast init + startDiagnosticSession for each and keeps the
# first target that answers.  Modules not listed answer under their own
# address.
#   ABS 0x03 -> 0x28   CONFIRMED on a Bosch/ATE MK60 8N0907379H (Audi TT 8N
#                      2003, issue #1 follow-up by lkusinski); also what
#                      kw1281test's Kwp2000Addressing.cs reports.
#   Engine 0x01 -> 0x10  CONFIRMED on two ME7.5: 8N0906018CB (same report)
#                      and the bench ...032BT (2026-12-02, KW 2031 key bytes
#                      EF 8F).  Both are silent at header 0x01 and 0x11.
#                      0x01 is still tried first.  The TT's ECU rejected
#                      0x21 (NRC 0x12) and 0x18 (NRC 0x10): its measuring
#                      blocks and DTCs are KW1281 only.
KWP2000_HEADER_TARGETS      = {
    ADDR_ENGINE: (ADDR_ENGINE, 0x10),
    ADDR_ABS:    (ADDR_ABS, 0x28),
}

# Header format byte — ISO 14230
# 0x80 = physical addressing, no length in header
# 0xC0 = physical addressing, length in header
KWP2000_FMT_PHYSICAL        = 0x80   # physical addressing; low 6 bits = payload length
KWP2000_FMT_PHYSICAL_LEN    = 0xC0   # (alias kept for callers)
KWP2000_FMT_LEN_MASK        = 0x3F   # length field inside the format byte
# Requests go out as [0x80|len][tgt][src][payload][cks] ("short header").
# The form with a separate length byte, [0x80][tgt][src][len][payload][cks],
# is also legal ISO 14230 but the bench ME7.5 answers it with 7F 81 11
# (serviceNotSupported) while taking the short form (2026-12-02).
# Responses are parsed in either form.

# Fast init timing (seconds)
KWP2000_FAST_INIT_IDLE_S    = 0.300   # W5: bus idle before the wake-up pattern
KWP2000_FAST_INIT_LOW_MS    = 0.025   # 25ms K-line low  (Tini_L)
KWP2000_FAST_INIT_HIGH_MS   = 0.025   # 25ms K-line high (Twup = 50ms total), then
                                      # StartCommunication follows at once

# Keep-alive interval
KWP2000_KEEPALIVE_S         = 1.5    # send testerPresent every 1.5s

# ME7 ECU local identifier for measuring blocks
# 0x21 [local_id] where local_id = block number (1-250)
KWP2000_LOCAL_ID_MEAS       = 0x00   # base — add block number

# ECU identification local IDs
KWP2000_ID_ECU_PARTNUM      = 0x9B   # ECU part number string
KWP2000_ID_ECU_SOFTNUM      = 0x9C   # software version number
