<h1 align="center">smi-flash-id-linux</h1>

<p align="center">
  在纯 Linux 下通过 <code>SG_IO</code> 读取慧荣 SM2259XT/XT2 SATA SSD 的真 NAND Flash ID（纯标准库，零依赖）。
</p>

<p align="center">简体中文 | <a href="README.en.md">English</a></p>

<p align="center">
  <a href="https://github.com/HeisenbugChan/smi-flash-id-linux/actions/workflows/ci.yml"><img src="https://github.com/HeisenbugChan/smi-flash-id-linux/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/python-3.8%2B-3776ab?style=flat" alt="Python 3.8+" />
  <img src="https://img.shields.io/badge/license-MIT-green?style=flat" alt="MIT License" />
</p>

<p align="center">
  <a href="#协议原理">协议原理</a> ·
  <a href="#用法">用法</a> ·
  <a href="#安全设计">安全设计</a> ·
  <a href="#设计取舍">设计取舍</a> ·
  <a href="#已测样本">已测样本</a>
</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/protocol-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/protocol-light.svg" />
    <img alt="SMI Magic-LBA Protocol and Safety Gates" src="assets/protocol-light.svg" width="820" />
  </picture>
</p>

慧荣 SATA 盘 SMART 厂商区里的颗粒代号（如 `B1600`）是固件写死的配置字段，换颗粒混用批次上不一定跟着改，出现过同为 `B1600` 却是 QLC 的实测记录，只能当线索、不能当铁证。真正可靠的是主控现场从颗粒读回的 Flash ID；Windows 下有 vlo 的工具能读，Linux 下此前没有能用的实现，本工具补上这一块，不需要 sg3-utils，不需要 Windows。

## 协议原理

全部封装在标准 16 字节 ATA PASS-THROUGH(16) 里，不需要厂商专用 opcode，通过 Linux 的 SG_IO ioctl 发送：

1. **握手解锁（纯只读）**：连续发 7 条 READ SECTORS (`0x20`)，LBA 依次为 `0x0001 → 0x55aa → 0x00aa → 0xaa00 → 0x0055 → 0x5500 → 0x55aa`。固件识别出序列后，第 7 次读回带 `ISP2`、`SM2259XAd` 等标志的响应扇区，不再是磁盘数据。
2. **触发参数表导出（固件拦截写入）**：把第 7 次返回的 512 字节前两字节改成 `f0 04`，用 WRITE SECTORS (`0x30`) 发往 LBA `0x0789`。解锁态下固件把这条写当指令在内存里拦截，**不落盘**（实测 LBA 1929 写后 UNCHANGED）。
3. **读取并解析**：再读 LBA `0x55aa`，返回以 `SM2259PARA` 开头的参数表，偏移 `0xf0..0xf7` 就是 8 字节真 Flash ID；收尾读 `0x55aa`、`0x0000`、`0x55aa` 并暂停 200 ms。

## 用法

需要 root（或对目标块设备有读写权限），Python 3.8+。

```bash
# 第一阶段：只读握手，确认签名（不写任何东西）
sudo python3 smi_flash_id.py /dev/sda

# 第二阶段：签名通过后，显式允许写触发，读真 Flash ID
sudo python3 smi_flash_id.py /dev/sda --yes-write --backup-dir /path/on/another/disk
```

也可以 `pip install .` 后用 `smi-flash-id` 命令（参数相同）。

输出示例（实测样本）：

```
[handshake] signature check: OK (ISP2/SM2259 found)
[backup] LBA 0x000789 -> /path/sda_lba0789_20261220-234500.bin
[trigger] WRITE SECTORS f0 04... to LBA 0x000789
[verify] LBA 1929 (0x0789): UNCHANGED
[result] Flash ID: 2c a4 08 32 a1 00 00 00
[result] NAND: Micron 64L B16A TLC (美光 64 层 B16A TLC)
```

<details>
<summary>完整参数表</summary>

| 参数 | 说明 |
|---|---|
| `device` | 整块盘的块设备，如 `/dev/sda`（不要传分区） |
| `--yes-write` | 允许写触发阶段；不加则只跑只读握手 |
| `--backup-dir DIR` | LBA `0x789` / `0x55aa` 原扇区备份目录（默认当前目录，建议放另一块盘上） |
| `--allow-mounted` | 设备已挂载时仍允许写阶段（不推荐，并发文件系统 I/O 可能破坏握手） |
| `--restore-if-changed` | 若写后 LBA `0x789` 发生变化，自动用备份恢复（默认只报告并给出手动恢复命令） |
| `--timeout-ms N` | 每条 SG_IO 命令超时（默认 10000） |
| `--json` | 额外输出一行 JSON 结果 |
| `--version` | 输出版本号 |

</details>

## 安全设计

- **默认只读**：不加 `--yes-write` 时只发 7 条读命令。
- **签名锁**：写阶段前强制校验第 7 扇区含 `ISP2` 或 `SM2259` 特征；校验不过立即中止，绝不发写命令——防止误伤非慧荣硬盘。
- **备份与复核**：握手开始前就经 SG_IO 直读备份 LBA `0x789` 与 `0x55aa` 原扇区，确保握手解锁与触发写之间零插队 I/O；写后同样经 SG_IO 直读复核 LBA `0x789`（绕开内核页缓存，避免假报），比对并报告 `UNCHANGED` / `CHANGED`。`CHANGED` 时打印备份路径与恢复命令，默认不自动恢复（`--restore-if-changed` 可显式开启，恢复也走 SG_IO 写并直读复验）。
- **参数表校验**：返回头含 `PARA`（如 `SM2259PARA`）才解码 `0xf0` 处的 Flash ID；头不对直接报错并 dump 十六进制。
- **挂载保护**：检测 `/proc/mounts`，设备或其分区已挂载时默认拒绝写阶段。

## 设计取舍

- **直接 `ctypes` + `ioctl(SG_IO)`，而不是调用 `sg_raw`**：零外部工具依赖，单文件拷过去就能跑；能直接拿到并解析 ATA sense buffer，错误信息带 ATA error/status 寄存器；协议核心与传输层分离（`SmiFlashIdReader` 只依赖一个 transport 接口），CI 里用 mock transport 就能覆盖握手顺序、签名锁、解码等全部逻辑，无需真实硬件。
- **两阶段执行 + 签名锁 + 写前备份复核**：写触发用的是未公开的厂商协议，对这类操作采用 fail-closed 策略——默认只读、写必须显式确认、签名不过绝不写、写前备份写后复核。宁可读不到，也不误写一块非慧荣硬盘。
- **只匹配显式 Flash ID 字典**：字典只收录确切已知的 ID；未知颗粒只输出原始 ID 和首字节对应的厂商，不做猜测性的 TLC/QLC 推断。查颗粒这种事，报“未知”比报错强。

## 已测样本

| 设备 | 主控 | 固件 | Flash ID | 颗粒 |
|---|---|---|---|---|
| Acer RE100 256GB (2.5" SATA) | SM2259XAd | Y0625A0 | `2c a4 08 32 a1 00 00 00` | 美光 64L B16A TLC |

2026-12-20 实测通过，写触发后 LBA 1929 复读比对 UNCHANGED。欢迎补充其他型号/固件的实测结果（附只读握手输出即可）。

<details>
<summary>参考 CDB 字节布局</summary>

与 `sg_raw` 等价的 ATA PASS-THROUGH(16) CDB（device `0xe0`、count 1、features 0）：

```
读: 85 08 0e 00 00 00 01 00 <lba_low> 00 <lba_mid> 00 <lba_high> e0 20 00
写: 85 0a 06 00 00 00 01 00 89 00 07 00 00 e0 30 00
```

协议字节 `0x08` = PIO Data-In、`0x0a` = PIO Data-Out；标志位读 `0x0e`、写 `0x06`（BYT_BLOK + T_LENGTH=扇区数，读另加 T_DIR；不置 CK_COND，成功为 GOOD，ATA 错误走 CHECK CONDITION + sense）。

</details>

<details>
<summary>详细风险说明</summary>

- 不同固件版本行为可能不同。本协议只在上表样本上实测过；签名锁和备份复核就是为此准备的，但仍**建议优先在非系统盘上使用**，或至少确认只读握手签名通过、备份落在另一块盘上再跑写阶段。
- 理论最坏情况：固件不拦截触发写时，LBA 1929 会被真实覆盖。工具会检测并报告 `CHANGED` 并给出恢复命令，但恢复前该扇区数据是错的——这也是备份必须放另一块盘的原因。
- 不要在握手/触发期间对目标盘做其他 I/O；并发读写可能使握手失效（只会读不到，不伤盘）。
- 本工具只读颗粒信息，不刷固件、不开卡、不改任何配置。不要拿它去替代 MPTool。

</details>

## 与 ssd-flash-id 的区别

开源项目 [pseudolabel/ssd-flash-id](https://github.com/pseudolabel/ssd-flash-id) 的慧荣 SATA 路径也用了魔法 LBA 读，但它跳过了完整的 7 步握手、也没有 `f0 04` 写触发，直接把未解锁状态下读回的普通扇区当 Flash ID 解析，因此读出的是乱码。本工具实现的是完整三步流程，与该项目无代码关系；如果你更喜欢 Rust 生态，把这套流程移植过去给它提 PR 也是很好的路线。

## Clean-room 声明

本工具为协议互操作性目的的 clean-room 实现：协议行为来自黑盒实测观察，代码全部自行编写。仓库中**不包含**任何第三方二进制（如 `smi_flash_id.exe`），也不包含任何反汇编代码。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

测试使用 mock transport，不触碰任何真实设备，覆盖：握手 LBA 顺序、CDB 字节布局、签名失败时绝不发写命令、缺 `--yes-write` 时不写、完整序列与 Flash ID 解码、挂载检测。CI 在 Python 3.8 / 3.10 / 3.12 上自动运行。

## 协议

MIT License，见 [LICENSE](LICENSE)。
