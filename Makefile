# Build a position-dependent, SRAM-resident SPI-NOR reader.
#
# Output:
#   build/spi_nor_ram.elf   symbols + sections (load with GDB / probe)
#   build/spi_nor_ram.bin   flat image, link address 0x20000000
#
# Every allocatable section is placed in SRAM by link.ld, so the produced
# image runs entirely from SRAM and never touches the on-chip flash.

CROSS   ?= arm-none-eabi-
CC      := $(CROSS)gcc
OBJCOPY := $(CROSS)objcopy
OBJDUMP := $(CROSS)objdump
READELF := $(CROSS)readelf
NM      := $(CROSS)nm
SIZE    := $(CROSS)size

# Panel rotation: 0/2 = 108x160 portrait, 1/3 = 160x108 landscape
# 0 is upright (MADCTL 0xC0, the stock boot-splash orientation); 2 is 180 deg.
LCD_ROTATION ?= 0

TARGET  := spi_nor_ram
BUILD   := build

SRCS    := src/startup.c src/main.c
OBJS    := $(SRCS:src/%.c=$(BUILD)/%.o)
DEPS    := $(OBJS:.o=.d)

CFLAGS  := -mcpu=cortex-m0 -mthumb -mfloat-abi=soft -std=c11 \
           -Os -g3 \
           -Wall -Wextra -Werror \
           -ffunction-sections -fdata-sections -fno-common \
           -Iinclude -DLCD_ROTATION=$(LCD_ROTATION) -MMD -MP

LDFLAGS := -T link.ld -nostdlib -nostartfiles \
           -Wl,--gc-sections \
           -Wl,-Map=$(BUILD)/$(TARGET).map \
           -Wl,--print-memory-usage

LDLIBS  := -lgcc

.PHONY: all clean size verify disasm dump dump-mcu

all: $(BUILD)/$(TARGET).elf $(BUILD)/$(TARGET).bin

# Load the SRAM helper and stream the whole 8 MiB SPI NOR flash.
dump: $(BUILD)/$(TARGET).bin
	./vtool.py -r nor_dump.bin

# Dump the MCU's own 64 KiB on-chip firmware instead.
dump-mcu: $(BUILD)/$(TARGET).bin
	./vtool.py -m mcu_fw.bin

$(BUILD)/%.o: src/%.c | $(BUILD)
	$(CC) $(CFLAGS) -c $< -o $@

$(BUILD)/$(TARGET).elf: $(OBJS) link.ld | $(BUILD)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(OBJS) $(LDLIBS)

$(BUILD)/$(TARGET).bin: $(BUILD)/$(TARGET).elf
	$(OBJCOPY) -O binary $< $@

$(BUILD):
	mkdir -p $@

size: $(BUILD)/$(TARGET).elf
	$(SIZE) $<

# Confirms the image really is a runnable SRAM blob: correct initial SP,
# Thumb reset vector, and small enough to sit below the 0x20001000 buffer.
verify: $(BUILD)/$(TARGET).elf $(BUILD)/$(TARGET).bin
	@echo "== sections =="
	@$(READELF) -SW $< | sed -n 's/^ *\[ *[0-9]*\] //p'
	@echo
	@echo "== SRAM data area =="
	@$(NM) -n $< | grep -E ' (_flash_dump|_flash_sum|_done_flag|_req_magic|_req_addr|_req_len|_used_addr|_used_len|_jedec_id|_jedec_mfg|_jedec_type|_jedec_cap|_jedec_ext|_jedec_flag|_lcd_id|_lcd_raw|_lcd_flag|_estack)$$'
	@echo
	@echo "== flat image =="
	@BIN=$(BUILD)/$(TARGET).bin; \
	 printf 'initial SP  : 0x'; od -An -tx4 -N4 $$BIN | tr -d ' \n'; echo; \
	 v=$$(od -An -tx4 -j4 -N4 $$BIN | tr -d ' \n'); \
	 if [ $$((0x$$v & 1)) -ne 1 ]; then \
	   echo "ERROR: reset vector 0x$$v is not a Thumb address"; exit 1; \
	 fi; \
	 echo "reset vector: 0x$$v (Thumb)"; \
	 n=$$(stat -c%s $$BIN); \
	 echo "image size  : $$n bytes"; \
	 if [ $$n -gt 4096 ]; then echo "ERROR: image does not fit below 0x20001000"; exit 1; fi

disasm: $(BUILD)/$(TARGET).elf
	$(OBJDUMP) -d -M force-thumb $<

clean:
	rm -rf $(BUILD)

-include $(DEPS)
