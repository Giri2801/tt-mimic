<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

Mimic is a programmable bit engine in the style of the RP2040 PIO: a small variable-length instruction set
(JMP, WAIT, IN, OUT, PUSH, PULL, MOV, IRQ, SET plus a CRC unit) runs from on-chip SRAM and drives the pins with
cycle-exact timing, so new protocols are added by loading a new program, after fabrication. A host (the RP2350 on the
demo board) loads programs, starts the engine and moves data through FIFOs over a 4-pin SPI link with an IRQ line.

The pinout and this text are preliminary while the chip design is being integrated (this repository currently builds the
template example).

## How to test

Program the engine from the RP2350 over the SPI host link (ui[0] SCK, ui[1] MOSI, ui[2] CS_n, uo[0] MISO):
load a protocol program (UART, SPI, I2C ...), configure the pins and start the engine, then exchange data
through the TX / RX FIFOs. Example programs and the assembler come with the project repository.

## External hardware

Whatever the loaded protocol talks to, on the uio pins (e.g. an I2C or SPI device on a PMOD; pull-ups for I2C).
