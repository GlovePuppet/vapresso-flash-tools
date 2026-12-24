/*
 * link.ld - everything lives in SRAM.
 *
 * The whole image (vector table, code, read-only data, initialised data) is
 * linked at 0x20000000 and is loaded there by the debug probe.  Nothing is
 * placed in on-chip flash, so the stock firmware in flash is never touched.
 *
 *   RAM  : 0x20000000 .. 0x20002000   (8 KiB, ChipSea CS32F031)
 *
 * Layout:
 *   0x20000000  .isr_vector          (64 bytes, 16 system vectors)
 *   0x20000040  .text / .rodata      (code + constants)
 *    ....        .data                (initialised globals, LMA == VMA)
 *    ....        .bss                 (zeroed by the reset handler)
 *   0x20001000  .flashbuf            (NOLOAD: 3 KiB dump + status words)
 *   0x20001C00  ... free ...
 *   0x20002000  initial stack pointer
 */

ENTRY(Reset_Handler)

MEMORY
{
    RAM (rwx) : ORIGIN = 0x20000000, LENGTH = 8K
}

_estack = ORIGIN(RAM) + LENGTH(RAM);   /* 0x20002000 */

SECTIONS
{
    .isr_vector : {
        KEEP(*(.isr_vector))
    } > RAM

    .text : {
        *(.text .text.*)
        *(.rodata .rodata.*)
        . = ALIGN(4);
    } > RAM

    /*
     * The image is loaded as a flat binary straight into SRAM, so .data
     * already holds its initial values at run time; the startup code does
     * not copy it.  LMA == VMA keeps the binary contiguous.
     */
    .data : {
        . = ALIGN(4);
        *(.data .data.*)
        . = ALIGN(4);
    } > RAM

    .bss (NOLOAD) : {
        . = ALIGN(4);
        _sbss = .;
        *(.bss .bss.*)
        *(COMMON)
        . = ALIGN(4);
        _ebss = .;
    } > RAM

    /* Keep the code out of the dump buffer. */
    ASSERT(_ebss <= 0x20001000, "code + data overflow the area below the dump buffer")

    /*
     * Fixed-address result and request area, so a debugger can find it
     * without symbols:
     *
     *   0x20001000  3072 bytes  data read from the SPI NOR flash
     *   0x20001C00  4 bytes     additive checksum of that data
     *   0x20001C04  4 bytes     0xC0DEF00D = chunk ready/done; 0 = ack
     *                             (write mode uses "READ"/"WCHK" here)
     *   0x20001C08  4 bytes     start magic, 0x4E4F5245 ("NORE") = NOR dump,
     *                             0x4655434D ("MCUF") = on-chip firmware dump
     *   0x20001C0C  4 bytes     reserved (full-dump stream needs no address)
     *   0x20001C10  4 bytes     reserved
     *   0x20001C14  4 bytes     address of the chunk in the buffer
     *   0x20001C18  4 bytes     length of the chunk
     *   0x20001C1C  4 bytes     JEDEC ID, packed mfg<<16 | type<<8 | capacity
     *   0x20001C20  4 bytes     JEDEC manufacturer ID (0x9F byte 1)
     *   0x20001C24  4 bytes     JEDEC memory type     (0x9F byte 2)
     *   0x20001C28  4 bytes     JEDEC capacity        (0x9F byte 3)
     *   0x20001C2C  4 bytes     JEDEC 4th byte, 0 if the device returned none
     *   0x20001C30  4 bytes     0x4A454449 ("JEDI") once the ID was read
     *   0x20001C34  4 bytes     reserved (panel is write-only, no ID is read)
     *   0x20001C38  4 bytes     reserved
     *   0x20001C3C  4 bytes     reserved
     *   0x20001C40  4 bytes     progress marker, see STAGE_* in src/main.c
     *   0x20001C44  4 bytes     reserved
     *   0x20001C48  4 bytes     reserved
     *   0x20001C4C  4 bytes     erase request, 0x45524153 ("ERAS")
     *   0x20001C50  4 bytes     0 busy, 0x444F4E45 ("DONE") or 0x4641494C ("FAIL")
     *   0x20001C54  4 bytes     last status-register byte seen while erasing
     */
    .flashbuf 0x20001000 (NOLOAD) : {
        _flash_dump = .;
        . = . + 3072;
        _flash_dump_end = .;
        _flash_sum = .;
        . = . + 4;
        _done_flag = .;
        . = . + 4;
        _req_magic = .;
        . = . + 4;
        _req_addr = .;
        . = . + 4;
        _req_len = .;
        . = . + 4;
        _used_addr = .;
        . = . + 4;
        _used_len = .;
        . = . + 4;
        _jedec_id = .;
        . = . + 4;
        _jedec_mfg = .;
        . = . + 4;
        _jedec_type = .;
        . = . + 4;
        _jedec_cap = .;
        . = . + 4;
        _jedec_ext = .;
        . = . + 4;
        _jedec_flag = .;
        . = . + 4;
        _lcd_id = .;
        . = . + 4;
        _lcd_raw = .;
        . = . + 4;
        _lcd_flag = .;
        . = . + 4;
        _stage = .;
        . = . + 4;
        _req_base = .;
        . = . + 4;
        _req_total = .;
        . = . + 4;
        _erase_req = .;
        . = . + 4;
        _erase_done = .;
        . = . + 4;
        _erase_sr = .;
        . = . + 4;
    } > RAM

    ASSERT(_erase_sr + 4 <= _estack - 0x300, "stack region too small")
}
