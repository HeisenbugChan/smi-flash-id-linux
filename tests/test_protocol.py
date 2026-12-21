"""Unit tests with a mock transport. No real device is touched.

Run from the project root:  python3 -m unittest discover -s tests -v
(or: python3 -m unittest tests.test_protocol -v)
"""

import importlib.util
import os
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SPEC = importlib.util.spec_from_file_location(
    "smi_flash_id", os.path.join(_HERE, "..", "smi_flash_id.py")
)
smi = importlib.util.module_from_spec(_SPEC)
sys.modules["smi_flash_id"] = smi
_SPEC.loader.exec_module(smi)


def handshake_sector():
    sector = bytearray(512)
    sector[0x00:0x04] = b"ISP2"
    sector[0x2E:0x2E + 10] = b"SM2259XAd\x00"
    return bytes(sector)


def param_sector(flash_id=bytes.fromhex("2ca40832a1000000")):
    sector = bytearray(512)
    sector[0:10] = b"SM2259PARA"
    sector[0xF0:0xF8] = flash_id
    return bytes(sector)


class FakeTransport:
    """Simulates the firmware side of the magic-LBA protocol."""

    def __init__(self, signature=True, para=True, intercept_write=True):
        self.calls = []  # (command, lba, data_out)
        self.signature = signature
        self.para = para
        self.intercept_write = intercept_write
        self.written = False
        self._handshake_idx = 0
        self._closing_remaining = 0
        self.disk = {
            smi.TRIGGER_LBA: b"\xAA" * 512,
            smi.PARAM_LBA: b"\xBB" * 512,
        }

    def ata(self, command, lba, data_out=None):
        self.calls.append((command, lba, data_out))
        if command == smi.ATA_WRITE_SECTORS:
            unlocked = self._handshake_idx == len(smi.HANDSHAKE_LBAS)
            self._handshake_idx = 0
            if unlocked and self.intercept_write:
                self.written = True
                self._closing_remaining = 1 + len(smi.CLOSING_LBAS)
            else:
                self.disk[lba] = data_out
                if unlocked:
                    self.written = True
                    self._closing_remaining = 1 + len(smi.CLOSING_LBAS)
            return b""
        # Reads
        if self._closing_remaining > 0:
            self._closing_remaining -= 1
            if self._closing_remaining == len(smi.CLOSING_LBAS) and lba == smi.PARAM_LBA and self.para:
                return param_sector()
            return bytes(512)
        if self._handshake_idx < len(smi.HANDSHAKE_LBAS) and lba == smi.HANDSHAKE_LBAS[self._handshake_idx]:
            self._handshake_idx += 1
            if self._handshake_idx == len(smi.HANDSHAKE_LBAS):
                return handshake_sector() if self.signature else bytes(512)
            return bytes(512)
        self._handshake_idx = 0
        return self.disk.get(lba, bytes(512))

    @property
    def writes(self):
        return [c for c in self.calls if c[0] == smi.ATA_WRITE_SECTORS]


class TestCdb(unittest.TestCase):
    def test_read_cdb_layout(self):
        cdb = smi.build_ata_passthrough_cdb(0x20, 0x55AA)
        self.assertEqual(
            cdb.hex(), "85080e0000000100aa00550000e02000"
        )
        self.assertEqual(len(cdb), 16)

    def test_write_cdb_layout(self):
        cdb = smi.build_ata_passthrough_cdb(0x30, 0x0789, write=True)
        self.assertEqual(
            cdb.hex(), "850a0600000001008900070000e03000"
        )


class TestHandshake(unittest.TestCase):
    def test_handshake_lba_order(self):
        fake = FakeTransport()
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        reader.handshake()
        self.assertEqual(
            [(cmd, lba) for cmd, lba, _ in fake.calls],
            [(0x20, lba) for lba in smi.HANDSHAKE_LBAS],
        )
        self.assertEqual(
            smi.HANDSHAKE_LBAS,
            (0x0001, 0x55AA, 0x00AA, 0xAA00, 0x0055, 0x5500, 0x55AA),
        )

    def test_read_only_never_writes(self):
        fake = FakeTransport()
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        result = reader.run(yes_write=False)
        self.assertTrue(result.signature_ok)
        self.assertFalse(result.wrote)
        self.assertEqual(fake.writes, [])

    def test_signature_failure_never_writes(self):
        fake = FakeTransport(signature=False)
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        with self.assertRaises(smi.SignatureError):
            reader.run(yes_write=True)
        self.assertEqual(fake.writes, [])


class TestFullRun(unittest.TestCase):
    def test_full_sequence_and_decode(self):
        fake = FakeTransport()
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        result = reader.run(yes_write=True)

        self.assertTrue(result.wrote)
        self.assertEqual(result.flash_id.hex(), "2ca40832a1000000")
        self.assertIn("B16A", result.description)
        self.assertIn("TLC", result.description)

        # Exactly one write: f0 04 + rest of handshake sector, to LBA 0x789.
        self.assertEqual(len(fake.writes), 1)
        cmd, lba, data = fake.writes[0]
        self.assertEqual(lba, 0x0789)
        self.assertEqual(data[:2], b"\xf0\x04")
        self.assertEqual(data[2:], handshake_sector()[2:])

        # After the write: param read, then closing 0x55aa/0/0x55aa.
        post = [(c, l) for c, l, _ in fake.calls[8:]]
        self.assertEqual(
            post,
            [(0x20, 0x55AA), (0x20, 0x55AA), (0x20, 0x0000), (0x20, 0x55AA)],
        )

    def test_para_header_failure(self):
        fake = FakeTransport(para=False)
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        with self.assertRaises(smi.ParaError):
            reader.run(yes_write=True)

    def test_after_write_runs_even_if_trigger_write_errors(self):
        # If the write ioctl errors, whether it reached the firmware is
        # unknown, so the backup verification hook must still run.
        class FailingWriteTransport(FakeTransport):
            def ata(self, command, lba, data_out=None):
                if command == smi.ATA_WRITE_SECTORS:
                    self.calls.append((command, lba, data_out))
                    raise smi.TransportError("simulated ioctl failure")
                return super().ata(command, lba, data_out)

        events = []
        fake = FailingWriteTransport()
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        with self.assertRaises(smi.TransportError):
            reader.run(
                yes_write=True,
                before_write=lambda: events.append("before"),
                after_write=lambda: events.append("after"),
            )
        self.assertEqual(events, ["before", "after"])
        self.assertEqual(len(fake.writes), 1)

    def test_hooks_called_around_write(self):
        events = []
        fake = FakeTransport()
        reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
        reader.run(
            yes_write=True,
            before_write=lambda: events.append("before"),
            after_write=lambda: events.append("after"),
        )
        self.assertEqual(events, ["before", "after"])


class TestBackupAndVerify(unittest.TestCase):
    def test_backup_before_handshake_and_sgio_verify_unchanged(self):
        fake = FakeTransport(intercept_write=True)
        with tempfile.TemporaryDirectory() as td:
            backup = smi.backup_sectors(fake, "/dev/sda", td, log=lambda *_: None)
            self.assertEqual(backup.originals[smi.TRIGGER_LBA], b"\xAA" * 512)
            self.assertEqual(backup.originals[smi.PARAM_LBA], b"\xBB" * 512)
            reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
            verified = []
            result = reader.run(
                yes_write=True,
                after_write=lambda: verified.append(
                    smi.verify_trigger_sector(
                        fake, "/dev/sda", backup, restore=False, log=lambda *_: None
                    )
                ),
            )
            self.assertEqual(result.flash_id.hex(), "2ca40832a1000000")
            self.assertEqual(verified, [True])
            # Verify no extra I/O occurred between handshake step 7 and WRITE 0x789.
            seq = [(c, l) for c, l, _ in fake.calls[2:10]]
            self.assertEqual(
                seq,
                [(0x20, lba) for lba in smi.HANDSHAKE_LBAS] + [(0x30, smi.TRIGGER_LBA)],
            )

    def test_verify_detects_changed_and_restores_via_sgio(self):
        fake = FakeTransport(intercept_write=False)
        with tempfile.TemporaryDirectory() as td:
            backup = smi.backup_sectors(fake, "/dev/sda", td, log=lambda *_: None)
            reader = smi.SmiFlashIdReader(fake, log=lambda *_: None)
            restored = []
            reader.run(
                yes_write=True,
                after_write=lambda: restored.append(
                    smi.verify_trigger_sector(
                        fake, "/dev/sda", backup, restore=True, log=lambda *_: None
                    )
                ),
            )
            self.assertEqual(restored, [True])
            self.assertEqual(fake.disk[smi.TRIGGER_LBA], b"\xAA" * 512)


class TestDecode(unittest.TestCase):
    def test_known_ids(self):
        self.assertIn("B16A", smi.decode_flash_id(bytes.fromhex("2ca40832a1000000")))
        self.assertIn("B47R", smi.decode_flash_id(bytes.fromhex("2cc30832ea000000")))
        desc = smi.decode_flash_id(bytes.fromhex("2cd31c32c6000000"))
        self.assertIn("N28A", desc)
        self.assertIn("QLC", desc)

    def test_unknown_id_vendor_fallback_no_guess(self):
        desc = smi.decode_flash_id(bytes.fromhex("ec123456789a0000"))
        self.assertIn("Samsung", desc)
        self.assertIn("not guessed", desc)
        desc = smi.decode_flash_id(bytes.fromhex("0011223344556677"))
        self.assertIn("unknown", desc)


class TestMounted(unittest.TestCase):
    MOUNTS = (
        "/dev/sda1 /boot vfat rw 0 0\n"
        "/dev/sdb2 /home ext4 rw 0 0\n"
        "tmpfs /run tmpfs rw 0 0\n"
    )

    def test_partition_mounted(self):
        # realpath on nonexistent /dev paths is identity on Linux.
        self.assertTrue(smi.device_is_mounted("/dev/sda", self.MOUNTS))
        self.assertTrue(smi.device_is_mounted("/dev/sdb", self.MOUNTS))

    def test_not_mounted(self):
        self.assertFalse(smi.device_is_mounted("/dev/sdc", self.MOUNTS))
        # Prefix trap: /dev/sda must not match /dev/sdaa1-style names via
        # a non-numeric suffix.
        mounts = "/dev/sdaa1 /mnt ext4 rw 0 0\n"
        self.assertFalse(smi.device_is_mounted("/dev/sda", mounts))


if __name__ == "__main__":
    unittest.main()
