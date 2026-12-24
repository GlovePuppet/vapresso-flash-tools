#!/usr/bin/env python3
"""vtool.py - dump the 8 MiB SPI NOR flash and the MCU firmware through SRAM.

The helper image is loaded into SRAM, started from its own vector table, and
then streams the whole device (or the MCU's 64 KiB on-chip flash, with -m) in
3 KiB chunks.  Each chunk is checked against the helper's additive checksum
before it is written, so a corrupted transfer aborts rather than silently
producing a bad dump.

The progress percentage is also shown on the panel, below "Reading" (and
below "MCU" while the on-chip firmware is being dumped).

Examples:
    vtool.py -r my_dump.bin
    vtool.py -m mcu_fw.bin
    vtool.py -f 5000 -r my_dump.bin
    vtool.py -e
"""

from __future__ import annotations

import argparse
import struct
import sys
import time
from pathlib import Path

# --------------------------------------------------------------------------
# Helper image and SRAM contract (must match build/spi_nor_ram.bin + link.ld)
# --------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_IMAGE = SCRIPT_DIR / "build" / "spi_nor_ram.bin"

SRAM_BASE = 0x20000000

BUF_ADDR = 0x20001000
REG_SUM = 0x20001C00
REG_DONE = 0x20001C04
REG_MAGIC = 0x20001C08
REG_USED = 0x20001C14
REG_JEDEC_ID = 0x20001C1C
REG_JEDEC_MFG = 0x20001C20
REG_JEDEC_TYPE = 0x20001C24
REG_JEDEC_CAP = 0x20001C28
REG_JEDEC_EXT = 0x20001C2C
REG_STAGE = 0x20001C40
REG_ERASE_REQ = 0x20001C4C
REG_ERASE_DONE = 0x20001C50
REG_ERASE_SR = 0x20001C54

REQ_MAGIC = 0x4E4F5245  # "NORE" - start a full read stream
MCU_DUMP_MAGIC = 0x4655434D  # "MCUF" - dump the 64 KiB on-chip firmware
DONE_MAGIC = 0xC0DEF00D
WRITE_MAGIC = 0x57524954  # "WRIT" - start a full write stream
WCHUNK_MAGIC = 0x5743484B  # "WCHK" - host has filled the buffer
WRITE_READY_MAGIC = 0x52454144  # "READ" - helper is ready for chunk 0
ERASE_MAGIC = 0x45524153  # "ERAS"
ERASE_DONE_MAGIC = 0x444F4E45  # "DONE"
ERASE_FAIL_MAGIC = 0x4641494C  # "FAIL"

# Fixed at the request of the tool's owner: whole device, no windowing.
NOR_SIZE = 8 * 1024 * 1024
# The MCU's own code flash: ChipSea CS32F031, 64 KiB at 0x08000000.
MCU_FW_BASE = 0x08000000
MCU_FW_SIZE = 64 * 1024
CHUNK = 3072

POLL_S = 0.0005
FIRST_POLL_S = 0.050  # the helper spends ~0.5 s bringing the panel up
TIMEOUT_S = 5.0
ERASE_TIMEOUT_S = 300.0
DEFAULT_FREQ_KHZ = 10000

# The MCU is a ChipSea CS32F031, an STM32F0-compatible Cortex-M0 clone, so a
# part-specific STM32 target would describe the wrong part.  The helper runs
# from SRAM and only uses core registers, SRAM and (for -m) read access to
# the memory-mapped on-chip flash, so the generic cortex_m target is the
# correct choice and needs no CMSIS pack.
TARGET_CANDIDATES = (
    "cortex_m",
    "stm32f030c8",
    "stm32f030c8tx",
)


# --------------------------------------------------------------------------
# Small memory helpers
# --------------------------------------------------------------------------
def rd_block(target, addr: int, length: int) -> bytes:
    """Read a block as bytes.

    pyOCD versions differ: some return a bytearray, some a list of ints.
    Normalise here so callers can rely on a real bytes object.
    """
    return bytes(target.read_memory_block8(addr, length))


def rd32(target, addr: int) -> int:
    return int.from_bytes(rd_block(target, addr, 4), "little")


def wr32(target, addr: int, value: int) -> None:
    target.write_memory_block8(addr, (value & 0xFFFFFFFF).to_bytes(4, "little"))


# --------------------------------------------------------------------------
# Helper lifecycle
# --------------------------------------------------------------------------
def open_session(ConnectHelper, probe_id, freq_hz, target_name):
    """Open a session, resolving the target name across pyOCD installs.

    Returns (session, target_name_used).  Only "target not recognised" errors
    advance to the next candidate; a busy or missing probe aborts immediately.
    """
    candidates = (target_name,) if target_name else TARGET_CANDIDATES
    last_error = None

    for name in candidates:
        try:
            session = ConnectHelper.session_with_chosen_probe(
                unique_id=probe_id,
                target_override=name,
                options={"frequency": freq_hz},
            )
        except Exception as exc:
            text = str(exc).lower()
            if "not recognized" in text or "not recognised" in text or "unknown target" in text:
                last_error = exc
                continue
            raise
        if session is not None:
            return session, name

    if last_error is not None:
        raise last_error
    raise RuntimeError("no usable pyOCD target")


def load_helper(target, image_path: Path) -> None:
    """Reset, load the image into SRAM, and start it from its vector table."""
    try:
        target.reset_and_halt()
    except AttributeError:  # very old pyOCD
        target.reset()
        target.halt()

    target.write_memory_block8(SRAM_BASE, bytearray(image_path.read_bytes()))

    sp = rd32(target, SRAM_BASE)
    pc = rd32(target, SRAM_BASE + 4) & ~1  # bit 0 is the Thumb marker
    target.write_core_register("sp", sp)
    target.write_core_register("pc", pc)

    # STAGE lives in NOLOAD SRAM, so a previous run's 11 can make wait_stage()
    # return before the helper has started.  Clear it while halted.
    wr32(target, REG_STAGE, 0)


def reset_to_stock(target) -> None:
    """Reset the MCU so the stock firmware in on-chip flash runs again."""
    try:
        target.reset()
        target.resume()
    except Exception:
        pass


def wait_stage(target, minimum: int, timeout: float = 10.0) -> int:
    """Wait until the helper has entered its request loop (stage >= minimum)."""
    deadline = time.monotonic() + timeout
    while True:
        target.halt()
        stage = rd32(target, REG_STAGE)
        if stage >= minimum:
            return stage
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"helper did not reach stage {minimum} (stuck at {stage})"
            )
        target.resume()
        time.sleep(0.02)


def erase_chip(target) -> float:
    """Chip-erase the NOR.  Returns the elapsed time in seconds."""
    # Let the helper finish its startup; that also clears any stale request
    # left in SRAM, so the magic we write afterwards is guaranteed fresh.
    target.resume()
    wait_stage(target, 11)

    wr32(target, REG_ERASE_DONE, 0)
    wr32(target, REG_ERASE_REQ, ERASE_MAGIC)
    target.resume()

    started = time.monotonic()
    deadline = started + ERASE_TIMEOUT_S

    while True:
        time.sleep(0.2)
        target.halt()
        state = rd32(target, REG_ERASE_DONE)
        if state == ERASE_DONE_MAGIC:
            print()
            return time.monotonic() - started
        if state == ERASE_FAIL_MAGIC:
            print()
            sr = rd32(target, REG_ERASE_SR)
            raise RuntimeError(
                f"erase did not start or complete (last SR 0x{sr:02x})"
            )
        if time.monotonic() > deadline:
            print()
            raise RuntimeError(f"erase did not finish within {ERASE_TIMEOUT_S:.0f} s")
        target.resume()
        print(
            f"\r  erasing... {time.monotonic() - started:5.1f} s"
            f"  sr=0x{rd32(target, REG_ERASE_SR):02x}",
            end="",
            flush=True,
        )


def _status(target):
    """Return (sum, done, used).

    Read DONE first, on its own.  A single block read of the whole status
    area is not atomic: the helper can finish a chunk and set DONE between
    the host reading SUM and reading DONE, which yields a stale SUM with a
    valid DONE.  Once DONE reads as ready the helper is parked waiting for
    the ack, so the rest of the block is stable.
    """
    done = rd32(target, REG_DONE)
    b = rd_block(target, REG_SUM, 0x18)
    return (
        int.from_bytes(b[0:4], "little"),
        done,
        int.from_bytes(b[0x14:0x18], "little"),
    )


def diagnose(session, target) -> None:
    """Report which access paths work, and how expensive halt/resume is."""
    import inspect

    probe = session.probe
    print("probe methods:")
    for name in ("read_block32", "read_block8", "write_block32", "write_block8"):
        fn = getattr(probe, name, None)
        if fn is None:
            print(f"  {name}: missing")
        else:
            try:
                sig = str(inspect.signature(fn))
            except Exception:
                sig = "(signature unavailable)"
            print(f"  {name}{sig}")

    wait_stage(target, 11)
    t0 = time.monotonic()
    target.halt()
    halt_ms = (time.monotonic() - t0) * 1000
    t0 = time.monotonic()
    target.resume()
    resume_ms = (time.monotonic() - t0) * 1000
    print(f"halt       : {halt_ms:.1f} ms")
    print(f"resume     : {resume_ms:.1f} ms")

    target.resume()
    time.sleep(0.05)
    try:
        v = bytes(target.read_memory_block8(REG_STAGE, 4))
        print(f"target read while running : ok 0x{int.from_bytes(v, 'little'):08x}")
    except Exception as exc:
        print(f"target read while running : FAILED {exc}")

    # Time one real chunk end-to-end, with the core running.  Not acked, so
    # the helper parks after chunk 0.
    try:
        wr32(target, REG_DONE, 0)
        t0 = time.monotonic()
        wr32(target, REG_MAGIC, REQ_MAGIC)
        while True:
            if rd32(target, REG_DONE) == DONE_MAGIC:
                break
            if time.monotonic() - t0 > 5.0:
                raise RuntimeError("timeout waiting for chunk")
        dt = time.monotonic() - t0
        print(f"chunk time : {dt * 1000:.1f} ms for 3072 bytes (running)")
    except Exception as exc:
        print(f"chunk time : FAILED {exc}")

    fn = getattr(probe, "read_block32", None)
    if fn is not None:
        buf = [0]
        try:
            ret = fn(REG_STAGE, buf)
            print(f"probe.read_block32 while running : ok buf={buf} ret={ret}")
        except Exception as exc:
            print(f"probe.read_block32 while running : FAILED {exc}")

    fn = getattr(probe, "write_block32", None)
    if fn is not None:
        try:
            ret = fn(REG_STAGE, [11])
            print(f"probe.write_block32 while running : ok ret={ret}")
        except Exception as exc:
            print(f"probe.write_block32 while running : FAILED {exc}")


def _running_access_ok(target) -> bool:
    """True when pyOCD lets us touch SRAM while the core runs.

    Avoids two halt/resume cycles per chunk, which dominate the loop on this
    probe.  Verified by reading a known word while running.
    """
    wait_stage(target, 11)
    try:
        target.resume()
        time.sleep(0.01)
        if rd32(target, REG_STAGE) >= 11:
            return True
    except Exception:
        pass
    target.halt()
    return False


def _stream_read(target, sink, size: int = NOR_SIZE, magic: int = REQ_MAGIC):
    """Stream a helper read of size bytes, calling sink(addr, data) per chunk.

    The request starts with `magic` ("NORE" for the NOR, "MCUF" for the MCU's
    on-chip flash); `addr` is the offset within the dumped region.  Returns
    (running, t_wait, t_read).  The helper's own checksum is checked before
    the sink sees the data.
    """
    running = _running_access_ok(target)

    wr32(target, REG_DONE, 0)
    wr32(target, REG_MAGIC, magic)

    chunks = (size + CHUNK - 1) // CHUNK
    written = 0
    shown_pct = -1
    t_wait = t_read = 0.0

    for n in range(chunks):
        length = min(CHUNK, size - written)

        poll = FIRST_POLL_S if n == 0 else POLL_S
        deadline = time.monotonic() + TIMEOUT_S
        want = 0
        t0 = time.monotonic()
        if running:
            while True:
                time.sleep(poll)
                want, done, used = _status(target)
                if done == DONE_MAGIC and used == written:
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"timeout at 0x{written:06x} (chunk {n + 1} of {chunks})"
                    )
        else:
            target.resume()
            while True:
                time.sleep(poll)
                target.halt()
                want, done, used = _status(target)
                if done == DONE_MAGIC and used == written:
                    break
                if time.monotonic() > deadline:
                    raise RuntimeError(
                        f"timeout at 0x{written:06x} (chunk {n + 1} of {chunks})"
                    )
                target.resume()
        t_wait += time.monotonic() - t0

        t0 = time.monotonic()
        data = rd_block(target, BUF_ADDR, length)
        t_read += time.monotonic() - t0

        got = sum(data)
        if got != want:
            raise RuntimeError(
                f"checksum mismatch at 0x{written:06x}: "
                f"0x{got:08x} != 0x{want:08x}"
            )

        # Acknowledge so the helper can advance.
        wr32(target, REG_DONE, 0)
        sink(written, data)
        written += length

        pct = written * 100 // size
        if pct != shown_pct:
            shown_pct = pct
            if size >= 1024 * 1024:
                amount = (
                    f"{written / (1024 * 1024):5.2f} / "
                    f"{size / (1024 * 1024):.0f} MiB"
                )
            else:
                amount = f"{written / 1024:5.1f} / {size / 1024:.0f} KiB"
            print(f"\r  {pct:3d}%  {amount}", end="", flush=True)

    print()
    return running, t_wait, t_read


def dump(target, outfile: Path) -> int:
    """Stream the 8 MiB device and write it.  Returns the bytes written."""
    with open(outfile, "wb") as fh:
        running, t_wait, t_read = _stream_read(
            target, lambda _addr, data: fh.write(data)
        )

    print(
        f"profile   : wait {t_wait:.1f}s, read {t_read:.1f}s "
        f"({'running' if running else 'halt'} mode)"
    )
    return NOR_SIZE


def dump_mcu(target, outfile: Path) -> int:
    """Dump the MCU's own 64 KiB on-chip firmware.  Returns bytes written."""
    with open(outfile, "wb") as fh:
        running, t_wait, t_read = _stream_read(
            target,
            lambda _addr, data: fh.write(data),
            size=MCU_FW_SIZE,
            magic=MCU_DUMP_MAGIC,
        )

    print(
        f"profile   : wait {t_wait:.1f}s, read {t_read:.1f}s "
        f"({'running' if running else 'halt'} mode)"
    )
    return MCU_FW_SIZE


def verify_flash(target, infile: Path):
    """Compare the 8 MiB NOR against infile.  Returns (bad_bytes, first_bad)."""
    want = infile.read_bytes()
    if len(want) != NOR_SIZE:
        raise RuntimeError(
            f"{infile} is {len(want)} bytes; exactly {NOR_SIZE} (8 MiB) required"
        )

    bad = 0
    first = None

    def sink(addr, data):
        nonlocal bad, first
        expected = want[addr:addr + len(data)]
        if data == expected:
            return
        if first is None:
            for i in range(len(data)):
                if data[i] != expected[i]:
                    first = addr + i
                    break
        bad += sum(1 for a, b in zip(data, expected) if a != b)

    running, t_wait, t_read = _stream_read(target, sink)
    print(
        f"profile   : wait {t_wait:.1f}s, read {t_read:.1f}s "
        f"({'running' if running else 'halt'} mode)"
    )
    return bad, first

def _wait_flag(target, running, flag, timeout, what):
    """Poll DONE until it equals flag.  Leaves the core halted in halt mode."""
    deadline = time.monotonic() + timeout
    if not running:
        target.resume()
    while True:
        time.sleep(POLL_S)
        if running:
            value = rd32(target, REG_DONE)
        else:
            target.halt()
            value = rd32(target, REG_DONE)
            if value != flag:
                target.resume()
        if value == flag:
            return
        if time.monotonic() > deadline:
            raise RuntimeError(f"timeout waiting for {what}")


def write_flash(target, infile: Path) -> int:
    """Write a full 8 MiB image.  Returns the bytes written."""
    data = infile.read_bytes()
    if len(data) != NOR_SIZE:
        raise RuntimeError(
            f"{infile} is {len(data)} bytes; exactly {NOR_SIZE} (8 MiB) required"
        )

    running = _running_access_ok(target)

    wr32(target, REG_DONE, 0)
    wr32(target, REG_MAGIC, WRITE_MAGIC)
    _wait_flag(target, running, WRITE_READY_MAGIC, 5.0, "helper ready")

    chunks = (NOR_SIZE + CHUNK - 1) // CHUNK
    written = 0
    shown_pct = -1
    t_buf = t_wait = 0.0

    for n in range(chunks):
        chunk = data[written:written + CHUNK]

        t0 = time.monotonic()
        target.write_memory_block8(BUF_ADDR, chunk)
        wr32(target, REG_DONE, WCHUNK_MAGIC)
        t_buf += time.monotonic() - t0

        t0 = time.monotonic()
        _wait_flag(
            target, running, DONE_MAGIC, 5.0,
            f"program at 0x{written:06x}",
        )
        t_wait += time.monotonic() - t0

        written += len(chunk)

        pct = written * 100 // NOR_SIZE
        if pct != shown_pct:
            shown_pct = pct
            print(
                f"\r  {pct:3d}%  {written / (1024 * 1024):5.2f} / "
                f"{NOR_SIZE / (1024 * 1024):.0f} MiB",
                end="",
                flush=True,
            )

    print()
    print(
        f"profile   : buffer {t_buf:.1f}s, wait {t_wait:.1f}s "
        f"({'running' if running else 'halt'} mode)"
    )
    return written


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vtool.py",
        description=(
            "Dump, erase or verify the 8 MiB SPI NOR flash, or dump the MCU's "
            "64 KiB on-chip firmware, through the SRAM helper."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  vtool.py -r my_dump.bin\n"
            "  vtool.py -m mcu_fw.bin\n"
            "  vtool.py -f 5000 -r my_dump.bin\n"
            "  vtool.py -e\n"
        ),
    )
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "-r",
        "--read",
        metavar="FILE",
        help="dump the whole 8 MiB NOR to FILE",
    )
    modes.add_argument(
        "-m",
        "--mcu",
        metavar="FILE",
        help="dump the MCU's 64 KiB on-chip firmware to FILE",
    )
    modes.add_argument(
        "-e",
        "--erase",
        action="store_true",
        help="chip-erase the whole NOR flash (command 0x60)",
    )
    modes.add_argument(
        "-v",
        "--verify",
        metavar="FILE",
        help="compare the 8 MiB NOR against FILE",
    )
    modes.add_argument(
        "-w",
        "--write",
        metavar="FILE",
        help="write an 8 MiB image from FILE to the NOR flash",
    )
    modes.add_argument(
        "--diag",
        action="store_true",
        help="print probe capabilities and timing, then exit",
    )
    parser.add_argument(
        "-f",
        "--frequency",
        metavar="KHZ",
        type=int,
        default=DEFAULT_FREQ_KHZ,
        help=f"SWD clock in kHz (default: {DEFAULT_FREQ_KHZ} = 10 MHz)",
    )
    parser.add_argument(
        "--image",
        metavar="FILE",
        default=str(DEFAULT_IMAGE),
        help="helper image (default: build/spi_nor_ram.bin next to this script)",
    )
    parser.add_argument(
        "--probe",
        metavar="ID",
        default=None,
        help="probe unique ID, only needed when several are attached",
    )
    parser.add_argument(
        "--no-erase",
        action="store_true",
        help="skip the chip erase before -w (flash must already be blank)",
    )
    parser.add_argument(
        "--target",
        metavar="NAME",
        default=None,
        help="pyOCD target name (default: cortex_m)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.frequency <= 0:
        print("error: --frequency must be positive", file=sys.stderr)
        return 2

    image_path = Path(args.image)
    if not image_path.is_file():
        print(f"error: helper image not found: {image_path}", file=sys.stderr)
        print("       run 'make' in the spi-nor-ram directory first", file=sys.stderr)
        return 2

    if args.no_erase and not args.write:
        print("error: --no-erase is only valid with -w/--write", file=sys.stderr)
        return 2

    for path in (args.write, args.verify):
        if not path:
            continue
        fp = Path(path)
        if not fp.is_file():
            print(f"error: file not found: {fp}", file=sys.stderr)
            return 2
        size = fp.stat().st_size
        if size != NOR_SIZE:
            print(
                f"error: {fp} is {size} bytes; exactly {NOR_SIZE} (8 MiB) required",
                file=sys.stderr,
            )
            return 2

    try:
        from pyocd.core.helpers import ConnectHelper
    except ImportError:
        print("error: pyOCD is not installed (pip install pyocd)", file=sys.stderr)
        return 2

    freq_hz = args.frequency * 1000

    try:
        session, target_name = open_session(
            ConnectHelper, args.probe, freq_hz, args.target
        )
    except Exception as exc:  # probe busy, permissions, no target, ...
        print(f"error: cannot open probe: {exc}", file=sys.stderr)
        print("hint: pass --target NAME; 'cortex_m' works for this board", file=sys.stderr)
        return 2

    if session is None:
        print("error: no CMSIS-DAP probe found", file=sys.stderr)
        return 2

    with session:
        try:
            target = session.target

            # The session option covers current pyOCD; this also works on builds
            # where it does not, and quietly does nothing where unsupported.
            try:
                session.probe.set_clock(freq_hz)
            except (AttributeError, NotImplementedError):
                pass

            # Report what the probe actually accepted; the requested value alone
            # does not prove the SWD clock changed.
            applied = None
            try:
                applied = session.probe.get_clock()
            except (AttributeError, NotImplementedError):
                pass

            probe_name = getattr(session.probe, "product_name", None) or "CMSIS-DAP"
            probe_id = getattr(session.probe, "unique_id", None) or "?"
            print(f"probe     : {probe_name} ({probe_id})")
            if applied:
                print(f"clock     : {applied / 1e6:g} MHz (requested {freq_hz / 1e6:g})")
            else:
                print(
                    f"clock     : {freq_hz / 1e6:g} MHz requested "
                    f"(probe does not report the actual clock)"
                )
            print(f"target    : {target.part_number} (pyOCD: {target_name})")
            if target_name == "cortex_m":
                print("note      : generic Cortex-M target (CS32F031 clone, no pack needed)")

            try:
                load_helper(target, image_path)
            except Exception as exc:
                print(f"\nerror: cannot start the helper: {exc}", file=sys.stderr)
                return 1

            print(f"helper    : {image_path}")

            # Measure the read path now, so throughput is visible without a full
            # 8 MiB dump.  Same call the dump loop uses, target already halted.
            try:
                probe_len = CHUNK
                t0 = time.monotonic()
                rd_block(target, BUF_ADDR, probe_len)
                dt = time.monotonic() - t0
                if dt > 0:
                    print(
                        f"read rate : {probe_len / dt / 1024:.1f} KiB/s "
                        f"({dt * 1e6 / probe_len:.1f} us/byte, {probe_len} bytes)"
                    )
            except Exception as exc:
                print(f"read rate : unavailable ({exc})")

            # Clear anything a previous run may have left in the request block.
            wr32(target, REG_DONE, 0)
            wr32(target, REG_SUM, 0)
            wr32(target, REG_MAGIC, 0)
            wr32(target, REG_ERASE_REQ, 0)
            wr32(target, REG_ERASE_DONE, 0)
            wr32(target, REG_ERASE_SR, 0)

            if args.diag:
                diagnose(session, target)
                return 0

            if args.erase or (args.write and not args.no_erase):
                print("erasing   : chip erase (0x60)")
                try:
                    elapsed = erase_chip(target)
                except KeyboardInterrupt:
                    print("\ninterrupted", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 130
                except Exception as exc:
                    print(f"\nerror: {exc}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 1
                print(f"erased    : {NOR_SIZE / (1024 * 1024):.0f} MiB in {elapsed:.1f} s")

                if args.write:
                    print(f"writing   : {args.write}")
                    started = time.monotonic()
                    try:
                        written = write_flash(target, Path(args.write))
                    except KeyboardInterrupt:
                        print("\ninterrupted", file=sys.stderr)
                        try:
                            target.resume()
                        except Exception:
                            pass
                        return 130
                    except Exception as exc:
                        print(f"\nerror: {exc}", file=sys.stderr)
                        try:
                            target.resume()
                        except Exception:
                            pass
                        return 1
                    elapsed = time.monotonic() - started
                    print(f"wrote     : {written} bytes to flash")
                    if elapsed > 0:
                        print(
                            f"rate      : {written / elapsed / 1024:.1f} KiB/s "
                            f"({elapsed:.1f} s)"
                        )
            elif args.write:
                print(f"writing   : {args.write}")
                started = time.monotonic()
                try:
                    written = write_flash(target, Path(args.write))
                except KeyboardInterrupt:
                    print("\ninterrupted", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 130
                except Exception as exc:
                    print(f"\nerror: {exc}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 1
                elapsed = time.monotonic() - started
                print(f"wrote     : {written} bytes to flash")
                if elapsed > 0:
                    print(
                        f"rate      : {written / elapsed / 1024:.1f} KiB/s "
                        f"({elapsed:.1f} s)"
                    )
            elif args.verify:
                print(f"verifying : {args.verify}")
                started = time.monotonic()
                try:
                    bad, first = verify_flash(target, Path(args.verify))
                except KeyboardInterrupt:
                    print("\ninterrupted", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 130
                except Exception as exc:
                    print(f"\nerror: {exc}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 1
                elapsed = time.monotonic() - started
                if bad == 0:
                    print(f"verified  : 8 MiB, image matches ({elapsed:.1f} s)")
                else:
                    print(
                        f"verify    : {bad} byte(s) differ, first at "
                        f"0x{first:06x} ({elapsed:.1f} s)",
                        file=sys.stderr,
                    )
                    return 1
            elif args.mcu:
                print(
                    f"dumping   : MCU firmware "
                    f"0x{MCU_FW_BASE:08x} .. 0x{MCU_FW_BASE + MCU_FW_SIZE:08x}"
                )

                outfile = Path(args.mcu)
                started = time.monotonic()
                try:
                    written = dump_mcu(target, outfile)
                except KeyboardInterrupt:
                    partial = outfile.stat().st_size if outfile.exists() else 0
                    print(f"\ninterrupted: {partial} bytes in {outfile}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 130
                except Exception as exc:
                    partial = outfile.stat().st_size if outfile.exists() else 0
                    print(f"\nerror: {exc}", file=sys.stderr)
                    if partial:
                        print(f"partial dump: {partial} bytes left in {outfile}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 1
                elapsed = time.monotonic() - started
                print(f"wrote     : {written} bytes to {outfile}")
                if elapsed > 0:
                    print(
                        f"rate      : {written / elapsed / 1024:.1f} KiB/s "
                        f"({elapsed:.1f} s)"
                    )
            else:
                print(f"dumping   : 0x000000 .. 0x{NOR_SIZE:06x}")

                outfile = Path(args.read)
                started = time.monotonic()
                try:
                    written = dump(target, outfile)
                except KeyboardInterrupt:
                    partial = outfile.stat().st_size if outfile.exists() else 0
                    print(f"\ninterrupted: {partial} bytes in {outfile}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 130
                except Exception as exc:
                    partial = outfile.stat().st_size if outfile.exists() else 0
                    print(f"\nerror: {exc}", file=sys.stderr)
                    if partial:
                        print(f"partial dump: {partial} bytes left in {outfile}", file=sys.stderr)
                    try:
                        target.resume()
                    except Exception:
                        pass
                    return 1

                elapsed = time.monotonic() - started
                print(f"wrote     : {written} bytes to {outfile}")
                if elapsed > 0:
                    print(
                        f"rate      : {written / elapsed / 1024:.1f} KiB/s "
                        f"({elapsed:.1f} s)"
                    )

            # The helper is halted after the last poll; read the result words and
            # leave it running so the panel keeps showing the final message.
            print(
                "JEDEC ID  : 0x{:06x}  mfg=0x{:02x} type=0x{:02x} "
                "cap=0x{:02x} ext=0x{:02x}".format(
                    rd32(target, REG_JEDEC_ID),
                    rd32(target, REG_JEDEC_MFG),
                    rd32(target, REG_JEDEC_TYPE),
                    rd32(target, REG_JEDEC_CAP),
                    rd32(target, REG_JEDEC_EXT),
                )
            )
            print(f"stage     : {rd32(target, REG_STAGE)}")

            try:
                target.resume()
            except Exception:
                pass

        finally:
            reset_to_stock(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
