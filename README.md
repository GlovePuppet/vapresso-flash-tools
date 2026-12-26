# Vaporesso SPI NOR / MCU firmware tools

## Introduction

This repository contains the tooling needed to archive, inspect and modify a
Vaporesso board built around a Chipsea CS32F031 microcontroller and an 8 MiB
SPI NOR flash:

- **SRAM-resident C helper** (`src/`): reads, erases and programs the external
  SPI NOR flash, and can also dump the MCU's own 64 KiB on-chip firmware.  It
  is loaded into SRAM and never executes from (or writes to) the on-chip
  flash.
- **`vtool.py`**: Python/pyOCD host tool that loads the helper into SRAM over
  SWD (CMSIS-DAP probe) and drives it with a chunked handshake.
- **`tools/`**: Python tools that extract every asset from an 8 MiB NOR dump
  into PNGs + a manifest, and rebuild an 8 MiB flash image from that output.

The stock NOR holds the complete UI artwork (theme atlases, sprites and
animation frames).  Because the MCU's debug port is exposed on the USB-C
connector, the same probe that dumps the NOR also reads the MCU's own
firmware, so the whole device can be backed up and restored.

### Target hardware

| Item | Detail |
|---|---|
| **Microcontroller** | Chipsea **CS32F031K8U6** — ARM Cortex-M0, 64 KiB flash at `0x08000000`, 8 KiB SRAM at `0x20000000`.  Stock clock is 36 MHz SYSCLK (HSI/2 × 9 PLL), APB2 /1 → SPI1 18 MHz. |
| **Flash** | Puya **P25D64SH**, 64 Mbit (**8 MiB**), JEDEC ID `85 60 17`, 3-byte addressing, SPI mode 3, 256-byte page program. |
| **LCD controller** | 4-wire SPI TFT controller, write-only (panel SDA is not wired to MISO, so its ID register cannot be read).  Controller RAM is **128×160** (10-column offset); visible glass is **108×160**.  The stock init table (`0x080055dc`) uses the ST77xx MIPI command subset with vendor-extended banks (`0xFF 0xA5` unlock, paired `0x70–0x7F`/`0xA0–0xAF` trims) — the register layout matches a NewVision NV3007-class controller.  Exact part is not confirmed. |
| **LCD resolution** | **108×160** RGB565, portrait by default (`MADCTL 0xC0`); 160×108 in landscape; RGB565 big-endian pixels. |
| **Debug port** | SWD on the USB-C connector (SBU2 / B8 = SWCLK, SBU1 / A8 = SWDIO), see below. |

### Firmware SDK

The stock firmware appears to be built with the **Chipsea CS32F0xx DFP**
(Chipsea's STM32F0-style HAL/SDK), not ST's SPL: it uses DFP names and
macros such as `SystemInit()` / `SystemCoreClockUpdate()`, `gpio_mode_set()`
/ `gpio_mf_config()`, `dma_init()` / `dma_transfer_config()`, the
`__RCU_AHB_CLK_ENABLE()` / `__RCU_APB2_CLK_ENABLE()` clock macros and the
CS32 peripheral register layouts.  The helper in this repository talks to the
same registers directly and needs no CMSIS pack.

### Credit

The SWD access used here follows the discovery that the USB-C connector can
carry SWD on its sideband pins (documented as the CC pins being used for SWD
on similar boards).  Credit for discovering and documenting this goes to
schlae and the [**VapeRE**](https://github.com/schlae/VapeRE) project
(<https://github.com/schlae/VapeRE>).

### Confirmed IO / pin allocations

| Signal | MCU pin | Notes |
|---|---|---|
| SPI1 SCK (NOR set) | PB3 | AF0; selected by `bus_nor()` |
| SPI1 MISO (NOR set) | PB4 | AF0, pull-up |
| SPI1 MOSI (NOR set) | PB5 | AF0 |
| SPI NOR `/CS` | PA15 | GPIO, idle high; also keeps the NOR off the shared bus while the LCD is used |
| SPI1 SCK (LCD set) | PA5 | AF0; same SPI1, alternate pin set |
| SPI1 MOSI (LCD set) | PA7 | AF0 |
| LCD D/C | PA6 | GPIO, low = command, high = data |
| LCD `/CS` | PB7 | GPIO, active low; pulsed for every byte |
| LCD reset | PA4 | GPIO, active low |
| LCD backlight | PA8 | GPIO, active low (held low = on) |
| Auxiliary display line | PB2 | GPIO, driven low by the stock init |
| Single-wire / charger bus clock | PA9 | bit-banged, idle high |
| Single-wire / charger bus data | PA10 | bit-banged, idle high, sampled for ACK |
| Power hold | PF1 | GPIO, driven high |
| Charger / board control | PA12 | GPIO output, low |
| NTC measurement power gate | PB6 | GPIO output, low |
| SWDIO | PA13 | SWD (kept in AF mode by the stock firmware), routed to USB-C SBU1 (A8) |
| SWCLK | PA14 | SWD (kept in AF mode by the stock firmware), routed to USB-C SBU2 (B8) |
| USB-C SBU1 (adapter A8) | — | Target SWDIO |
| USB-C SBU2 (adapter B8) | — | Target SWCLK |

SPI1 is shared between the NOR and the LCD by switching the pin set
(`bus_nor()` / `bus_lcd()`); only one device drives the clock/data lines at a
time.

## C and Python prerequisites

### C prerequisites

| Requirement | Why |
|---|---|
| `arm-none-eabi-gcc` (GNU Arm Embedded Toolchain) | cross-compiler for the Cortex-M0 helper |
| GNU `make` | drives the helper build |

No CMSIS, no libc and no startup files from a pack are needed — the build
uses only `-lgcc`, the local `include/stm32f0_min.h` and `src/startup.c`.

On Debian/Ubuntu:

```sh
sudo apt install gcc-arm-none-eabi make
```

### Python prerequisites

| Requirement | Why |
|---|---|
| Python **3.9+** | `vtool.py` and the asset tools |
| **pyOCD** (`pip install pyocd`) | SWD probe driver and memory access used by `vtool.py` |
| `pyusb` (pulled in by pyOCD) | USB access for CMSIS-DAP v2 probes |
| `libusb-1.0` (system library) | what `pyusb` binds to on Linux |

`tools/asset_extract.py`, `tools/build_image.py` and
`tools/make_asset_tables.py` use only the Python standard library (no Pillow,
numpy or other packages).

Recommended install in a virtual environment:

```sh
python3 --version          # 3.9 or newer
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install pyocd
```

On Linux, make sure the probe is accessible to your user (udev rule
`49-cmsis-dap.rules` from the pyOCD distribution, or run `pyocd list` once to
check); on Windows/macOS pyOCD usually works without extra steps.

## Building the C code

From the repository root:

```sh
make            # builds build/spi_nor_ram.elf and build/spi_nor_ram.bin
make verify     # checks SP, Thumb reset vector and image size
make size       # section sizes
make clean
```

`make` produces a flat SRAM image linked at `0x20000000`
(`build/spi_nor_ram.bin`) which `vtool.py` loads with the probe.  Optional
build-time choices:

| Variable | Meaning |
|---|---|
| `LCD_ROTATION=0..3` | Panel rotation: `0`/`2` portrait 108×160, `1`/`3` landscape 160×108 (default `0`, the stock boot orientation) |
| `SPI_RX_DELAY=n` | Receive settle delay in polling passes (default `8`) |

There is no link against the Chipsea DFP or any vendor SDK; the helper is
self-contained.

## Connecting a Pico Probe to a USB-C passthru

The SWD signals are available on the USB-C connector, so a **USB-C
female-to-female passthrough adapter** can break out the pins without
opening the device.  These adapters are commonly sold as USB-C
"breakout"/"passthru" boards; one example that has been used is:

<https://www.amazon.com/Cermant-Female-Double-Connector-Transfer/dp/B0F4R2R7DW/ref=sr_1_2_sspa?crid=2HF3V634KCC6E&dib=eyJ2IjoiMSJ9.l1Oe887HNMzjWdb8caPlvnplqMWto0VqSSXEIjHxND1Q7rHLzHFbfR7XyRHum_CbA3thFHImrwJ2uZaHdG2A3pkU9Aul7oBKzvuLWRTxCSQUGW1N0xAef4ZgIEx3u-UnPti1-GSzNpMdFOW4yNe2zzrTTgR-KgEktOQ4Hd46yiGVU8PTWHHCYY-5Ro5fNwS4jPwLgLpT219F9ieDvtv6mBJgr0KqMXREQg8mBZwaYDU.pNSsAoGT37uiT8KwyIVboTpuqQUWIS5lFGO1WVKABHY&dib_tag=se&keywords=usb%2Bc%2Bbreakout&qid=1797970461&sprefix=usb%2Bc%2Bbreakout%2Caps%2C202&sr=8-2-spons&sp_csd=d2lkZ2V0TmFtZT1zcF9hdGY&th=1>

The two USB-C receptacles of the passthrough are wired straight through;
insert it between the board and a USB-C plug/cable (or use the exposed
pads/legs of the breakout) and connect the probe to the USB-C signals.

Use a **Raspberry Pi Pico running CMSIS-DAP probe firmware** (for example
Raspberry Pi's `debugprobe` or a picoprobe/CMSIS-DAP build) on its USB port,
and wire:

| Pico pin | Adapter pin | Target signal |
|---|---|---|
| `GND` | `GND` | Target GND |
| `GP2` | `B8` (SBU2) | Target SWCLK |
| `GP3` | `A8` (SBU1) | Target SWDIO |

Notes:

- On the Pico, GP2 is physical pin 4 and GP3 is physical pin 5; any Pico
  ground pin (e.g. physical pin 3, 8, 13, 18, 23, 28, 33 or 38) is fine.
- Leave the Pico's 3V3 pin unconnected — the board is powered by its own
  battery.  The SWD pins are not 5 V tolerant, so do not feed 5 V into them.
- The probe must enumerate as a CMSIS-DAP probe (pyOCD's default).  Use
  `./vtool.py --diag` first to confirm the probe is seen; the MCU is a
  CS32F031 clone, so pyOCD's generic `cortex_m` target is used (no CMSIS
  pack is needed).
- The target's GND and SWD pins are exposed through the USB-C SBU1/SBU2 pins
  and shield; if your board is different, re-check the SBU mapping before
  connecting the probe.

## Running the flash tools

The helper is loaded into **SRAM** by `vtool.py`, so the stock firmware in
the on-chip flash stays intact (the `-m` dump only reads it).  When a
command finishes, `vtool.py` resets the MCU so the stock firmware runs
again.

> **Important — wake the MCU first.** The target MCU is awake only briefly
> after you click/press its button.  **Wake up the MCU (press the button)
> immediately before running any `vtool.py` command**; if the tool starts
> while the MCU is asleep the probe cannot attach/read SRAM and the command
> fails or times out.  If you see a timeout, wake the device and run the
> command again.

Typical session:

```sh
. .venv/bin/activate           # if using a virtualenv
make                           # build the helper once
./vtool.py --diag              # optional: probe / timing check
./vtool.py -r nor_dump.bin     # read the 8 MiB NOR flash
./vtool.py -m mcu_fw.bin       # read the 64 KiB MCU on-chip firmware
```

### Dumping / reading

```sh
./vtool.py -r my_dump.bin        # full 8 MiB NOR dump
./vtool.py -m mcu_fw.bin         # 64 KiB MCU firmware dump (0x08000000..0x0800FFFF)
```

- `-r` writes exactly **8 MiB** (`0x000000`..`0x800000`).  The helper streams
  the whole device in 3 KiB chunks, checks an additive checksum on each chunk
  and updates a progress percentage on the panel.  A full dump takes about
  **70 s** at 10 MHz SWD.
- `-m` writes exactly **64 KiB** — the MCU's own code flash.  It uses the
  same helper and chunk protocol (`"MCUF"` magic), shows **MCU** with a
  0–100% figure on the panel and returns to the idle screen afterwards.
- `./vtool.py -r ... -f 5000` lowers the SWD clock to 5 MHz if the wiring is
  marginal.  `--probe ID` picks a probe when several are attached;
  `--target NAME` overrides pyOCD's target (default `cortex_m`).
- `make dump` and `make dump-mcu` are convenience wrappers for the two
  commands above.

### Erasing and writing the NOR

```sh
./vtool.py -e                    # chip erase (0x60), ~7 s
./vtool.py -w image.bin          # erase, then program all 8 MiB
./vtool.py -w image.bin --no-erase   # program over known-blank flash
./vtool.py -v image.bin          # compare all 8 MiB against a file
```

- `-w/--write FILE` requires a file of **exactly 8 MiB**.  By default it
  chip-erases first; `--no-erase` skips the erase (use only when the flash
  is already blank/known state).  The panel shows **Writing** and progress.
- `-v/--verify FILE` reads the whole device and compares it byte-for-byte
  with an 8 MiB file; it reports the first differing offset and exits
  non-zero on a mismatch.
- `-e/--erase` erases the whole NOR (`0x60`), not just a sector.  After an
  erase the external NOR is blank, so the stock UI has no artwork until a
  full image is written back.
- `-r`, `-m`, `-e`, `-w`, `-v` and `--diag` are mutually exclusive; one is
  required.
- The MCU's on-chip firmware is never written by these tools — only the
  external SPI NOR is erased/programmed.

### Diagnostics

```sh
./vtool.py --diag
```

Prints probe capabilities, halt/resume timing and the helper's JEDEC ID
readout (`mfg=0x85 type=0x60 cap=0x17` for the P25D64SH).

## Running the extract / rebuild tool

The `tools/` directory reverses the NOR image: `asset_extract.py` splits the
8 MiB dump into atlases, individual sprites and animation frames (guided by
tables stored in the MCU firmware), and `build_image.py` composites those
PNGs back into an 8 MiB flash image.  Full option reference is in
[`tools/README.md`](tools/README.md).

### Extract

```sh
python3 tools/asset_extract.py nor_dump.bin extracted/
# or: python3 tools/asset_extract.py --input nor_dump.bin --output extracted/
```

The extractor needs `tools/asset_tables.json` (bundled) for the 16-byte
sprite records and atlas geometry.  Output (`extracted/`):

| Output | Contents |
|---|---|
| `extracted/atlases/*.png` | the 9 source atlases (RGB) |
| `extracted/sprites/<theme>/NNN.png` | 500 unique RGBA sprites, background masked to transparent |
| `extracted/animations/<name>/NNN.png` | 145 animation frames, 108×160 RGB (pod-in/out frames are 106×160) |
| `extracted/manifest.csv` | 739 rows describing every destination file, source record/offset/size, registration offsets and background |
| `extracted/manifest.json` | same data as JSON, only with `--json` |

Atlases and animations are RGB; sprites are RGBA.  Each sprite is matched
against its theme background (clean background sprite or animation frame),
registered to its on-screen position and masked so transparent areas are not
baked into the atlas.  The theme backgrounds are documented in
`tools/README.md`.

To regenerate the metadata from a different MCU firmware revision:

```sh
python3 tools/make_asset_tables.py mcu_fw.bin
```

### Rebuild

```sh
python3 tools/build_image.py extracted/ rebuilt.bin
# keep the boot splash, charge hold slot and atlas gaps from an existing dump:
python3 tools/build_image.py --source extracted/ --output rebuilt.bin \
    --base nor_dump.bin --with-atlases
```

`build_image.py` reads `manifest.csv` plus the `sprites/` and `animations/`
PNGs and writes an **8 MiB** image.  For each sprite it crops the registered
background at the manifest's `screen_x`/`screen_y`, alpha-composites the
sprite, converts to RGB565 big-endian and writes it at `nor_offset` using
the atlas stride.  Animation frames are written directly; duplicate records
are skipped (the canonical row covers the same rectangle).

| Option | Meaning |
|---|---|
| `--base IMAGE` | start from an existing 8 MiB image instead of blank fill; preserves the boot splash, charge hold slot and atlas gaps |
| `--with-atlases` | also write `atlases/*.png`, filling every atlas gap |
| `--fill {ff,00}` | fill byte for a blank image (default `ff` = erased) |
| `--keep-duplicates` | also process alias rows (same rectangle) |

Output guarantees:

- All animation frames and all **black-background atlases** rebuild
  **byte-exactly**.
- `theme_disc`, `theme_pink`, `theme_balloon` and `theme_stars` are
  re-composited over their clean background; transparent areas therefore
  carry the clean theme background rather than the original baked background
  (5–18 % of those atlas bytes differ by design).
- With `--base nor_dump.bin --with-atlases`, feeding back an opaque
  extraction reproduces the original dump **byte-for-byte**, which validates
  placement, stride, RGB565 conversion and duplicate handling.

## Repository layout

```text
.
├── Makefile                  # helper build (arm-none-eabi-gcc)
├── link.ld                   # SRAM layout (0x20000000) and fixed result block
├── include/
│   └── stm32f0_min.h         # minimal register/bit definitions used by the helper
├── src/
│   ├── startup.c             # vector table + reset handler
│   └── main.c                # SPI1, NOR driver, LCD status, MCU firmware dump
├── vtool.py                  # pyOCD host tool (loads and drives the helper)
└── tools/
    ├── asset_extract.py      # 8 MiB NOR dump -> PNGs + manifest
    ├── build_image.py        # PNGs + manifest -> 8 MiB NOR image
    ├── make_asset_tables.py  # MCU firmware -> asset_tables.json
    ├── asset_tables.json     # sprite/atlas/animation metadata from the stock fw
    └── README.md             # detailed extractor/rebuilder reference
```

### How the helper works (SRAM map)

The helper is linked at `0x20000000` and runs from SRAM.  Its fixed
result/request block is:

| Address | Size | Meaning |
|---|---|---|
| `0x20000000` | — | vector table, code, rodata, data |
| `0x20001000` | 3072 B | chunk buffer |
| `0x20001C00` | 4 B | additive checksum of the chunk |
| `0x20001C04` | 4 B | `0xC0DEF00D` = chunk ready / done; write `0` to acknowledge |
| `0x20001C08` | 4 B | start magic |
| `0x20001C14` | 4 B | offset of the chunk |
| `0x20001C18` | 4 B | length of the chunk |
| `0x20001C1C`..`0x20001C30` | — | JEDEC ID / manufacturer / type / capacity / flag |
| `0x20001C40` | 4 B | progress marker (`STAGE`; `11` = idle and ready) |
| `0x20001C4C` | 4 B | erase request (`0x45524153`, `"ERAS"`) |
| `0x20001C50` | 4 B | erase state (`"DONE"` / `"FAIL"`) |
| `0x20002000` | — | initial stack pointer |

Start magics written to `0x20001C08`:

| Magic | Meaning |
|---|---|
| `0x4E4F5245` (`"NORE"`) | stream the whole 8 MiB NOR to the host |
| `0x4655434D` (`"MCUF"`) | stream the 64 KiB on-chip firmware to the host |
| `0x57524954` (`"WRIT"`) | host-to-flash write stream (`"WCHK"` acknowledges each chunk) |
| `0x45524153` (`"ERAS"`) | chip erase (written to `0x20001C4C`) |

Only full transfers are supported.  Chunk size is 3072 bytes; the final read
chunk skips the acknowledgement.  `STAGE` should read `11` before sending a
request.

## Notes and limits

- **Read a full dump before erasing or writing**; keep `nor_dump.bin` and
  `mcu_fw.bin` as backups.
- The helper assumes 8 KiB SRAM (CS32F031); adjust `LENGTH` in `link.ld` if
  your part has less.
- SWD is exposed on the USB-C connector; some boards may need the battery to
  be connected and the MCU awake (button press) for the probe to attach.
- The extractor relies on the stock firmware's sprite tables.  Different
  firmware revisions may need a regenerated `asset_tables.json`
  (`make_asset_tables.py`).
- Pin numbers and roles in this README were recovered from the stock
  firmware and the helper's register-level code; treat them as a starting
  point and verify on your own board before applying power or probes.
