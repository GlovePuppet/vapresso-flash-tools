/*
 * stm32f0_min.h - minimal register map for the parts this tool touches.
 *
 * Deliberately vendor-header free so the project builds with a bare
 * arm-none-eabi-gcc and no CMSIS download.
 *
 * Only the blocks used by the SPI-NOR read tool are described.
 */
#ifndef STM32F0_MIN_H
#define STM32F0_MIN_H

#include <stdint.h>

#define REG32(a) (*(volatile uint32_t *)(uintptr_t)(a))
#define REG16(a) (*(volatile uint16_t *)(uintptr_t)(a))

/* ------------------------------------------------------------------ RCC */
#define RCC_BASE 0x40021000u
#define RCC_CR REG32(RCC_BASE + 0x00u)
#define RCC_CFGR REG32(RCC_BASE + 0x04u)
#define RCC_AHBENR REG32(RCC_BASE + 0x14u)
#define RCC_APB2ENR REG32(RCC_BASE + 0x18u)

#define RCC_CR_PLLON (1u << 24)
#define RCC_CR_PLLRDY (1u << 25)

/* On-chip flash interface (only the access-control register is used). */
#define FLASH_ACR REG32(0x40022000u)
#define FLASH_ACR_LATENCY_1 1u
#define FLASH_ACR_PRFTBE (1u << 4)

#define RCC_AHBENR_IOPAEN (1u << 17)  /* GPIOA clock */
#define RCC_AHBENR_IOPBEN (1u << 18)  /* GPIOB clock */
#define RCC_AHBENR_IOPFEN (1u << 22)  /* GPIOF clock */
#define RCC_APB2ENR_SPI1EN (1u << 12) /* SPI1 clock  */

/* ----------------------------------------------------------------- GPIO */
typedef struct
{
    volatile uint32_t MODER;   /* 0x00 */
    volatile uint32_t OTYPER;  /* 0x04 */
    volatile uint32_t OSPEEDR; /* 0x08 */
    volatile uint32_t PUPDR;   /* 0x0C */
    volatile uint32_t IDR;     /* 0x10 */
    volatile uint32_t ODR;     /* 0x14 */
    volatile uint32_t BSRR;    /* 0x18 */
    volatile uint32_t LCKR;    /* 0x1C */
    volatile uint32_t AFR[2];  /* 0x20 / 0x24 */
    volatile uint32_t BRR;     /* 0x28 */
} GPIO_TypeDef;

#define GPIOA_BASE 0x48000000u
#define GPIOB_BASE 0x48000400u
#define GPIOF_BASE 0x48001400u

#define GPIOA ((GPIO_TypeDef *)GPIOA_BASE)
#define GPIOB ((GPIO_TypeDef *)GPIOB_BASE)
#define GPIOF ((GPIO_TypeDef *)GPIOF_BASE)

#define GPIO_MODER_INPUT 0u
#define GPIO_MODER_OUTPUT 1u
#define GPIO_MODER_AF 2u
#define GPIO_MODER_ANALOG 3u

/* ------------------------------------------------------------------ SPI */
typedef struct
{
    volatile uint16_t CR1; /* 0x00 */
    uint16_t _r0;
    volatile uint16_t CR2; /* 0x04 */
    uint16_t _r1;
    volatile uint16_t SR; /* 0x08 */
    uint16_t _r2;
    volatile uint16_t DR; /* 0x0C */
    uint16_t _r3;
    volatile uint16_t CRCPR; /* 0x10 */
    uint16_t _r4;
    volatile uint16_t RXCRCR; /* 0x14 */
    uint16_t _r5;
    volatile uint16_t TXCRCR; /* 0x18 */
    uint16_t _r6;
    volatile uint16_t I2SCFGR; /* 0x1C */
    uint16_t _r7;
    volatile uint16_t I2SPR; /* 0x20 */
    uint16_t _r8;
} SPI_TypeDef;

#define SPI1_BASE 0x40013000u
#define SPI1 ((SPI_TypeDef *)SPI1_BASE)

/* CR1 */
#define SPI_CR1_CPHA (1u << 0)
#define SPI_CR1_CPOL (1u << 1)
#define SPI_CR1_MSTR (1u << 2)
#define SPI_CR1_BR_DIV2 (0u << 3)
#define SPI_CR1_SPE (1u << 6)
#define SPI_CR1_LSBFIRST (1u << 7)
#define SPI_CR1_SSI (1u << 8)
#define SPI_CR1_SSM (1u << 9)
#define SPI_CR1_RXONLY (1u << 10)
#define SPI_CR1_BIDIOE (1u << 14)
#define SPI_CR1_BIDIMODE (1u << 15)

/* SR */
#define SPI_SR_RXNE (1u << 0)
#define SPI_SR_TXE (1u << 1)
#define SPI_SR_BSY (1u << 7)

/* ------------------------------------------------------- Cortex-M0 core */
#define SCB_VTOR REG32(0xE000ED08u)

#endif /* STM32F0_MIN_H */
