<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

Mimic is a programmable bit engine in the style of the RP2040 PIO: a variable-length instruction set (4, 8, 16 and 32-bit
instructions: JMP, WAIT, IN, OUT, PUSH, PULL, MOV, IRQ, SET, with side-set and delay fields) runs from on-chip SRAM
(IHP SRAM macros, 256 x 32-bit words; an instruction may start on any nibble) and drives eight pins with cycle-exact
timing: one instruction per engine cycle plus its delay. New protocols are added after fabrication by loading a new
program; UART, SPI (master and slave), I2C (master and slave), QSPI flash, 1-Wire, PS/2, I2S, WS2812 and more exist as programs.

The engine has four 32-bit scratch registers, 64-bit input and output shift registers with automatic push / pull, a 16-bit
clock divider, a zero-cost hardware loop (wrap), 8 IRQ flags, and 8-entry x 64-bit TX and RX FIFOs to the host. Each pin has
an output value and an output enable, so open-drain buses are made by toggling the enable. Inputs pass a 2-flop synchroniser.

The host (the RP2350 on the demo board) talks to Mimic over a 4-wire SPI link plus an IRQ line: it loads programs,
configures the engine (pin mapping, shift directions, clock divider, start address), starts and stops it, and streams data
through the FIFOs. The register map is the one of Mimic's AXI4 version in an FPGA SoC.

A build option makes the chip two engines (each with a 128-word program memory, sharing a FIFO pool); engine 1 then uses
ui[7:3] as inputs and uo[7:2] as outputs (fixed-direction protocols such as UART, SPI, I2S).

## How to test

SPI mode 0 (or 3), MSB first, SCK at most clk / 4 (clk / 5 recommended: 10 MHz at the 50 MHz project clock).
Every transfer is one CS_n-low frame:

| Byte | MOSI | MISO |
|---|---|---|
| 0 | CMD = {W, INC, STB, 0, A[11:8]} | 0x00 |
| 1 | A[7:0] (register offset, 8-byte aligned) | STATUS |
| write: optional STRB byte (STB = 1), then 8 bytes per 64-bit word, little endian | data | STATUS |
| read: one dummy byte, then 8 bytes per word | ignored | data, little endian |

W = 1 writes, INC = 1 steps the address by 8 per word (program loads), INC = 0 keeps it (FIFO streaming).

The link can switch to 4 data bits per SCK edge (about 6 MB/s each way at clk / 4): write 1 to LINK (offset 0x3F8); from the next frame on,
D0..D3 in are ui[1], ui[3], ui[4], ui[5] and D0..D3 out are uo[0], uo[2], uo[3], uo[4], high nibble of each byte first. Byte 0 of a frame
reads 0x00 on the 1-bit link and 0xF0 on the 4-bit link; a CS_n pulse without SCK edges always returns to the 1-bit link.

STATUS = {IRQ, ERR, e1 RX_AVAIL, e1 TX_FULL, e1 EN, e0 RX_AVAIL, e0 TX_FULL, e0 EN}; ERR reports an unmapped offset or an
aborted frame. A 2-byte frame is a status poll.

Main registers: 0x000 ID ("MIMC"), 0x008 CTRL (EN, RESTART, FIFO flushes), 0x010 MODE (start address), 0x018 CLKDIV,
0x020 PINCTRL, 0x028 EXECCTRL (wrap), 0x030 SHIFTCTRL, 0x038 STATUS, 0x040 TXFIFO, 0x048 RXFIFO, 0x058 IRQ_EN,
0x080 PIN_OUT, 0x088 PIN_OE, 0x400-0x7FF program memory (written while the engine is stopped).

Example (UART TX on uio[0], 8 engine cycles per bit): load the `uart_tx` program at 0x400, write PIN_OUT = PIN_OE = 1,
PINCTRL = 0x11001010, SHIFTCTRL = 3, CLKDIV (bit time = 8 x (CLKDIV + 1) clocks), CTRL = 2 (restart), CTRL = 1 (enable),
then write bytes to TXFIFO. The cocotb bench in `test/` does this, and runs the SPI and I2C master programs against
pin-level device models.

## External hardware

Whatever the loaded program talks to, on the uio pins (e.g. a UART adapter, an SPI or I2C device on a PMOD; I2C needs
pull-ups). The host link needs only the demo board's RP2350.
