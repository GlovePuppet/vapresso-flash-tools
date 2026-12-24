/*
 * main.c - stream the whole SPI NOR flash into SRAM in 3 KiB chunks.
 *
 * Hardware model recovered from vapresso.bin:
 *
 *   SPI1                0x40013000
 *   CR1                 0x347 -> master, CPOL=1, CPHA=1 (mode 3),
 *                               BR=000 (fPCLK/2), SSM+SSI, SPE
 *   NOR flash           SCK PB3, MISO PB4, MOSI PB5, /CS PA15 (AF0)
 *   LCD                 SCK PA5, MOSI PA7, D/C PA6, /CS PB7 (write only)
 *   READ                0x03, then 24-bit address MSB first, then data
 *   JEDEC ID            0x9F, then 3 (or 4) bytes back
 *
 * The device is always dumped in full, from 0 to 8 MiB, in fixed 3 KiB
 * chunks.  The host writes one magic to start and then only acknowledges
 * each chunk by clearing the done flag:
 *
 *   0x20001C08  magic     write 0x4E4F5245 ("NORE") to start a full dump
 *                         write 0x4655434D ("MCUF") to dump the MCU's own
 *                         64 KiB on-chip firmware instead (read from flash
 *                         at 0x08000000 through the same chunk handshake)
 *   0x20001C04  done      0xC0DEF00D when a chunk is ready; write 0 to ack
 *
 *   0x20001000  data      the chunk currently in the buffer
 *   0x20001C00  checksum  additive checksum of that chunk
 *   0x20001C14  used_addr address of the chunk
 *   0x20001C18  used_len  length of the chunk
 *
 * JEDEC identification, read once at startup (0x9F):
 *
 *   0x20001C1C  jedec_id  packed: mfg<<16 | type<<8 | capacity
 *   0x20001C20  mfg       manufacturer ID
 *   0x20001C24  type      memory type
 *   0x20001C28  cap       capacity code (log2 of the bit count)
 *   0x20001C2C  ext       4th byte, 0 if the device returned only three
 *   0x20001C30  flag      0x4A454449 ("JEDI") once the ID was read
 *
 * The panel is 4-wire write-only on this board (its SDA is not wired to
 * MISO and the stock firmware never reads it), so these words are reserved:
 *
 *   0x20001C34  reserved
 *   0x20001C38  reserved
 *   0x20001C3C  reserved
 *   0x20001C40  progress marker (STAGE)
 *
 * Write mode uses the same words in the other direction: the host fills the
 * buffer and signals WCHK; the helper programs it and answers with DONE.
 *
 * The helper parks with the idle screen until the host writes a magic.
 */
#include <stdint.h>
#include "stm32f0_min.h"

#define NOR_CMD_PAGE_PROGRAM 0x02u
#define NOR_CMD_READ 0x03u
#define NOR_CMD_RDSR 0x05u
#define NOR_CMD_WREN 0x06u
#define NOR_CMD_CHIP_ERASE 0x60u
#define NOR_CMD_JEDEC 0x9Fu
#define NOR_SR_WIP 0x01u
#define NOR_SR_WEL 0x02u
#define NOR_ADDR_MASK 0x00FFFFFFu
#define NOR_MAX_LEN 3072u
#define NOR_PAGE_SIZE 256u
#define NOR_DUMP_SIZE (8u * 1024u * 1024u)

/* The MCU's own firmware: 64 KiB of code flash at 0x08000000. */
#define MCU_FW_BASE 0x08000000u
#define MCU_FW_SIZE (64u * 1024u)

#define DUMP_MAGIC 0xC0DEF00Du
#define REQ_MAGIC_VALUE 0x4E4F5245u /* "NORE" */
#define MCU_DUMP_MAGIC 0x4655434Du  /* "MCUF" */
#define WRITE_MAGIC 0x57524954u     /* "WRIT" */
#define WCHUNK_MAGIC 0x5743484Bu    /* "WCHK" */
#define WRITE_READY_MAGIC 0x52454144u /* "READ" */
#define JEDEC_MAGIC 0x4A454449u     /* "JEDI" */
#define ERASE_MAGIC 0x45524153u     /* "ERAS" */
#define ERASE_DONE_MAGIC 0x444F4E45u /* "DONE" */
#define ERASE_FAIL_MAGIC 0x4641494Cu /* "FAIL" */
#define ERASE_POLL_LIMIT 40000u

/* Fixed addresses from link.ld. */
extern uint8_t _flash_dump[];
extern uint32_t _flash_sum;
extern uint32_t _done_flag;
extern uint32_t _req_magic;
extern uint32_t _used_addr;
extern uint32_t _used_len;
extern uint32_t _jedec_id;
extern uint32_t _jedec_mfg;
extern uint32_t _jedec_type;
extern uint32_t _jedec_cap;
extern uint32_t _jedec_ext;
extern uint32_t _jedec_flag;
extern uint32_t _stage;
extern uint32_t _erase_req;
extern uint32_t _erase_done;
extern uint32_t _erase_sr;

#define DUMP_SUM (*(volatile uint32_t *)&_flash_sum)
#define DONE_FLAG (*(volatile uint32_t *)&_done_flag)
#define REQ_MAGIC (*(volatile uint32_t *)&_req_magic)
#define USED_ADDR (*(volatile uint32_t *)&_used_addr)
#define USED_LEN (*(volatile uint32_t *)&_used_len)
#define JEDEC_ID (*(volatile uint32_t *)&_jedec_id)
#define JEDEC_MFG (*(volatile uint32_t *)&_jedec_mfg)
#define JEDEC_TYPE (*(volatile uint32_t *)&_jedec_type)
#define JEDEC_CAP (*(volatile uint32_t *)&_jedec_cap)
#define JEDEC_EXT (*(volatile uint32_t *)&_jedec_ext)
#define JEDEC_FLAG (*(volatile uint32_t *)&_jedec_flag)

/*
 * Progress marker, readable over SWD at 0x20001C40.  It is written before
 * each step, so after a stop the value names the step that was entered and
 * did not come back:
 *
 *   1  reset handler reached main
 *   2  spi1_init() done
 *   3  nor_jedec() done
 *   4  lcd_init() entered, board power pins set
 *   5  panel reset pulse done
 *   6  vendor init table sent
 *   7  MADCTL written
 *   8  first fill (clear) done
 *   9  display on (0x29) done
 *  10  "Reading" message drawn
 *  11  parked, waiting for the host's start magic
 */
#define STAGE (*(volatile uint32_t *)&_stage)

/*
 * Chip erase handshake.  The host writes ERASE_MAGIC to 0x20001C4C; the
 * helper clears it, erases, and publishes "DONE" or "FAIL" at 0x20001C50.
 * The request word is cleared once at startup so a stale value left in SRAM
 * by a previous run can never trigger an erase.
 */
#define REQ_ERASE (*(volatile uint32_t *)&_erase_req)
#define ERASE_DONE (*(volatile uint32_t *)&_erase_done)
#define ERASE_SR (*(volatile uint32_t *)&_erase_sr)

/* ----------------------------------------------------------------- GPIO */

/*
 * Pin identifiers: bits 11:8 = port (0 = A, 1 = B, 5 = F), bits 7:0 = pin
 * number.  Use PA(n) / PB(n) / PF(n) at call sites and gpio_set() for every
 * level change.
 */
#define GPIO_PORT_A 0u
#define GPIO_PORT_B 1u
#define GPIO_PORT_F 5u

#define GPIO_PIN(port, num) ((uint16_t)(((port) << 8) | ((num) & 0xFFu)))
#define PA(n) GPIO_PIN(GPIO_PORT_A, (n))
#define PB(n) GPIO_PIN(GPIO_PORT_B, (n))
#define PF(n) GPIO_PIN(GPIO_PORT_F, (n))

/*
 * SPI1 pin routing on this board:
 *   NOR flash - SCK PB3, MISO PB4, MOSI PB5 (AF0, full duplex)
 *   LCD       - SCK PA5, MOSI PA7 (AF0, write-only; PA6 remains D/C)
 */
static GPIO_TypeDef *gpio_port(uint16_t pin)
{
    switch (pin >> 8)
    {
    case GPIO_PORT_A:
        return GPIOA;
    case GPIO_PORT_B:
        return GPIOB;
    case GPIO_PORT_F:
        return GPIOF;
    default:
        return GPIOA; /* only A, B and F are used on this board */
    }
}

static void gpio_set(uint16_t pin, int state)
{
    GPIO_TypeDef *port = gpio_port(pin);
    uint32_t mask = 1u << (pin & 0xFFu);

    if (state != 0)
    {
        port->BSRR = mask;
    }
    else
    {
        port->BRR = mask;
    }
}

/* ------------------------------------------------------------------ SPI */

/*
 * Clock setup, ported from the stock FUN_08000f74.
 *
 *   HSI 8 MHz -> /2 = 4 MHz -> PLL x9 = 36 MHz SYSCLK
 *   AHB and APB2 stay at /1, so PCLK2 = 36 MHz
 *   SPI1 BR=000 -> fPCLK/2 = 18 MHz
 *
 * A debugger reset leaves the part on HSI/2 (4 MHz), which is why the helper
 * previously ran SPI at 2 MHz.  One flash wait state is programmed exactly as
 * the stock does before the switch (our code runs from SRAM, but the setting
 * must match if anything fetches from flash).
 */
static void clock_init(void)
{
    uint32_t cfgr;

    FLASH_ACR = FLASH_ACR_LATENCY_1 | FLASH_ACR_PRFTBE;

    /* Stock writes CFGR back twice before touching the PLL fields. */
    cfgr = RCC_CFGR;
    RCC_CFGR = cfgr;
    cfgr = RCC_CFGR;
    RCC_CFGR = cfgr;

    /* PLLSRC = HSI/2, PLLMUL = 0111 (x9); leave HPRE/PPRE alone. */
    RCC_CFGR = RCC_CFGR & ~0x003D8000u;
    RCC_CFGR = (RCC_CFGR & ~0x003C0000u) | (7u << 18);

    RCC_CR |= RCC_CR_PLLON;
    while ((RCC_CR & RCC_CR_PLLRDY) == 0u)
    {
    }

    RCC_CFGR = (RCC_CFGR & ~3u) | 2u; /* SW = PLL */
    while ((RCC_CFGR & 0xCu) != 0x8u)
    {
    }
}

static void spi1_init(void)
{
    /* Peripheral clocks: GPIOA, GPIOB, GPIOF (AHB) and SPI1 (APB2). */
    RCC_AHBENR |= RCC_AHBENR_IOPAEN | RCC_AHBENR_IOPBEN | RCC_AHBENR_IOPFEN;
    RCC_APB2ENR |= RCC_APB2ENR_SPI1EN;

    /* PA15 = flash /CS: push-pull output, idle high. */
    GPIOA->MODER = (GPIOA->MODER & ~(3u << 30)) | (GPIO_MODER_OUTPUT << 30);
    GPIOA->OTYPER &= ~(1u << 15);
    GPIOA->OSPEEDR |= (3u << 30);
    gpio_set(PA(15), 1);

    /* PB3 = SCK, PB4 = MISO, PB5 = MOSI: alternate function 0. */
    GPIOB->MODER = (GPIOB->MODER & ~((3u << 6) | (3u << 8) | (3u << 10))) | ((GPIO_MODER_AF << 6) | (GPIO_MODER_AF << 8) | (GPIO_MODER_AF << 10));
    GPIOB->AFR[0] &= ~((0xFu << 12) | (0xFu << 16) | (0xFu << 20));
    GPIOB->OSPEEDR |= (3u << 6) | (3u << 8) | (3u << 10);
    GPIOB->PUPDR = (GPIOB->PUPDR & ~(3u << 8)) | (1u << 8); /* PB4 pull-up */

    /* SPI1 second pin set: SCK = PA5, MOSI = PA7 (AF0) for the LCD. */
    GPIOA->MODER = (GPIOA->MODER & ~((3u << 10) | (3u << 14))) | ((GPIO_MODER_AF << 10) | (GPIO_MODER_AF << 14));
    GPIOA->AFR[0] &= ~((0xFu << 20) | (0xFu << 28));
    GPIOA->OSPEEDR |= (3u << 10) | (3u << 14);

    /* PB7 = LCD /CS, push-pull output, idle high. */
    GPIOB->MODER = (GPIOB->MODER & ~(3u << 14)) | (GPIO_MODER_OUTPUT << 14);
    GPIOB->OTYPER &= ~(1u << 7);
    GPIOB->OSPEEDR |= (3u << 14);
    gpio_set(PB(7), 1);

    /* PA6 = LCD D/C, push-pull output, idle high (data). */
    GPIOA->MODER = (GPIOA->MODER & ~(3u << 12)) | (GPIO_MODER_OUTPUT << 12);
    GPIOA->OTYPER &= ~(1u << 6);
    GPIOA->OSPEEDR |= (3u << 12);
    gpio_set(PA(6), 1);

    /* PA4 = LCD reset (idle high). */
    GPIOA->MODER = (GPIOA->MODER & ~(3u << 8)) | (GPIO_MODER_OUTPUT << 8);
    GPIOA->OTYPER &= ~(1u << 4);
    gpio_set(PA(4), 1);

    /* PB2 = auxiliary display line, driven low as in the stock init. */
    GPIOB->MODER = (GPIOB->MODER & ~(3u << 4)) | (GPIO_MODER_OUTPUT << 4);
    GPIOB->OTYPER &= ~(1u << 2);
    gpio_set(PB(2), 0);

    /*
     * PA8 = LCD backlight control, active low.  The stock display init
     * drives it low and the shutdown path drives it high; held low here
     * for full brightness.
     */
    GPIOA->MODER = (GPIOA->MODER & ~(3u << 16)) | (GPIO_MODER_OUTPUT << 16);
    GPIOA->OTYPER &= ~(1u << 8);
    gpio_set(PA(8), 0);

    /* SPI1: mode 3, master, fPCLK/2, software NSS, enabled. */
    SPI1->CR1 = 0;
    SPI1->CR2 = 0;
    SPI1->CR1 = SPI_CR1_CPHA | SPI_CR1_CPOL | SPI_CR1_MSTR | SPI_CR1_BR_DIV2 | SPI_CR1_SSI | SPI_CR1_SSM | SPI_CR1_SPE;

    /* Flush anything left in the data register. */
    (void)SPI1->SR;
    (void)SPI1->DR;
}

#ifndef SPI_RX_DELAY
#define SPI_RX_DELAY 8u /* loop passes after BSY before DR is read */
#endif

static uint8_t spi_xfer(uint8_t out)
{
    /*
     * Wait for room, write the byte, wait for the frame to finish, then
     * return the received byte.
     *
     * BSY alone is not enough on this part: it can clear a few cycles before
     * RXNE is set, and reading DR inside that window returns the *previous*
     * byte.  That produced a one-byte receive lag -- every 1 KiB dump chunk
     * began with 0xFF and every status/JEDEC read was shifted by one.  Wait
     * for RXNE (bounded, in case a clone never asserts it) before reading.
     */
    uint32_t guard = 200000u;
    while ((SPI1->SR & SPI_SR_TXE) == 0 && --guard != 0u)
    {
        /* wait for room in the transmit buffer */
    }

    /*
     * Access DR as a byte.  A 16-bit store makes the FIFO push two bytes, so
     * the flash sees an extra 0x00 between address bytes and latches
     * "00 A23 00" instead of "A23 A15 A7".  The read then repeats every
     * 64 KiB while every transfer still reports success -- a silent failure
     * that only shows up as a structurally wrong dump.
     */
    *(volatile uint8_t *)&SPI1->DR = out;

    guard = 200000u;
    while ((SPI1->SR & SPI_SR_BSY) != 0 && --guard != 0u)
    {
        /* wait for the frame to leave the shift register */
    }

    /*
     * RXNE: make sure the byte in DR belongs to this transfer.  BSY can clear
     * a couple of cycles before the received byte is committed, and reading
     * DR in that window returns the previous byte.  This part does not raise
     * RXNE reliably, so the loop doubles as a short settle delay -- keep it
     * small: 64 iterations cost ~20 us per byte (61 ms per 3 KiB chunk).
     */
    guard = SPI_RX_DELAY;
    while ((SPI1->SR & SPI_SR_RXNE) == 0 && --guard != 0u)
    {
        /* the received byte is not in DR yet */
    }

    /* Byte read for the same reason as the byte write above. */
    return (uint8_t)*(volatile uint8_t *)&SPI1->DR;
}

/*
 * The stock firmware switches the SPI1 pin set per device instead of leaving
 * both sets active (FUN_08001eac for the flash, FUN_08001eec for the panel):
 *
 *   flash: PA5/PA6/PA7 input, PB3/PB4/PB5 AF0, full duplex, CR1 = 0x347
 *   panel: PB3/PB4/PB5 input, PA5/PA7 AF0, PA6 D/C, half duplex, CR1 = 0xC347
 */
static void bus_nor(void)
{
    SPI1->CR1 &= ~SPI_CR1_SPE;

    /* Park the LCD pin set and release its D/C line. */
    GPIOA->MODER &= ~((3u << 10) | (3u << 12) | (3u << 14));

    /* PB3/PB4/PB5 alternate function 0. */
    GPIOB->MODER = (GPIOB->MODER & ~((3u << 6) | (3u << 8) | (3u << 10)))
                 | ((GPIO_MODER_AF << 6) | (GPIO_MODER_AF << 8) | (GPIO_MODER_AF << 10));
    GPIOB->AFR[0] &= ~((0xFu << 12) | (0xFu << 16) | (0xFu << 20));

    SPI1->CR1 = SPI_CR1_CPHA | SPI_CR1_CPOL | SPI_CR1_MSTR | SPI_CR1_BR_DIV2
              | SPI_CR1_SSI | SPI_CR1_SSM | SPI_CR1_SPE;
}

static void bus_lcd(void)
{
    SPI1->CR1 &= ~SPI_CR1_SPE;

    /* Park the flash pin set. */
    GPIOB->MODER &= ~((3u << 6) | (3u << 8) | (3u << 10));

    /* PA5/PA7 alternate function 0 (SCK/MOSI), PA6 a plain D/C output. */
    GPIOA->MODER = (GPIOA->MODER & ~((3u << 10) | (3u << 14)))
                 | ((GPIO_MODER_AF << 10) | (GPIO_MODER_AF << 14));
    GPIOA->AFR[0] &= ~((0xFu << 20) | (0xFu << 28));
    GPIOA->MODER = (GPIOA->MODER & ~(3u << 12)) | (GPIO_MODER_OUTPUT << 12);
    GPIOA->OTYPER &= ~((1u << 5) | (1u << 6) | (1u << 7));

    /* PB7 = panel /CS, plain output. */
    GPIOB->MODER = (GPIOB->MODER & ~(3u << 14)) | (GPIO_MODER_OUTPUT << 14);
    GPIOB->OTYPER &= ~(1u << 7);

    /* Half-duplex transmit, mode 3, master, fPCLK/2, SSM+SSI, SPE. */
    SPI1->CR1 = SPI_CR1_BIDIMODE | SPI_CR1_BIDIOE | SPI_CR1_CPHA | SPI_CR1_CPOL
              | SPI_CR1_MSTR | SPI_CR1_BR_DIV2 | SPI_CR1_SSI | SPI_CR1_SSM
              | SPI_CR1_SPE;
}


/* ----------------------------------------------------------------- NOR */

static void nor_read(uint32_t addr, volatile uint8_t *dst, uint32_t len)
{
    bus_nor();
    gpio_set(PA(15), 0); /* /CS low  */

    (void)spi_xfer(NOR_CMD_READ);
    (void)spi_xfer((uint8_t)(addr >> 16));
    (void)spi_xfer((uint8_t)(addr >> 8));
    (void)spi_xfer((uint8_t)(addr));

    while (len-- != 0u)
    {
        *dst++ = spi_xfer(0xFFu); /* 0xFF = dummy byte */
    }

    gpio_set(PA(15), 1); /* /CS high */
}

static void lcd_show_erasing(void); /* defined in the panel section */

/* Read the status register (0x05) and publish the byte for diagnostics. */
static uint8_t nor_read_sr(void)
{
    uint8_t sr;

    gpio_set(PA(15), 0);
    (void)spi_xfer(NOR_CMD_RDSR);
    sr = spi_xfer(0xFFu);
    gpio_set(PA(15), 1);

    ERASE_SR = sr;
    return sr;
}

/* ~15 ms between status polls, so a chip erase does not saturate the bus. */
static void nor_poll_delay(void)
{
    /* ~20 ms at 36 MHz: keeps erase status polling light. */
    volatile uint32_t n = 120000u;

    while (n-- != 0u)
    {
    }
}

/*
 * Chip erase: WREN (0x06), then 0x60, then poll RDSR (0x05) bit 0 (WIP)
 * until the device reports completion.
 *
 * WREN is mandatory: without it the flash has WEL=0 and silently ignores the
 * erase, leaving WIP clear immediately.  Returns 0 on success, -1 if the WIP
 * bit never clears.
 */
static int nor_chip_erase(void)
{
    uint32_t guard = ERASE_POLL_LIMIT;

    lcd_show_erasing();

    bus_nor();

    /* Write enable. */
    gpio_set(PA(15), 0);
    (void)spi_xfer(NOR_CMD_WREN);
    gpio_set(PA(15), 1);

    /* WEL (bit 1) must be set, otherwise the flash is write-protected and
     * will ignore the erase.  Give it one retry before giving up. */
    if ((nor_read_sr() & NOR_SR_WEL) == 0u)
    {
        nor_poll_delay();
        if ((nor_read_sr() & NOR_SR_WEL) == 0u)
        {
            return -2;
        }
    }

    /* Chip erase. */
    gpio_set(PA(15), 0);
    (void)spi_xfer(NOR_CMD_CHIP_ERASE);
    gpio_set(PA(15), 1);

    /* Let WIP assert before the first status read, otherwise a very fast
     * poll can see a still-clear bit and report instant success. */
    nor_poll_delay();

    for (;;)
    {
        if ((nor_read_sr() & NOR_SR_WIP) == 0u)
        {
            return 0;
        }
        if (--guard == 0u)
        {
            return -1;
        }

        nor_poll_delay();
    }
}

/*
 * Read the JEDEC identification (command 0x9F) and publish it in SRAM.
 *
 * A SPI NOR device answers with manufacturer ID, memory type and capacity
 * code; many also return a fourth "extended" byte.  Four bytes are clocked
 * out, so the extension is captured when present.  The fields are written
 * before the flag word, so a debugger polling 0x20001C30 never sees a
 * partially updated ID.
 *
 * If nothing drives MISO the result is all 0x00 or all 0xFF, which is still
 * recorded - the flag means "the command completed", not "a device answered".
 */
static void nor_jedec(void)
{
    uint8_t id[4];
    uint32_t i;

    JEDEC_FLAG = 0;
    JEDEC_ID = 0;
    JEDEC_MFG = 0;
    JEDEC_TYPE = 0;
    JEDEC_CAP = 0;
    JEDEC_EXT = 0;

    bus_nor();
    gpio_set(PA(15), 0); /* /CS low */

    (void)spi_xfer(NOR_CMD_JEDEC);
    for (i = 0; i < 4u; i++)
    {
        id[i] = spi_xfer(0xFFu); /* 0xFF = dummy byte */
    }

    gpio_set(PA(15), 1); /* /CS high */

    /*
     * 0x9F answers with manufacturer, memory type, capacity and optionally an
     * extension byte.  The fitted PUYA P25D64SH returns 85 60 17.
     */
    JEDEC_MFG = id[0];
    JEDEC_TYPE = id[1];
    JEDEC_CAP = id[2];
    JEDEC_EXT = id[3];
    JEDEC_ID = ((uint32_t)id[0] << 16) | ((uint32_t)id[1] << 8) | id[2];
    JEDEC_FLAG = JEDEC_MAGIC;
}

static void lcd_progress(uint32_t addr, uint32_t len);
static void lcd_progress_begin(uint32_t total);
static void lcd_show_writing(void);
static void lcd_show_mcu(void);
static void lcd_restore_idle(void);

/*
 * Perform one read into the SRAM buffer and publish the result.
 *
 * Status words are cleared first and the done flag is written last, so a
 * debugger polling 0x20001C04 never observes a half-updated result.
 */
static void nor_fetch(uint32_t addr, uint32_t len)
{
    volatile uint8_t *p = _flash_dump;
    uint32_t sum = 0;
    uint32_t i;

    DONE_FLAG = 0;
    DUMP_SUM = 0;
    USED_ADDR = 0;
    USED_LEN = 0;

    addr &= NOR_ADDR_MASK; /* the device takes 24 address bits */
    if (len > NOR_MAX_LEN)
    {
        len = NOR_MAX_LEN; /* buffer is 3072 bytes */
    }

    nor_read(addr, p, len);

    for (i = 0; i < len; i++)
    {
        sum += p[i];
    }

    USED_ADDR = addr;
    USED_LEN = len;
    DUMP_SUM = sum;
    DONE_FLAG = DUMP_MAGIC;

    /*
     * Publish the result first, then repaint: the host can already fetch the
     * buffer over SWD while the panel updates, so the redraw costs almost
     * nothing in dump throughput.
     */
    lcd_progress(addr, len);
}

/*
 * Stream the whole 8 MiB device.  After each chunk the host reads the buffer
 * and clears DONE; the helper then advances.  Only the final chunk skips the
 * wait, so the host is not required to acknowledge it.
 */
static void nor_dump_all(void)
{
    uint32_t addr = 0;

    while (addr < NOR_DUMP_SIZE)
    {
        uint32_t len = NOR_DUMP_SIZE - addr;

        if (len > NOR_MAX_LEN)
        {
            len = NOR_MAX_LEN;
        }

        nor_fetch(addr, len);
        addr += len;

        if (addr < NOR_DUMP_SIZE)
        {
            while (DONE_FLAG != 0u)
            {
                /* wait for the host to consume the buffer */
            }
        }
    }
}

/*
 * Copy one chunk of the MCU's own firmware (the on-chip flash at
 * 0x08000000) into the SRAM buffer.  The helper runs from SRAM, so the
 * internal flash is ordinary readable memory.  The result is published with
 * the same checksum/done handshake nor_fetch() uses.
 */
static void mcu_fetch(uint32_t addr, uint32_t len)
{
    volatile uint8_t *p = _flash_dump;
    uint32_t sum = 0;
    uint32_t i;

    DONE_FLAG = 0;
    DUMP_SUM = 0;
    USED_ADDR = 0;
    USED_LEN = 0;

    if (addr >= MCU_FW_SIZE)
    {
        len = 0;
    }
    else if (len > MCU_FW_SIZE - addr)
    {
        len = MCU_FW_SIZE - addr;
    }
    if (len > NOR_MAX_LEN)
    {
        len = NOR_MAX_LEN;
    }

    for (i = 0; i < len; i++)
    {
        uint8_t b = *(volatile const uint8_t *)(MCU_FW_BASE + addr + i);

        p[i] = b;
        sum += b;
    }

    USED_ADDR = addr;
    USED_LEN = len;
    DUMP_SUM = sum;
    DONE_FLAG = DUMP_MAGIC;

    lcd_progress(addr, len);
}

/*
 * Stream the whole 64 KiB on-chip firmware.  Same chunk/acknowledge
 * handshake as nor_dump_all(); the panel progress is scaled to 64 KiB and
 * the idle "Reading" screen returns when the dump finishes.
 */
static void mcu_dump_all(void)
{
    uint32_t addr = 0;

    lcd_show_mcu();
    lcd_progress_begin(MCU_FW_SIZE);

    while (addr < MCU_FW_SIZE)
    {
        uint32_t len = MCU_FW_SIZE - addr;

        if (len > NOR_MAX_LEN)
        {
            len = NOR_MAX_LEN;
        }

        mcu_fetch(addr, len);
        addr += len;

        if (addr < MCU_FW_SIZE)
        {
            while (DONE_FLAG != 0u)
            {
                /* wait for the host to consume the buffer */
            }
        }
    }

    lcd_restore_idle();
}

/*
 * Program one flash page.  WREN must precede every page, and WIP is polled
 * until the internal write finishes.
 */
static void nor_page_program(uint32_t addr, const uint8_t *src, uint32_t len)
{
    uint32_t i;

    gpio_set(PA(15), 0);
    (void)spi_xfer(NOR_CMD_WREN);
    gpio_set(PA(15), 1);

    gpio_set(PA(15), 0);
    (void)spi_xfer(NOR_CMD_PAGE_PROGRAM);
    (void)spi_xfer((uint8_t)(addr >> 16));
    (void)spi_xfer((uint8_t)(addr >> 8));
    (void)spi_xfer((uint8_t)(addr));
    for (i = 0; i < len; i++)
    {
        (void)spi_xfer(src[i]);
    }
    gpio_set(PA(15), 1);

    while ((nor_read_sr() & NOR_SR_WIP) != 0u)
    {
        /* page program takes a few hundred microseconds */
    }
}

/* Program one host chunk, split on 256-byte page boundaries. */
static void nor_write_chunk(uint32_t addr, uint32_t len)
{
    uint32_t off;

    bus_nor();

    for (off = 0; off < len; off += NOR_PAGE_SIZE)
    {
        uint32_t n = len - off;

        if (n > NOR_PAGE_SIZE)
        {
            n = NOR_PAGE_SIZE;
        }

        nor_page_program(addr + off, _flash_dump + off, n);
    }
}

/*
 * Stream 8 MiB from the host into the flash.  The host fills the buffer,
 * writes WCHUNK_MAGIC to DONE, and waits for DONE_MAGIC after each chunk.
 */
static void nor_write_all(void)
{
    uint32_t addr = 0;

    lcd_show_writing();
    lcd_progress(0u, 0u);
    DONE_FLAG = WRITE_READY_MAGIC;

    while (addr < NOR_DUMP_SIZE)
    {
        uint32_t len = NOR_DUMP_SIZE - addr;

        if (len > NOR_MAX_LEN)
        {
            len = NOR_MAX_LEN;
        }

        while (DONE_FLAG != WCHUNK_MAGIC)
        {
            /* wait for the host to fill the buffer */
        }

        nor_write_chunk(addr, len);
        addr += len;

        lcd_progress(addr, 0u);
        DONE_FLAG = DUMP_MAGIC;
    }
}

/* --------------------------------------------------------------- panel */

/*
 * Panel rotation, following the stock FUN_08007364() table:
 *   0: MADCTL 0xC0, 108x160, column offset 10
 *   1: MADCTL 0xB0, 160x108, row offset 10
 *   2: MADCTL 0x00, 108x160, column offset 10   (180 deg from upright)
 *   3: MADCTL 0x70, 160x108, row offset 10
 * Rotation 0 is the upright orientation: the stock init selects it with
 * FUN_08007364(0) and draws its boot splash in it.  Rotations 0 and 2 use
 * the same offsets and differ only by MX|MY, so 2 is 180 degrees from
 * upright.  Override with -DLCD_ROTATION=n.
 */
#ifndef LCD_ROTATION
#define LCD_ROTATION 0
#endif

#if LCD_ROTATION == 0
#define LCD_MADCTL 0xC0u
#define LCD_W 108
#define LCD_H 160
#define LCD_XOFF 10
#define LCD_YOFF 0
#elif LCD_ROTATION == 1
#define LCD_MADCTL 0xB0u
#define LCD_W 160
#define LCD_H 108
#define LCD_XOFF 0
#define LCD_YOFF 10
#elif LCD_ROTATION == 2
#define LCD_MADCTL 0x00u
#define LCD_W 108
#define LCD_H 160
#define LCD_XOFF 10
#define LCD_YOFF 0
#else
#define LCD_MADCTL 0x70u
#define LCD_W 160
#define LCD_H 108
#define LCD_XOFF 0
#define LCD_YOFF 10
#endif

#define LCD_BLACK 0x0000u
#define LCD_WHITE 0xFFFFu

static void lcd_delay(uint32_t ms)
{
    /* Calibrated for the 36 MHz PLL clock (~1.5 ms per unit). */
    volatile uint32_t n = ms * 9000u;
    while (n-- != 0u)
    {
    }
}

/*
 * One byte to the panel, framed exactly like the stock code.
 *
 * FUN_080053c8 (command) and FUN_080054c0 (data) both wrap *each individual
 * byte* in its own /CS pulse and both leave D/C high at the end; the data
 * helper does not touch D/C at all.  FUN_0800782e also re-asserts BIDIOE in
 * CR1 immediately before every byte.  Holding /CS low across a command and
 * its parameters is the usual ST77xx/ST7789 style and this controller does
 * not accept it - the panel simply ignores the whole stream.
 */
static void lcd_write(int data, uint8_t v)
{
    gpio_set(PB(7), 0); /* /CS low  */

    if (data)
    {
        gpio_set(PA(6), 1); /* D/C high = parameter/data */
    }
    else
    {
        gpio_set(PA(6), 0); /* D/C low  = command        */
    }

    /* FUN_0800782e: CR1 = (CR1 & ~BIDIOE) | BIDIOE, before every byte. */
    SPI1->CR1 = (uint16_t)((SPI1->CR1 & ~SPI_CR1_BIDIOE) | SPI_CR1_BIDIOE);

    (void)spi_xfer(v);

    gpio_set(PA(6), 1); /* D/C high, as the stock leaves it       */
    gpio_set(PB(7), 1); /* /CS high, one pulse per byte           */
}

static void lcd_cmd0(uint8_t cmd)
{
    lcd_write(0, cmd);
}

static void lcd_cmd1(uint8_t cmd, uint8_t p)
{
    lcd_write(0, cmd);
    lcd_write(1, p);
}

static void lcd_pix(uint16_t color)
{
    /* Pixel bytes are framed like every other byte: own /CS pulse, D/C high. */
    lcd_write(1, (uint8_t)(color >> 8));
    lcd_write(1, (uint8_t)color);
}

/* Set the drawing window and enter RAM write.  Each byte self-frames. */
static void lcd_win(uint16_t x, uint16_t y, uint16_t w, uint16_t h)
{
    uint16_t xe;
    uint16_t ye;

    x = (uint16_t)(x + LCD_XOFF);
    y = (uint16_t)(y + LCD_YOFF);
    xe = (uint16_t)(x + w - 1u);
    ye = (uint16_t)(y + h - 1u);

    lcd_write(0, 0x2A);
    lcd_write(1, (uint8_t)(x >> 8));
    lcd_write(1, (uint8_t)x);
    lcd_write(1, (uint8_t)(xe >> 8));
    lcd_write(1, (uint8_t)xe);
    lcd_write(0, 0x2B);
    lcd_write(1, (uint8_t)(y >> 8));
    lcd_write(1, (uint8_t)y);
    lcd_write(1, (uint8_t)(ye >> 8));
    lcd_write(1, (uint8_t)ye);
    lcd_write(0, 0x2C);
}

static void lcd_fill(uint16_t color)
{
    uint32_t i;

    lcd_win(0, 0, LCD_W, LCD_H);
    for (i = 0; i < (uint32_t)LCD_W * LCD_H; i++)
    {
        lcd_pix(color);
    }
}

/*
 * Init sequence taken from the stock firmware (FUN_080055dc):
 * {command, parameter count, parameters...}, 0x00 terminates.
 */
static const uint8_t lcd_init_seq[] = {
    0x11, 0,
    0xFF, 1, 0xA5,
    0x3A, 1, 0x55, /* 16-bit RGB565 */
    0x3E, 1, 0x00,
    0x51, 1, 0x16,
    0x52, 1, 0x11,
    0x53, 1, 0x11,
    0x63, 1, 0x02,
    0x64, 1, 0x02,
    0x82, 1, 0x00,
    0x83, 1, 0x13,
    0x84, 1, 0x02,
    0x85, 1, 0x89,
    0x86, 1, 0x00,
    0x87, 1, 0x16,
    0x88, 1, 0x44,
    0x89, 1, 0x4F,
    0x93, 1, 0x63,
    0x94, 1, 0x07,
    0xB1, 1, 0x05,
    0xB2, 1, 0x88,
    0xB3, 1, 0x04,
    0xB4, 1, 0x34,
    0xB5, 1, 0x32,
    0x44, 1, 0x00,
    0xC5, 1, 0x01,
    0x21, 0, /* display inversion on */
    0x70, 1, 0x01,
    0x71, 1, 0x27,
    0x72, 1, 0x01,
    0x73, 1, 0x01,
    0x74, 1, 0x0C,
    0x75, 1, 0x0F,
    0x76, 1, 0x29,
    0x77, 1, 0x09,
    0x78, 1, 0x06,
    0x79, 1, 0x3A,
    0x7A, 1, 0x04,
    0x7B, 1, 0x0A,
    0x7C, 1, 0x0D,
    0x7D, 1, 0x0B,
    0x7E, 1, 0x25,
    0x7F, 1, 0x0F,
    0xA0, 1, 0x0F,
    0xA1, 1, 0x36,
    0xA2, 1, 0x08,
    0xA3, 1, 0x08,
    0xA4, 1, 0x06,
    0xA5, 1, 0x04,
    0xA6, 1, 0x1D,
    0xA7, 1, 0x06,
    0xA8, 1, 0x08,
    0xA9, 1, 0x1C,
    0xAA, 1, 0x0A,
    0xAB, 1, 0x13,
    0xAC, 1, 0x08,
    0xAD, 1, 0x04,
    0xAE, 1, 0x0A,
    0xAF, 1, 0x01,
    0xC3, 1, 0x11,
    0xE6, 1, 0x00,
    0xFF, 1, 0x00,
    0x35, 1, 0x00,
    0x11, 0,
    0x00};

static void lcd_init(void)
{
    const uint8_t *p = lcd_init_seq;
    uint8_t cmd;
    uint8_t n;

    bus_lcd();

    /*
     * PF1 = board power hold, push-pull output.  Raised before the panel
     * is touched, matching the stock board init (FUN_08004cf8 drives it
     * high with the GPIOF clock enabled).
     */
    GPIOF->MODER = (GPIOF->MODER & ~(3u << 2)) | (GPIO_MODER_OUTPUT << 2);
    GPIOF->OTYPER &= ~(1u << 1);
    gpio_set(PF(1), 1);

    /*
     * Board pins, copied from the stock board init FUN_08004cf8:
     *
     *   PA12  output, driven LOW
     *   PA9   output, driven HIGH
     *   PA10  output, driven HIGH
     *   PB6   output, driven LOW
     *
     * PA9/PA10 are the bit-banged I2C SCL/SDA pair (FUN_080044c drives
     * 0x200/0x400 on GPIOA).  HIGH is the idle state; this helper used to
     * drive both LOW, which parks the bus in a start condition and can keep
     * an I2C device on the board in a bad state.
     */
    GPIOA->MODER = (GPIOA->MODER & ~(3u << 24)) | (GPIO_MODER_OUTPUT << 24);
    GPIOA->OTYPER &= ~(1u << 12);
    gpio_set(PA(12), 0);

    GPIOA->MODER = (GPIOA->MODER & ~(3u << 20)) | (GPIO_MODER_OUTPUT << 20);
    GPIOA->OTYPER &= ~(1u << 10);
    gpio_set(PA(10), 1);

    GPIOA->MODER = (GPIOA->MODER & ~(3u << 18)) | (GPIO_MODER_OUTPUT << 18);
    GPIOA->OTYPER &= ~(1u << 9);
    gpio_set(PA(9), 1);

    GPIOB->MODER = (GPIOB->MODER & ~(3u << 12)) | (GPIO_MODER_OUTPUT << 12);
    GPIOB->OTYPER &= ~(1u << 6);
    gpio_set(PB(6), 0);

    STAGE = 4;

    gpio_set(PA(15), 1);   /* keep the NOR flash off the bus */
    gpio_set(PB(7), 1);    /* panel /CS idle high            */

    /* PA4 = panel reset (active low), PB2 = panel power (driven low). */
    gpio_set(PA(4), 0);
    lcd_delay(10);
    gpio_set(PA(4), 1);
    lcd_delay(20);
    STAGE = 5;

    while ((cmd = *p++) != 0x00u)
    {
        n = *p++;
        lcd_write(0, cmd);
        while (n-- != 0u)
        {
            lcd_write(1, *p++);
        }
        if (cmd == 0x11u)
        {
            lcd_delay(120);
        }
    }

    STAGE = 6;

    /* Apply the selected rotation, then clear and enable the display. */
    lcd_cmd1(0x36, (uint8_t)LCD_MADCTL);
    STAGE = 7;
    lcd_fill(LCD_BLACK);
    STAGE = 8;
    lcd_cmd0(0x29); /* display on */
    STAGE = 9;
}

/* 5x7 glyphs for "Reading" (one byte per row, bit 4 = leftmost pixel). */
static const uint8_t lcd_word_reading[7 * 7] = {
    0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11, /* R */
    0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E, /* e */
    0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F, /* a */
    0x01, 0x01, 0x0F, 0x11, 0x11, 0x11, 0x0F, /* d */
    0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E, /* i */
    0x00, 0x00, 0x16, 0x19, 0x11, 0x11, 0x11, /* n */
    0x00, 0x00, 0x0E, 0x11, 0x0F, 0x01, 0x0E  /* g */
};

/* "Writing", for the program status. */
static const uint8_t lcd_word_writing[7 * 7] = {
    0x11, 0x11, 0x11, 0x15, 0x15, 0x15, 0x0A, /* W */
    0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10, /* r */
    0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E, /* i */
    0x04, 0x04, 0x1F, 0x04, 0x04, 0x04, 0x03, /* t */
    0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E, /* i */
    0x00, 0x00, 0x16, 0x19, 0x11, 0x11, 0x11, /* n */
    0x00, 0x00, 0x0E, 0x11, 0x0F, 0x01, 0x0E  /* g */
};

/* "Erasing", for the chip-erase status. */
static const uint8_t lcd_word_erasing[7 * 7] = {
    0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F, /* E */
    0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10, /* r */
    0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F, /* a */
    0x00, 0x00, 0x0F, 0x10, 0x0E, 0x01, 0x1E, /* s */
    0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E, /* i */
    0x00, 0x00, 0x16, 0x19, 0x11, 0x11, 0x11, /* n */
    0x00, 0x00, 0x0E, 0x11, 0x0F, 0x01, 0x0E  /* g */
};

/* "MCU", for the on-chip firmware dump. */
static const uint8_t lcd_word_mcu[3 * 7] = {
    0x11, 0x1B, 0x15, 0x11, 0x11, 0x11, 0x11, /* M */
    0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E, /* C */
    0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E  /* U */
};

static void lcd_text(int x, int y, const uint8_t *glyphs, int count,
                     uint16_t fg, uint16_t bg, int scale)
{
    int i;
    int r;
    int c;
    int sy;
    int sx;

    for (i = 0; i < count; i++)
    {
        const uint8_t *g = glyphs + i * 7;

        lcd_win((uint16_t)(x + i * 6 * scale), (uint16_t)y,
                (uint16_t)(5 * scale), (uint16_t)(7 * scale));

        for (r = 0; r < 7; r++)
        {
            for (sy = 0; sy < scale; sy++)
            {
                for (c = 0; c < 5; c++)
                {
                    uint16_t col = (g[r] & (0x10u >> c)) ? fg : bg;
                    for (sx = 0; sx < scale; sx++)
                    {
                        lcd_pix(col);
                    }
                }
            }
        }
    }
}

#define TEXT_SCALE 2
#define READ_Y ((LCD_H - 7 * TEXT_SCALE) / 2)

static void lcd_draw_center(const uint8_t *glyphs, int count)
{
    int x = (LCD_W - count * 6 * TEXT_SCALE) / 2;

    lcd_text(x, READ_Y, glyphs, count, LCD_WHITE, LCD_BLACK, TEXT_SCALE);
}

static void lcd_show_reading(void)
{
    lcd_draw_center(lcd_word_reading, 7);
}

static void lcd_show_writing(void)
{
    bus_lcd();
    gpio_set(PA(15), 1);
    lcd_fill(LCD_BLACK);
    lcd_draw_center(lcd_word_writing, 7);
}

static void lcd_show_erasing(void)
{
    /* Take the shared bus before touching the panel, then wipe the screen:
     * the percentage line does not apply during an erase. */
    bus_lcd();
    gpio_set(PA(15), 1);
    lcd_fill(LCD_BLACK);
    lcd_draw_center(lcd_word_erasing, 7);
}

static void lcd_show_mcu(void)
{
    bus_lcd();
    gpio_set(PA(15), 1);
    lcd_fill(LCD_BLACK);
    lcd_draw_center(lcd_word_mcu, 3);
}

/*
 * Percentage line under the message.  The figure is derived straight from
 * each completed request and the extent selected by the current request
 * (8 MiB for the NOR, 64 KiB for the on-chip firmware), so it survives
 * restarts and out-of-order probes without any extra bookkeeping.
 */
static const uint8_t lcd_digits[11 * 7] = {
    0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E, /* 0 */
    0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E, /* 1 */
    0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F, /* 2 */
    0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E, /* 3 */
    0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02, /* 4 */
    0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E, /* 5 */
    0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E, /* 6 */
    0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08, /* 7 */
    0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E, /* 8 */
    0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C, /* 9 */
    0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03  /* % */
};

#define PCT_SCALE 2
#define PCT_Y (READ_Y + 7 * TEXT_SCALE + 10) /* just under the message */
#define PCT_CELL (5 * PCT_SCALE)
#define PCT_ADV (6 * PCT_SCALE)
#define PCT_BAND (3 * PCT_ADV + PCT_CELL) /* widest string, "100%" */

static uint32_t lcd_last_pct = 0xFFFFFFFFu;
static uint32_t lcd_progress_total = NOR_DUMP_SIZE;

static void lcd_progress(uint32_t addr, uint32_t len)
{
    uint32_t done = addr + len;
    uint32_t pct;
    uint8_t digits[3];
    int nd = 0;
    int i;
    int width;
    int x;

    if (done > lcd_progress_total)
    {
        done = lcd_progress_total;
    }
    pct = (done * 100u) / lcd_progress_total;
    if (pct == lcd_last_pct)
    {
        return; /* only repaint when the displayed figure changes */
    }
    lcd_last_pct = pct;

    /* nor_fetch() leaves the shared bus on the flash pin set; switch back. */
    bus_lcd();
    gpio_set(PA(15), 1); /* keep the NOR flash off the bus */

    if (pct >= 100u)
    {
        digits[nd++] = 1;
        digits[nd++] = 0;
        digits[nd++] = 0;
    }
    else
    {
        if (pct >= 10u)
        {
            digits[nd++] = (uint8_t)(pct / 10u);
        }
        digits[nd++] = (uint8_t)(pct % 10u);
    }

    /* Clear a fixed-width band first: 9% -> 10% -> 100% must not leave the
     * narrower earlier string behind. */
    lcd_win((uint16_t)((LCD_W - PCT_BAND) / 2), PCT_Y,
            (uint16_t)PCT_BAND, (uint16_t)(7 * PCT_SCALE));
    for (i = 0; i < PCT_BAND * 7 * PCT_SCALE; i++)
    {
        lcd_pix(LCD_BLACK);
    }

    /* Draw each glyph straight from the font: copying rows into a scratch
     * buffer makes gcc emit a memcpy call, and this image links no libc. */
    width = (nd * PCT_ADV) + PCT_CELL;
    x = (LCD_W - width) / 2;
    for (i = 0; i < nd; i++)
    {
        lcd_text(x, PCT_Y, lcd_digits + digits[i] * 7, 1,
                 LCD_WHITE, LCD_BLACK, PCT_SCALE);
        x += PCT_ADV;
    }
    lcd_text(x, PCT_Y, lcd_digits + 10 * 7, 1, LCD_WHITE, LCD_BLACK, PCT_SCALE);
}

/* Select the extent for the next progress scale and repaint 0%. */
static void lcd_progress_begin(uint32_t total)
{
    lcd_progress_total = (total != 0u) ? total : 1u;
    lcd_last_pct = 0xFFFFFFFFu;
    lcd_progress(0u, 0u);
}

static void lcd_progress_reset(void)
{
    lcd_progress_begin(NOR_DUMP_SIZE);
}

/* Return the panel to the idle "Reading" screen after an erase. */
static void lcd_restore_idle(void)
{
    bus_lcd();
    gpio_set(PA(15), 1);
    lcd_fill(LCD_BLACK);
    lcd_show_reading();
    lcd_progress_reset();
}


/* ---------------------------------------------------------------- main */

int main(void)
{
    STAGE = 1;

    clock_init();
    spi1_init();
    STAGE = 2;

    /* Identify the devices first, so both IDs are available even if no read
     * request is ever made. */
    nor_jedec();
    STAGE = 3;

    /* Bring the panel up, then put the status message on it. */
    lcd_init();
    lcd_show_reading();
    lcd_progress_reset();
    STAGE = 10;

    /* Discard stale request words left in SRAM by an earlier run.  A host
     * writes the magics only after this point (stage 11). */
    REQ_ERASE = 0;
    ERASE_DONE = 0;
    REQ_MAGIC = 0;
    STAGE = 11;

    /*
     * Stay resident and service requests.  The erase magic is checked first;
     * it is cleared before the long operation so a request runs only once.
     */
    for (;;)
    {
        if (REQ_ERASE == ERASE_MAGIC)
        {
            int ok;

            REQ_ERASE = 0;
            ERASE_DONE = 0;

            ok = nor_chip_erase();
            lcd_restore_idle();

            ERASE_DONE = (ok == 0) ? ERASE_DONE_MAGIC : ERASE_FAIL_MAGIC;
        }

        if (REQ_MAGIC == REQ_MAGIC_VALUE)
        {
            REQ_MAGIC = 0;
            nor_dump_all();
        }
        else if (REQ_MAGIC == MCU_DUMP_MAGIC)
        {
            REQ_MAGIC = 0;
            mcu_dump_all();
        }
        else if (REQ_MAGIC == WRITE_MAGIC)
        {
            REQ_MAGIC = 0;
            nor_write_all();
        }
    }
}
