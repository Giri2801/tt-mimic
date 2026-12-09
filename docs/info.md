<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

Mimic is a programmable bit engine in the style of the RP2040 PIO: a variable-length instruction set (4, 8, 16 and 32-bit
instructions: JMP, WAIT, IN, OUT, PUSH, PULL, MOV, IRQ, SET, with side-set and delay fields) runs from on-chip SRAM
(an instruction may start on any nibble) and drives pins with cycle-exact timing: one instruction per engine cycle plus its
delay. New protocols are added after fabrication by loading a new program; UART, SPI (master and slave), I2C (master and slave),
QSPI flash, 1-Wire, PS/2, I2S, WS2812 and more exist as programs.

The chip has **two engines**. Each has its own program memory of 128 x 32-bit words (four IHP SRAM macros per engine), four
32-bit scratch registers, 64-bit input and output shift registers with automatic push / pull, a 16-bit clock divider and a
zero-cost hardware loop (wrap). The engines share 8 IRQ flags (they can synchronise through them) and a pool of 16 x 64-bit FIFO
entries that holds the TX and RX FIFO of each engine (4 entries each at reset; POOL_CFG changes the split). Inputs pass a 2-flop
synchroniser.

Pins: engine 0 drives the eight uio pins, each with an output value and an output enable, so open-drain buses (I2C, 1-Wire) are
made by toggling the enable. Engine 1 uses split pads: its pin i (0..4) outputs on uo[2 + i] and reads ui[3 + i], pin 5 is
output only (uo[7]); a released output reads high. Engine 1 therefore suits fixed-direction protocols (UART, SPI, I2S, WS2812,
JTAG). In the 4-bit link mode (below) engine 1 keeps only its pins 3..5.

**Engine 0 has a CRC unit** on its shift path (engine 1 has none): IN / OUT instructions with the `crc` flag feed 1 to 8 bits each
into a configurable CRC of width 1..32 (polynomial, initial value, final XOR, output reflection), with no extra cycles, so a program
can send or check CRC-32 (Ethernet), CRC-16 (USB, SD data), CRC-15 (CAN), CRC-7 (SD command), CRC-8 (1-Wire, SMBus) or CRC-5 (USB)
while the bits go out or come in. Details below.

The host (the RP2350 on the demo board) talks to Mimic over a 4-wire SPI link plus an IRQ line: it loads programs,
configures the engines (pin mapping, shift directions, clock divider, start address), starts and stops them, and streams data
through the FIFOs. The register map is the one of Mimic's AXI4 version in an FPGA SoC.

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

Address map: 0x000-0x0FF engine 0 registers, 0x100-0x147 shared block, 0x400-0x5FF engine 0 program memory (128 words),
0x800-0x8FF engine 1 registers (engine 0's offsets + 0x800), 0xC00-0xDFF engine 1 program memory. Program memory is written while
that engine is stopped. Per-engine registers (engine 0 offsets): 0x000 ID ("MIMC"; bits [55:48] FEATURES: bit 0 = CRC unit, bit 2 =
two-engine chip; bits [59:56] engine number), 0x008 CTRL (EN, RESTART, FIFO flushes), 0x010 MODE (start address), 0x018 CLKDIV,
0x020 PINCTRL, 0x028 EXECCTRL (wrap), 0x030 SHIFTCTRL, 0x038 STATUS, 0x040 TXFIFO, 0x048 RXFIFO, 0x058 IRQ_EN,
0x050 IRQ_STATUS, 0x078 ERR ([3] ILLEGAL), 0x080 PIN_OUT, 0x088 PIN_OE, 0x090 PIN_IN, 0x0A0-0x0D0 CRC unit (engine 0 only). Shared block: 0x108 POOL_CFG (FIFO depths TX0 [5:0], RX0 [13:8],
TX1 [21:16], RX1 [29:24], sum at most 16, changed only while both engines are stopped with empty FIFOs), 0x118 FLAGS.

Example (UART TX on uio[0], 8 engine cycles per bit): load the `uart_tx` program at 0x400, write PIN_OUT = PIN_OE = 1,
PINCTRL = 0x11001010, SHIFTCTRL = 3, CLKDIV (bit time = 8 x (CLKDIV + 1) clocks), CTRL = 2 (restart), CTRL = 1 (enable),
then write bytes to TXFIFO. The cocotb bench in `test/` does this, and runs the SPI and I2C master programs against
pin-level device models.

### CRC unit (engine 0)

Instructions (32-bit forms; the assembler `tools/mimic_asm.py` of the Mimic repository encodes them):

| Instruction | Effect |
|---|---|
| `out <dst>, n crc` / `in <src>, n crc` | as without the flag, and the same n bits (1..8) enter the CRC in shift order |
| `mov <dst>, crc` | the CRC result (both 32-bit halves of a 64-bit destination), e.g. `mov osr, crc` to send it |
| `mov crc, <src>` | load the raw CRC register (save / restore, several CRC lanes) |
| `crc init` | CRC register = initial value (CTRL.RESTART does the same) |

Registers (engine 0 window): 0x0A0 CRC_CFG (`[4:0]` width - 1, `[8]` REFOUT, `[9]` REVIN), 0x0A8 CRC_POLY, 0x0B0 CRC_INIT,
0x0B8 CRC_XOROUT, 0x0C0 CRC_VALUE (read-only result), 0x0C8 CRC_CTRL (bit 0 = load the initial value), 0x0D0 CRC_RAW.
POLY and INIT are MSB-justified (value << (32 - width)); XOROUT is right-justified when REFOUT = 1 and MSB-justified otherwise.
The reset values are CRC-32 as Ethernet sends it (CFG 0x11F, POLY 0x04C11DB7, INIT and XOROUT 0xFFFFFFFF). Other presets
(CFG / POLY / INIT / XOROUT): CRC-16/USB 0x10F / 0x80050000 / 0xFFFF0000 / 0xFFFF; CRC-16/XMODEM (SD data) 0x00F / 0x10210000 / 0 / 0;
CRC-15/CAN 0x00E / 0x8B320000 / 0 / 0; CRC-7/MMC (SD command) 0x006 / 0x12000000 / 0 / 0; CRC-8/MAXIM (1-Wire) 0x107 / 0x31000000 / 0 / 0;
CRC-5/USB 0x104 / 0x28000000 / 0xF8000000 / 0x1F. LSB-first protocols shift right, MSB-first ones shift left. To check a received
frame, feed it including its CRC field and set XOROUT to the residue: the result is then 0 for a good frame (`mov x, crc`, `jmp !x`).
A `mov <dst>, crc` right after a flagged IN / OUT (CLKDIV = 0, no delay) still sees the value before that feed: put one
instruction or one delay cycle between them.

On engine 1 the CRC registers are unmapped (STATUS ERR) and a CRC instruction halts the engine with ERR = 0x8 (ILLEGAL); protocols that need a hardware CRC run on engine 0, or the host computes the CRC.

## External hardware

Whatever the loaded programs talk to: engine 0 on the uio pins (e.g. a UART adapter, an SPI or I2C device on a PMOD; I2C needs
pull-ups), engine 1 on uo[7:2] / ui[7:3] (fixed-direction lines only). The host link needs only the demo board's RP2350.
