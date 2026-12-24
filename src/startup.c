/*
 * startup.c - SRAM vector table and reset handler.
 *
 * The target image is loaded into SRAM and started by the debug probe, not
 * by the chip's reset logic, so the reset handler also loads SP itself.
 * That makes it work whether the loader sets PC only, or sets SP+PC from the
 * vector table.
 */
#include <stdint.h>
#include "stm32f0_min.h"

extern uint32_t _estack;
extern uint32_t _sbss;
extern uint32_t _ebss;

int  main(void);
void Reset_Handler(void);
void reset_handler_c(void);

void Default_Handler(void)
{
    for (;;) {
        __asm volatile ("nop");
    }
}

/*
 * Vector table.  Only the 16 Cortex-M0 system vectors are needed: this tool
 * polls SPI and enables no interrupts.
 *
 * Index 0 is the initial stack pointer, index 1 the reset vector.  The
 * remaining handlers all point at Default_Handler (or 0 where the vector is
 * architecturally reserved).
 */
__attribute__((section(".isr_vector"), used))
const uint32_t vector_table[16] = {
    (uint32_t)&_estack,         /* 0x00  initial MSP              */
    (uint32_t)Reset_Handler,    /* 0x04  Reset                    */
    (uint32_t)Default_Handler,  /* 0x08  NMI                      */
    (uint32_t)Default_Handler,  /* 0x0C  HardFault                */
    0u,                         /* 0x10  reserved                 */
    0u,                         /* 0x14  reserved                 */
    0u,                         /* 0x18  reserved                 */
    0u,                         /* 0x1C  reserved                 */
    0u,                         /* 0x20  reserved                 */
    0u,                         /* 0x24  reserved                 */
    0u,                         /* 0x28  reserved                 */
    (uint32_t)Default_Handler,  /* 0x2C  SVCall                   */
    0u,                         /* 0x30  reserved                 */
    0u,                         /* 0x34  reserved                 */
    (uint32_t)Default_Handler,  /* 0x38  PendSV                   */
    (uint32_t)Default_Handler,  /* 0x3C  SysTick                  */
};

__attribute__((naked, noreturn))
void Reset_Handler(void)
{
    __asm volatile (
        "ldr r0, =_estack\n"
        "mov sp, r0\n"
        "bl  reset_handler_c\n"
        "1: b 1b\n"
    );
}

void reset_handler_c(void)
{
    volatile uint32_t *p;

    /* .data is already in place: the image was loaded directly into SRAM. */
    for (p = &_sbss; p < &_ebss; p++) {
        *p = 0u;
    }

    /* Point the core at the SRAM vector table (harmless, no IRQs are used). */
    SCB_VTOR = (uint32_t)vector_table;

    (void)main();

    for (;;) {
        __asm volatile ("nop");
    }
}
