#!/usr/bin/env python3
"""Read the real NAND Flash ID from Silicon Motion SM2259XT/XT2 SATA SSDs on Linux.

Clean-room implementation of the controller's "magic LBA" protocol, written
from black-box protocol observations for interoperability.  It contains no
third-party binary code and no disassembly.

Protocol summary (verified on an Acer RE100 256GB, SM2259XAd, FW Y0625A0):

1. Handshake (read-only): issue READ SECTORS (0x20) for the LBA sequence
   0x0001, 0x55aa, 0x00aa, 0xaa00, 0x0055, 0x5500, 0x55aa.  The seventh
   sector is a firmware response (contains ISP2 / SM2259 markers), not disk
   data.
2. Trigger: change the first two bytes of that sector to f0 04 and WRITE
   SECTORS (0x30) it to LBA 0x0789.  In the unlocked state the firmware
   intercepts this write in memory; it does not reach the media (verified:
   LBA 1929 unchanged after the sequence).
3. Read LBA 0x55aa again: a parameter table starting with e.g. SM2259PARA.
   Bytes 0xf0..0xf7 are the 8-byte NAND Flash ID.  Closing reads are
   0x55aa, 0x0000, 0x55aa, followed by a 200 ms pause.

All commands are plain ATA commands carried in a standard 16-byte
ATA PASS-THROUGH(16) CDB sent through the Linux SG_IO ioctl.  No vendor
opcode and no sg3-utils dependency.

Safety model:
  * Default mode is read-only: only the seven handshake reads run.
  * The write stage requires an explicit --yes-write.
  * Original sectors at LBA 0x789 and 0x55aa are backed up via direct SG_IO
    reads BEFORE the handshake so no extra I/O interrupts handshake -> write.
  * Before any write, the seventh handshake sector must contain an ISP2 or
    SM2259 signature; otherwise the tool aborts without writing.
  * After the closing reads exit vendor mode, LBA 0x789 is re-read via direct
    SG_IO (bypassing the Linux page cache) and compared byte-for-byte.

MIT License.  See README.md for risks and tested hardware.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import stat
import struct
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

__version__ = "0.1.0"

SECTOR_SIZE = 512
HANDSHAKE_LBAS = (0x0001, 0x55AA, 0x00AA, 0xAA00, 0x0055, 0x5500, 0x55AA)
TRIGGER_LBA = 0x0789
PARAM_LBA = 0x55AA
CLOSING_LBAS = (0x55AA, 0x0000, 0x55AA)
ATA_READ_SECTORS = 0x20
ATA_WRITE_SECTORS = 0x30
ATA_DEVICE = 0xE0
TRIGGER_PREFIX = b"\xf0\x04"
FLASH_ID_OFFSET = 0xF0
SIGNATURES = (b"ISP2", b"SM2259")

# First five Flash ID bytes -> human readable NAND description.
# Only well-documented IDs are listed; unknown IDs are reported as hex only,
# never guessed as TLC/QLC.
KNOWN_FLASH_IDS = {
    "2ca40832a1": "Micron 64L B16A TLC (美光 64 层 B16A TLC)",
    "2cc30832ea": "Micron 176L B47R TLC (美光 176 层 B47R TLC)",
    "2cd31c32c6": "Micron 96L N28A QLC (美光 96 层 N28A QLC)",
}

# First Flash ID byte -> NAND vendor (fallback when the exact ID is unknown).
VENDOR_BY_FIRST_BYTE = {
    0x2C: "Micron/Intel (美光/英特尔)",
    0x89: "Intel (英特尔)",
    0xAD: "SK hynix (海力士)",
    0xEC: "Samsung (三星)",
    0x98: "Toshiba/Kioxia (东芝/铠侠)",
    0x45: "SanDisk (闪迪)",
}


class SmiError(Exception):
    """Base class for expected, user-facing errors."""


class SignatureError(SmiError):
    """Handshake response did not contain the expected firmware signature."""


class ParaError(SmiError):
    """Parameter table header check failed."""


class TransportError(SmiError):
    """SG_IO / ATA command failed."""


def build_ata_passthrough_cdb(
    command: int,
    lba: int,
    *,
    count: int = 1,
    device: int = ATA_DEVICE,
    features: int = 0,
    write: bool = False,
) -> bytes:
    """Build a 16-byte ATA PASS-THROUGH(16) CDB.

    Layout (SAT): 85, protocol<<1, flags, features_ext, features,
    count_ext, count, lba_low_ext, lba_low, lba_mid_ext, lba_mid,
    lba_high_ext, lba_high, device, command, control.

    Protocol 4 = PIO Data-In, 5 = PIO Data-Out.  Flags set BYT_BLOK and
    T_LENGTH=sector count; reads also set T_DIR.  CK_COND is intentionally
    left clear so success is a plain GOOD status and ATA errors surface as
    CHECK CONDITION with sense data.
    """
    if not 0 <= lba <= 0xFFFFFF:
        raise ValueError(f"LBA out of 24-bit range: {lba:#x}")
    protocol = 5 if write else 4
    flags = 0x06 if write else 0x0E
    return bytes(
        [
            0x85,
            protocol << 1,
            flags,
            0x00,  # features (ext)
            features & 0xFF,
            0x00,  # sector count (ext)
            count & 0xFF,
            0x00,  # LBA low (ext)
            lba & 0xFF,
            0x00,  # LBA mid (ext)
            (lba >> 8) & 0xFF,
            0x00,  # LBA high (ext)
            (lba >> 16) & 0xFF,
            device & 0xFF,
            command & 0xFF,
            0x00,  # control
        ]
    )


def check_signature(sector: bytes) -> bool:
    """True if the seventh handshake sector looks like a firmware response."""
    return any(sig in sector for sig in SIGNATURES)


def decode_flash_id(flash_id: bytes) -> str:
    """Describe an 8-byte Flash ID; unknown IDs are hex + vendor only."""
    if len(flash_id) != 8:
        raise ValueError(f"Flash ID must be 8 bytes, got {len(flash_id)}")
    hex_id = flash_id.hex()
    known = KNOWN_FLASH_IDS.get(hex_id[:10])
    if known:
        return known
    vendor = VENDOR_BY_FIRST_BYTE.get(flash_id[0])
    if vendor:
        return f"unknown exact NAND, vendor {vendor}; TLC/QLC not guessed"
    return "unknown NAND; TLC/QLC not guessed"


def hexdump(data: bytes, *, limit: int = 512) -> str:
    lines = []
    for off in range(0, min(len(data), limit), 16):
        chunk = data[off : off + 16]
        hex_part = " ".join(f"{b:02x}" for b in chunk)
        text = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
        lines.append(f"{off:04x}: {hex_part:<47}  {text}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# SG_IO transport
# ---------------------------------------------------------------------------

SG_IO = 0x2285
SG_DXFER_NONE = -1
SG_DXFER_TO_DEV = -2
SG_DXFER_FROM_DEV = -3


class _SgIoHdr(ctypes.Structure):
    """Linux struct sg_io_hdr (see /usr/include/scsi/sg.h)."""

    _fields_ = [
        ("interface_id", ctypes.c_int),
        ("dxfer_direction", ctypes.c_int),
        ("cmd_len", ctypes.c_ubyte),
        ("mx_sb_len", ctypes.c_ubyte),
        ("iovec_count", ctypes.c_ushort),
        ("dxfer_len", ctypes.c_uint),
        ("dxferp", ctypes.c_void_p),
        ("cmdp", ctypes.c_void_p),
        ("sbp", ctypes.c_void_p),
        ("timeout", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("pack_id", ctypes.c_int),
        ("usr_ptr", ctypes.c_void_p),
        ("status", ctypes.c_ubyte),
        ("masked_status", ctypes.c_ubyte),
        ("msg_status", ctypes.c_ubyte),
        ("sb_len_wr", ctypes.c_ubyte),
        ("host_status", ctypes.c_ushort),
        ("driver_status", ctypes.c_ushort),
        ("resid", ctypes.c_int),
        ("duration", ctypes.c_uint),
        ("info", ctypes.c_uint),
    ]


def _parse_ata_sense(sense: bytes) -> str:
    """Extract ATA error/status registers from descriptor-format sense."""
    # Descriptor format: response code 0x72/0x73, then descriptors.
    # ATA Status Return descriptor: type 0x09, length 0x0c, then
    # extend, error, sector count, lba low/mid/high (ext+cur pairs),
    # device, status.
    if len(sense) >= 8 and sense[0] in (0x72, 0x73):
        pos = 8
        while pos + 2 <= len(sense):
            desc_type, desc_len = sense[pos], sense[pos + 1]
            body = sense[pos + 2 : pos + 2 + desc_len]
            if desc_type == 0x09 and len(body) >= 12:
                return (
                    f"ATA error=0x{body[1]:02x} status=0x{body[11]:02x} "
                    f"device=0x{body[10]:02x}"
                )
            pos += 2 + desc_len
    return ""


class SgIoTransport:
    """ATA commands over SG_IO on an open block-device fd."""

    def __init__(self, fd: int, timeout_ms: int = 10000):
        self.fd = fd
        self.timeout_ms = timeout_ms
        self._libc = ctypes.CDLL("libc.so.6", use_errno=True)

    def ata(self, command: int, lba: int, data_out: Optional[bytes] = None) -> bytes:
        write = data_out is not None
        cdb = build_ata_passthrough_cdb(command, lba, write=write)
        data_buf = ctypes.create_string_buffer(
            data_out if write else b"\x00" * SECTOR_SIZE, SECTOR_SIZE
        )
        cdb_buf = ctypes.create_string_buffer(cdb, len(cdb))
        sense_buf = ctypes.create_string_buffer(64)

        hdr = _SgIoHdr()
        hdr.interface_id = ord("S")
        hdr.dxfer_direction = SG_DXFER_TO_DEV if write else SG_DXFER_FROM_DEV
        hdr.cmd_len = len(cdb)
        hdr.mx_sb_len = len(sense_buf)
        hdr.iovec_count = 0
        hdr.dxfer_len = SECTOR_SIZE
        hdr.dxferp = ctypes.cast(data_buf, ctypes.c_void_p)
        hdr.cmdp = ctypes.cast(cdb_buf, ctypes.c_void_p)
        hdr.sbp = ctypes.cast(sense_buf, ctypes.c_void_p)
        hdr.timeout = self.timeout_ms
        hdr.flags = 0
        hdr.pack_id = 0
        hdr.usr_ptr = None

        ret = self._libc.ioctl(self.fd, SG_IO, ctypes.byref(hdr))
        if ret != 0:
            err = ctypes.get_errno()
            raise TransportError(
                f"SG_IO ioctl failed for ATA cmd 0x{command:02x} LBA 0x{lba:06x}: "
                f"{os.strerror(err)} (errno {err})"
            )
        if hdr.status != 0 or hdr.host_status != 0 or hdr.driver_status != 0:
            sense = sense_buf.raw[: hdr.sb_len_wr]
            detail = _parse_ata_sense(sense)
            raise TransportError(
                f"ATA cmd 0x{command:02x} LBA 0x{lba:06x} failed: "
                f"scsi_status=0x{hdr.status:02x} "
                f"host_status=0x{hdr.host_status:04x} "
                f"driver_status=0x{hdr.driver_status:04x} "
                f"sense={sense.hex()}" + (f" ({detail})" if detail else "")
            )
        if write:
            return b""
        return data_buf.raw[:SECTOR_SIZE]


# ---------------------------------------------------------------------------
# Protocol core (transport-agnostic, unit-testable with a mock)
# ---------------------------------------------------------------------------


@dataclass
class Result:
    handshake_sector: bytes
    signature_ok: bool
    wrote: bool = False
    param_sector: Optional[bytes] = None
    flash_id: Optional[bytes] = None
    description: Optional[str] = None


class SmiFlashIdReader:
    def __init__(self, transport, log: Callable[[str], None] = print):
        self.transport = transport
        self.log = log

    def handshake(self) -> bytes:
        sector = b""
        for i, lba in enumerate(HANDSHAKE_LBAS, 1):
            self.log(f"[handshake {i}/7] READ SECTORS LBA 0x{lba:06x}")
            sector = self.transport.ata(ATA_READ_SECTORS, lba)
            if len(sector) != SECTOR_SIZE:
                raise TransportError(
                    f"handshake step {i}: expected 512 bytes, got {len(sector)}"
                )
        return sector

    def run(
        self,
        *,
        yes_write: bool = False,
        before_write: Optional[Callable[[], None]] = None,
        after_write: Optional[Callable[[], None]] = None,
    ) -> Result:
        """Run the handshake, and optionally the write-trigger & param read.

        Note: do NOT issue disk I/O to the target device inside ``before_write``;
        intervening reads/writes between handshake step 7 and the trigger write
        can exit the controller's unlocked state.  Perform backups before
        calling ``run()``.
        """
        sector = self.handshake()
        ok = check_signature(sector)
        result = Result(handshake_sector=sector, signature_ok=ok)
        self.log(
            "[handshake] signature check: "
            + ("OK (ISP2/SM2259 found)" if ok else "FAILED (no ISP2/SM2259)")
        )
        if not yes_write:
            self.log("[read-only] --yes-write not given; stopping before any write.")
            return result
        if not ok:
            raise SignatureError(
                "handshake signature check failed; refusing to send the "
                "write trigger to a device that did not identify as "
                "SM2259-family firmware. No write was issued."
            )

        if before_write is not None:
            before_write()

        trigger = TRIGGER_PREFIX + sector[2:]
        # Mark the attempt before issuing the write: if the ioctl errors,
        # we cannot know whether the command reached the firmware, so the
        # after_write verification (backup comparison) must still run.
        write_attempted = False
        try:
            self.log(f"[trigger] WRITE SECTORS f0 04... to LBA 0x{TRIGGER_LBA:06x}")
            write_attempted = True
            self.transport.ata(ATA_WRITE_SECTORS, TRIGGER_LBA, trigger)
            result.wrote = True

            self.log(f"[read] READ SECTORS LBA 0x{PARAM_LBA:06x} (parameter table)")
            param = self.transport.ata(ATA_READ_SECTORS, PARAM_LBA)
            result.param_sector = param

            for lba in CLOSING_LBAS:
                self.log(f"[closing] READ SECTORS LBA 0x{lba:06x}")
                self.transport.ata(ATA_READ_SECTORS, lba)
            time.sleep(0.2)
        finally:
            if write_attempted and after_write is not None:
                after_write()

        if b"PARA" not in param[:16]:
            raise ParaError(
                "parameter table header does not contain 'PARA' "
                f"(first 16 bytes: {param[:16]!r}); refusing to decode.\n"
                + hexdump(param)
            )
        flash_id = param[FLASH_ID_OFFSET : FLASH_ID_OFFSET + 8]
        result.flash_id = flash_id
        result.description = decode_flash_id(flash_id)
        self.log(f"[result] Flash ID: {' '.join(f'{b:02x}' for b in flash_id)}")
        self.log(f"[result] NAND: {result.description}")
        return result


# ---------------------------------------------------------------------------
# CLI helpers
# ---------------------------------------------------------------------------


def mounted_sources(mounts_text: Optional[str] = None) -> list:
    if mounts_text is None:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as fh:
            mounts_text = fh.read()
    sources = []
    for line in mounts_text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            # /proc/mounts escapes spaces etc. as \040; device paths rarely
            # contain them, but decode the common case anyway.
            sources.append(parts[0].replace("\\040", " "))
    return sources


def device_is_mounted(device: str, mounts_text: Optional[str] = None) -> bool:
    """True if the device or any of its partitions appears in /proc/mounts."""
    dev = os.path.realpath(device)
    for src in mounted_sources(mounts_text):
        src_real = os.path.realpath(src)
        if src_real == dev:
            return True
        # Partition naming: /dev/sda1, /dev/nvme0n1p1, /dev/mmcblk0p1.
        if src_real.startswith(dev):
            suffix = src_real[len(dev) :]
            if suffix.isdigit() or (
                suffix.startswith("p") and suffix[1:].isdigit()
            ):
                return True
    return False


@dataclass
class Backup:
    paths: dict = field(default_factory=dict)  # lba -> path
    originals: dict = field(default_factory=dict)  # lba -> bytes


def backup_sectors(
    transport, device: str, backup_dir: str, log: Callable[[str], None] = print
) -> Backup:
    """Back up TRIGGER_LBA and PARAM_LBA via direct SG_IO reads BEFORE handshake."""
    os.makedirs(backup_dir, exist_ok=True)
    dev_name = os.path.basename(os.path.realpath(device)) or "device"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = Backup()
    for lba in (TRIGGER_LBA, PARAM_LBA):
        data = transport.ata(ATA_READ_SECTORS, lba)
        if len(data) != SECTOR_SIZE:
            raise SmiError(f"backup SG_IO read at LBA 0x{lba:06x} returned {len(data)} bytes")
        path = os.path.join(backup_dir, f"{dev_name}_lba{lba:04x}_{stamp}.bin")
        with open(path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        backup.paths[lba] = path
        backup.originals[lba] = data
        log(f"[backup] LBA 0x{lba:06x} -> {path}")
    return backup


def verify_trigger_sector(
    transport,
    device: str,
    backup: Backup,
    restore: bool,
    log: Callable[[str], None] = print,
) -> bool:
    """Re-read TRIGGER_LBA via direct SG_IO (bypassing page cache) and compare.

    Returns True if unchanged (or successfully restored), False otherwise.
    """
    now = transport.ata(ATA_READ_SECTORS, TRIGGER_LBA)
    original = backup.originals[TRIGGER_LBA]
    if now == original:
        log(f"[verify] LBA {TRIGGER_LBA} (0x{TRIGGER_LBA:04x}): UNCHANGED")
        return True
    log(
        f"[verify] WARNING: LBA {TRIGGER_LBA} (0x{TRIGGER_LBA:04x}): CHANGED!\n"
        f"  The firmware did not intercept the trigger write.\n"
        f"  Backup: {backup.paths[TRIGGER_LBA]}"
    )
    if restore:
        transport.ata(ATA_WRITE_SECTORS, TRIGGER_LBA, original)
        again = transport.ata(ATA_READ_SECTORS, TRIGGER_LBA)
        ok = again == original
        log(
            "[restore] "
            + ("restored and verified." if ok else "RESTORE FAILED; verify manually!")
        )
        return ok
    log(
        "  To restore manually:\n"
        f"    dd if={backup.paths[TRIGGER_LBA]} of={device} "
        f"bs=512 seek={TRIGGER_LBA} count=1 conv=notrunc,fsync"
    )
    return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="smi_flash_id.py",
        description=(
            "Read the real NAND Flash ID from a Silicon Motion SM2259XT/XT2 "
            "SATA SSD on Linux via SG_IO (magic-LBA protocol). "
            "Default mode is read-only; the write trigger stage requires "
            "--yes-write and a passing firmware signature check."
        ),
        epilog=(
            "Examples:\n"
            "  sudo python3 smi_flash_id.py /dev/sda            # read-only handshake\n"
            "  sudo python3 smi_flash_id.py /dev/sda --yes-write  # full Flash ID read\n\n"
            "Tested on Acer RE100 256GB (SM2259XAd, FW Y0625A0). "
            "Other firmware may behave differently; read README.md first."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version="%(prog)s " + __version__
    )
    parser.add_argument("device", help="block device, e.g. /dev/sda (whole disk, not a partition)")
    parser.add_argument(
        "--yes-write",
        action="store_true",
        help="allow the write trigger stage (WRITE f0 04 to LBA 0x789) after "
        "the signature check passes; without this flag nothing is written",
    )
    parser.add_argument(
        "--backup-dir",
        default=".",
        help="directory for LBA 0x789/0x55aa sector backups (default: current directory; "
        "prefer a directory on a different disk)",
    )
    parser.add_argument(
        "--allow-mounted",
        action="store_true",
        help="allow the write stage even if the device/partitions are mounted (not recommended)",
    )
    parser.add_argument(
        "--restore-if-changed",
        action="store_true",
        help="if LBA 0x789 changed after the trigger write, restore it from backup automatically",
    )
    parser.add_argument(
        "--timeout-ms", type=int, default=10000, help="SG_IO timeout per command (default 10000)"
    )
    parser.add_argument("--json", action="store_true", help="also print a JSON result line")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    device = args.device

    try:
        st = os.stat(device)
    except OSError as exc:
        print(f"error: cannot stat {device}: {exc}", file=sys.stderr)
        return 2
    if not stat.S_ISBLK(st.st_mode):
        print(f"error: {device} is not a block device", file=sys.stderr)
        return 2

    if os.geteuid() != 0:
        print(
            "warning: not running as root; SG_IO on a disk usually requires "
            "root (try: sudo python3 smi_flash_id.py ...)",
            file=sys.stderr,
        )

    if args.yes_write and device_is_mounted(device):
        if not args.allow_mounted:
            print(
                f"error: {device} or one of its partitions is mounted; "
                "refusing the write stage. Unmount it, boot from other media, "
                "or pass --allow-mounted if you really mean it.",
                file=sys.stderr,
            )
            return 2
        print(
            "WARNING: device is mounted and --allow-mounted was given; "
            "concurrent filesystem I/O may break the handshake.",
            file=sys.stderr,
        )

    flags = os.O_RDWR if args.yes_write else os.O_RDONLY
    try:
        fd = os.open(device, flags)
    except OSError as exc:
        hint = " (permission denied: run with sudo)" if exc.errno in (errno.EACCES, errno.EPERM) else ""
        print(f"error: cannot open {device}: {exc}{hint}", file=sys.stderr)
        return 2

    transport = SgIoTransport(fd, timeout_ms=args.timeout_ms)
    backup: Optional[Backup] = None

    def after_write():
        if backup is not None:
            verify_trigger_sector(transport, device, backup, args.restore_if_changed)

    try:
        # Back up original sectors BEFORE handshake so no extra I/O sits
        # between handshake step 7 and WRITE 0x789.
        if args.yes_write:
            backup = backup_sectors(transport, device, args.backup_dir)

        reader = SmiFlashIdReader(transport)
        result = reader.run(
            yes_write=args.yes_write,
            after_write=after_write if args.yes_write else None,
        )
    except SmiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        os.close(fd)

    if args.json:
        print(
            json.dumps(
                {
                    "device": device,
                    "signature_ok": result.signature_ok,
                    "wrote": result.wrote,
                    "flash_id": result.flash_id.hex() if result.flash_id else None,
                    "nand": result.description,
                },
                ensure_ascii=False,
            )
        )
    if not args.yes_write:
        print(
            "[done] read-only handshake finished. "
            + (
                "Signature OK: rerun with --yes-write to read the Flash ID."
                if result.signature_ok
                else "Signature FAILED: this does not look like SM2259-family "
                "firmware; do not run the write stage."
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
