<h1 align="center">smi-flash-id-linux</h1>

<p align="center">
  Read the real NAND Flash ID from Silicon Motion SM2259XT/XT2 SATA SSDs on Linux via <code>SG_IO</code> (pure standard library, zero dependencies).
</p>

<p align="center"><a href="README.md">简体中文</a> | English</p>

<p align="center">
  <a href="https://github.com/HeisenbugChan/smi-flash-id-linux/actions/workflows/ci.yml"><img src="https://github.com/HeisenbugChan/smi-flash-id-linux/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-3.8%2B-3776ab?style=flat" alt="Python 3.8+" />
  <img src="https://img.shields.io/badge/license-MIT-green?style=flat" alt="MIT License" />
</p>

<p align="center">
  <a href="#protocol">Protocol</a> ·
  <a href="#usage">Usage</a> ·
  <a href="#safety-design">Safety design</a> ·
  <a href="#design-trade-offs">Design trade-offs</a> ·
  <a href="#tested-hardware">Tested hardware</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/protocol-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/protocol-light.svg" />
    <img alt="SMI Magic-LBA Protocol and Safety Gates" src="assets/protocol-light.svg" width="820" />
  </picture>
</p>

The NAND code in the SMART vendor area of a Silicon Motion SATA SSD (e.g. `B1600`) is a configuration field written into firmware. In mixed-NAND production batches it does not always change with the actual NAND — the same `B1600` marker has been observed on QLC drives — so it is a clue, not proof. The reliable source is the Flash ID the controller reads back from the NAND itself. Windows has vlo's tool for this; Linux previously had no working implementation. This tool fills that gap: no sg3-utils, no Windows.

## Protocol

Everything is wrapped in standard 16-byte ATA PASS-THROUGH(16) commands sent through the Linux SG_IO ioctl; no vendor-specific opcode is needed:

1. **Handshake unlock (read-only)**: issue 7 READ SECTORS (`0x20`) commands to magic LBAs `0x0001 → 0x55aa → 0x00aa → 0xaa00 → 0x0055 → 0x5500 → 0x55aa`. Once the firmware recognises the sequence, the seventh read returns a response sector carrying `ISP2` / `SM2259XAd` markers instead of disk data.
2. **Trigger parameter-table export (firmware-intercepted write)**: take the 512 bytes returned by step 7, replace the first two bytes with `f0 04`, and WRITE SECTORS (`0x30`) it to LBA `0x0789`. In the unlocked state the firmware intercepts this write in memory; it is **not persisted** (verified: LBA 1929 reads back UNCHANGED).
3. **Read and decode**: read LBA `0x55aa` again to get a parameter table starting with `SM2259PARA`; bytes `0xf0..0xf7` are the 8-byte real Flash ID. Closing reads are `0x55aa`, `0x0000`, `0x55aa`, followed by a 200 ms pause.

## Usage

Requires root (or read/write access to the target block device) and Python 3.8+.

```bash
# Stage 1: read-only handshake, verify the signature (writes nothing)
sudo python3 smi_flash_id.py /dev/sda

# Stage 2: after the signature passes, explicitly allow the write trigger
sudo python3 smi_flash_id.py /dev/sda --yes-write --backup-dir /path/on/another/disk
```

Alternatively `pip install .` and use the `smi-flash-id` command (same arguments).

Example output (tested sample):

```
[handshake] signature check: OK (ISP2/SM2259 found)
[backup] LBA 0x000789 -> /path/sda_lba0789_20261220-234500.bin
[trigger] WRITE SECTORS f0 04... to LBA 0x000789
[verify] LBA 1929 (0x0789): UNCHANGED
[result] Flash ID: 2c a4 08 32 a1 00 00 00
[result] NAND: Micron 64L B16A TLC (美光 64 层 B16A TLC)
```

<details>
<summary>Full option list</summary>

| Option | Description |
|---|---|
| `device` | Block device of the whole disk, e.g. `/dev/sda` (not a partition) |
| `--yes-write` | Allow the write-trigger stage; without it only the read-only handshake runs |
| `--backup-dir DIR` | Directory for the original LBA `0x789` / `0x55aa` sector backups (default: current directory; prefer another disk) |
| `--allow-mounted` | Allow the write stage even if the device is mounted (not recommended; concurrent filesystem I/O may break the handshake) |
| `--restore-if-changed` | If LBA `0x789` changed after the trigger write, restore it from backup automatically (default: report and print the manual restore command) |
| `--timeout-ms N` | SG_IO timeout per command (default 10000) |
| `--json` | Also print a JSON result line |
| `--version` | Print the version |

</details>

## Safety design

- **Read-only by default**: without `--yes-write`, only the seven handshake reads are issued.
- **Signature gate**: before any write, the seventh handshake sector must contain an `ISP2` or `SM2259` marker; otherwise the tool aborts and never issues the write — this prevents touching a non-Silicon-Motion drive.
- **Backup and verification**: the original sectors at LBA `0x789` and `0x55aa` are backed up via direct SG_IO reads *before* the handshake, so no extra I/O sits between the unlock sequence and the trigger write. Afterwards LBA `0x789` is re-read via SG_IO (bypassing the Linux page cache, avoiding false positives) and reported as `UNCHANGED` / `CHANGED`. On `CHANGED` the backup path and restore command are printed; restore is not automatic unless `--restore-if-changed` is given (restore also goes through SG_IO write plus direct re-read verification).
- **Parameter-table check**: the Flash ID at `0xf0` is only decoded if the returned header contains `PARA` (e.g. `SM2259PARA`); otherwise the tool errors out and hexdumps the sector.
- **Mounted-device guard**: `/proc/mounts` is checked; if the device or any of its partitions is mounted, the write stage is refused by default.

## Design trade-offs

- **Direct `ctypes` + `ioctl(SG_IO)` instead of shelling out to `sg_raw`**: zero external tool dependencies — copy one file and run it; the ATA sense buffer is available directly, so errors carry the ATA error/status registers; the protocol core is separated from the transport (`SmiFlashIdReader` depends only on a transport interface), so CI covers handshake order, the signature gate, and decoding with a mock transport and no real hardware.
- **Two stages + signature gate + backup/verify**: the write trigger relies on an undocumented vendor protocol, so the tool is fail-closed — read-only by default, writes require explicit opt-in, a failed signature means no write at all, and every write is preceded by a backup and followed by verification. Failing to read is acceptable; writing to the wrong drive is not.
- **Explicit Flash ID dictionary only**: the dictionary contains only exactly known IDs. Unknown NAND is reported as the raw ID plus the vendor from the first byte, with no guessed TLC/QLC inference. For identifying NAND, "unknown" beats "wrong".

## Tested hardware

| Device | Controller | Firmware | Flash ID | NAND |
|---|---|---|---|---|
| Acer RE100 256GB (2.5" SATA) | SM2259XAd | Y0625A0 | `2c a4 08 32 a1 00 00 00` | Micron 64L B16A TLC |

Verified on real hardware on 2026-12-20; LBA 1929 re-read after the trigger write compared UNCHANGED. Reports from other models/firmware are welcome (read-only handshake output is enough).

<details>
<summary>Reference CDB layout</summary>

ATA PASS-THROUGH(16) CDBs equivalent to the `sg_raw` invocations (device `0xe0`, count 1, features 0):

```
read:  85 08 0e 00 00 00 01 00 <lba_low> 00 <lba_mid> 00 <lba_high> e0 20 00
write: 85 0a 06 00 00 00 01 00 89 00 07 00 00 e0 30 00
```

Protocol byte `0x08` = PIO Data-In, `0x0a` = PIO Data-Out; flags `0x0e` for reads and `0x06` for writes (BYT_BLOK + T_LENGTH = sector count, plus T_DIR for reads; CK_COND is not set, so success is GOOD and ATA errors arrive as CHECK CONDITION + sense).

</details>

<details>
<summary>Detailed risk notes</summary>

- Behaviour may differ across firmware versions. This protocol has only been verified on the sample above; the signature gate and backup/verify exist for exactly this reason, but **prefer a non-system disk**, or at least confirm the read-only handshake signature and put backups on another disk before running the write stage.
- Worst case: if the firmware does not intercept the trigger write, LBA 1929 is really overwritten. The tool detects and reports `CHANGED` with a restore command, but that sector holds wrong data until restored — which is why backups belong on another disk.
- Do not issue other I/O to the target disk during the handshake/trigger; concurrent access may break the handshake (this only prevents reading; it does not harm the disk).
- This tool only reads NAND identification. It does not flash firmware, unlock drives, or change any configuration, and is not a replacement for MPTool.

</details>

## How this differs from ssd-flash-id

The open-source [pseudolabel/ssd-flash-id](https://github.com/pseudolabel/ssd-flash-id) also uses magic-LBA reads on its Silicon Motion SATA path, but it skips the full 7-step handshake and has no `f0 04` write trigger, so it parses ordinary sectors read in the locked state as Flash IDs and returns garbage. This tool implements the complete three-step flow and shares no code with that project; if you prefer the Rust ecosystem, porting this flow there as a PR is a good route too.

## Clean-room statement

This is a clean-room implementation written for protocol interoperability: the protocol behaviour comes from black-box observation on real hardware, and all code was written from scratch. The repository contains **no** third-party binaries (such as `smi_flash_id.exe`) and no disassembly output.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Tests use a mock transport and never touch a real device. They cover handshake LBA order, CDB byte layout, never writing when the signature check fails, never writing without `--yes-write`, the full sequence and Flash ID decoding, and mounted-device detection. CI runs on Python 3.8 / 3.10 / 3.12.

## License

MIT License, see [LICENSE](LICENSE).
