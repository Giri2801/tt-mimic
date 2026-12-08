# SPDX-FileCopyrightText: 2026 Giri and Varun
# SPDX-License-Identifier: Apache-2.0
"""cocotb tests of the Mimic chip top (tt_um_giri2801_mimic), RTL and gate level (allperiph docs/tt_chip.md):
SPI host link (register access, bursts, strobes, program load, FIFO streaming, aborted frames, back-to-back frames, SCK speeds),
then protocols on the pins: UART TX, SPI master against a pin-level slave, I2C master against a pin-level memory, and (two-engine
build) engine 1 on the split pads."""
import binascii
import os
import random

import cocotb
from cocotb.triggers import ClockCycles

from mimic_host import (Board, SpiHost, Mimic, REG, ST_ERR, MIMIC_ID, uart_rx, spi_slave, I2cMemory, i2c_w, i2c_r, until)

UART_TX = dict(prog="uart_tx", pinctrl=(1 << 4) | (1 << 12), shiftctrl=3, pin_out=1, pin_oe=1)
SPI_MASTER = dict(prog="spi_master", pinctrl=1 | (1 << 4) | (3 << 8) | (1 << 12) | (2 << 16),
                  shiftctrl=0xC | (8 << 8) | (8 << 16), pin_out=0x8, pin_oe=0xB)
I2C_MASTER = dict(prog="i2c_master", pinctrl=5 | (1 << 4) | (5 << 8) | (1 << 12) | (5 << 16) | (4 << 20),
                  shiftctrl=0, pin_out=0, pin_oe=0)


LINK_WIDTH = int(os.environ.get("MIMIC_LINK_WIDTH", "1"))     # 4: run every test over the 4-bit link (switched right after reset)


async def bring_up(dut, period_ns=100.0, phase_ns=7.0):
    b = Board(dut)
    await b.start()
    spi = SpiHost(b, period_ns, phase_ns)
    if LINK_WIDTH == 4:
        await spi.set_width(4)
    # build: the two-engine chip answers the shared block's ID2E at 0x100 ("M2E1"), the single-engine one reports it unmapped
    v, _ = await spi.read(0x100)
    two = (v[0] & 0xFFFFFFFF) == 0x4D324531
    await spi.status()                                    # clears the ERR of the probe on the single-engine build
    dut._log.info(f"build: {'two engines (G8)' if two else 'single engine'}, link {spi.width} bit(s)")
    return b, spi, two


@cocotb.test()
async def test_reset_and_registers(dut):
    """Reset values, ID, single and burst register access, byte strobes, unmapped offsets, the STATUS byte."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    assert await spi.status() == 0x00, "STATUS after reset"
    ident = await m.rd("ID")
    assert ident & ~(0xFF << 48) == MIMIC_ID, f"ID {ident:#x}"
    # FEATURES: bit 2 = two-engine build; bit 0 = CRC unit (build option TT_CRC, either value accepted); bit 3 = the CRC unit is shared
    # (TT_CRC = shared: two-engine build with the unit only); PIN_HOST (bit 1) is off
    feat = (ident >> 48) & 0xFF
    assert feat & 0xF6 == (4 if two else 0), f"FEATURES {feat:#x}"
    assert not feat & 8 or (two and feat & 1), f"FEATURES {feat:#x}: shared CRC without the unit or on one engine"
    dut._log.info(f"CRC unit: {'yes' if (ident >> 48) & 1 else 'no'}")
    exp = dict(CTRL=0, MODE=0, CLKDIV=0, PINCTRL=0, EXECCTRL=0x07FF_0000, SHIFTCTRL=3, IRQ_EN=0, IRQ_THRESH=0x100, FLAGS=0, ERR=0)
    for r, e in exp.items():
        assert await m.rd(r) == e, f"{r} after reset"
    assert ival_pins(dut) == (0, 0), "pins released after reset"
    # one INC burst over MODE .. SHIFTCTRL, read back in one burst (PINCTRL / EXECCTRL / SHIFTCTRL are masked)
    vals = [0x123, 0xBEEF, 0x7_3777_F7F7, 0xF1_07FF_07FF, 0x7F_7F0F]
    await spi.write(REG["MODE"], [0x5123, 0xBEEF, (1 << 64) - 1, (1 << 64) - 1, (1 << 64) - 1])
    back, st = await spi.read(REG["MODE"], 5)
    assert back == vals, f"burst read-back {[hex(x) for x in back]}"
    assert not st & ST_ERR
    # STB: only byte 0 of CLKDIV
    await spi.write(REG["CLKDIV"], [0x1234], strobe=0x01)
    assert await m.rd("CLKDIV") == 0xBE34
    # unmapped offset: read returns 0 and the next frame's STATUS shows ERR (once)
    v, _ = await spi.read(0x0F8)
    assert v == [0]
    assert await spi.status() & ST_ERR, "ERR after an unmapped read"
    assert not await spi.status() & ST_ERR, "ERR is cleared once reported"
    await spi.write(0x0F8, [1])
    assert await spi.status() & ST_ERR, "ERR after an unmapped write"
    # pins: PIN_OUT / PIN_OE drive uio while the engine is stopped
    await m.wr("PIN_OUT", 0xA5)
    await m.wr("PIN_OE", 0x0F)
    assert ival_pins(dut) == (0xA5 & 0x0F, 0x0F)
    b.drive(7, 0)
    await ClockCycles(dut.clk, 4)
    assert await m.rd("PIN_IN") == 0x75, "PIN_IN: driven pads + pull-ups + external driver on pad 7"
    b.drive(7, None)
    await m.wr("PIN_OE", 0)


def ival_pins(dut):
    return int(dut.uio_out.value) & int(dut.uio_oe.value), int(dut.uio_oe.value)


@cocotb.test()
async def test_program_memory(dut):
    """1 KB program image (both builds: engine 0's bank) in one burst, read-back, byte strobes (read-modify-write on the 2E macros),
    writes ignored and reads 0 while the engine runs."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    r = random.Random(5)
    slots = 64 if two else 128
    image = [r.getrandbits(64) for _ in range(slots)]
    await spi.write(REG["PROG"], image)
    back, st = await spi.read(REG["PROG"], slots)
    assert back == image, "program read-back"
    assert not st & ST_ERR
    # strobes inside one slot: bytes 1 and 6 only (on the 64x16 macros: half of two macros = read-modify-write)
    await spi.write(REG["PROG"] + 8 * 3, [0x1122334455667788], strobe=0x42)
    exp = (image[3] & ~0x00FF00000000FF00) | (0x1122334455667788 & 0x00FF00000000FF00)
    assert (await spi.read(REG["PROG"] + 8 * 3))[0][0] == exp, "strobed program write"
    # a running engine (the echo program waits in `pull`): writes ignored, reads 0
    await spi.write(REG["PROG"], [0x00207bb4, 0])
    await m.wr("CTRL", 3)
    assert await spi.status() & 1, "engine running"
    await spi.write(REG["PROG"] + 8 * 3, [0xDEAD])
    assert (await spi.read(REG["PROG"] + 8 * 3))[0][0] == 0, "PROG read while EN = 1 returns 0"
    await m.wr("CTRL", 0)
    assert (await spi.read(REG["PROG"] + 8 * 3))[0][0] == exp, "PROG write while EN = 1 was ignored"


@cocotb.test()
async def test_fifo_streaming(dut):
    """Echo program (pull; mov isr, osr; push): 16 words (2E: 8) in one TXFIFO frame (INC = 0), read back in frames that stop at
    word boundaries (nothing lost), then an underflow."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    await m.setup("echo", 0, 3, 0, 0, 0)
    r = random.Random(7)
    # capacity of the echo path: TX + RX FIFO + the word in the engine (single engine: 8 + 8 + 1; 2E pool: 4 + 4 + 1)
    nw, frames = (8, (3, 5)) if two else (16, (3, 5, 8))
    data = [r.getrandbits(64) for _ in range(nw)]
    st = await spi.write(REG["TXFIFO"], data, inc=False)
    assert not st & ST_ERR
    got = []
    for n in frames:
        w, st = await spi.read(REG["RXFIFO"], n, inc=False)
        got += w
    assert got == data, "echo data"
    assert await m.rd("ERR") == 0, "no error so far"
    w, _ = await spi.read(REG["RXFIFO"], 1, inc=False)
    assert w == [0]
    assert await m.rd("ERR") == 0x2, "ERR.RX_UNDERFLOW after reading an empty RX FIFO"
    await m.wr("ERR", 0x1F)


@cocotb.test()
async def test_aborts_and_back_to_back(dut):
    """Frames cut by CS_n inside the header / a write word / a read word; frames with the minimum gap; reads that stop at a word."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    per = 8 // spi.width                                   # SCK edges per byte
    await m.wr("MODE", 0x111)
    # write aborted after 3 data bytes: MODE unchanged, ERR reported
    await spi.xfer([0x80 | 0x40, REG["MODE"], 0x22, 0x02, 0x00, 0, 0, 0, 0, 0], nbits=per * 5)
    assert await spi.status() & ST_ERR, "ERR after an aborted write"
    assert await m.rd("MODE") == 0x111, "aborted write must not land"
    # header aborted inside a byte
    await spi.xfer([0x80, REG["MODE"]], nbits=per + (3 if per == 8 else 1))
    assert await spi.status() & ST_ERR
    assert await m.rd("MODE") == 0x111
    # status poll frames are clean
    for _ in range(3):
        assert not await spi.status() & ST_ERR
    # RX words: queue 4 via the echo program, abort a read 4 bits into the first word: that word is consumed
    await m.setup("echo", 0, 3, 0, 0, 0)
    await spi.write(REG["TXFIFO"], [10, 11, 12, 13], inc=False)
    await ClockCycles(dut.clk, 50)
    await spi.xfer([0x00, REG["RXFIFO"], 0] + [0] * 8, nbits=per * 3 + per // 2)
    assert await spi.status() & ST_ERR, "ERR after a read aborted inside a word"
    w, _ = await spi.read(REG["RXFIFO"], 3, inc=False)
    assert w == [11, 12, 13], f"after the aborted read {w}"
    # back-to-back frames, minimum CS_n high time (3 clocks)
    r = random.Random(9)
    spi.gap_ns = 3 * 20
    for _ in range(12):
        v = r.getrandbits(11)
        await m.wr("MODE", v)
        assert await m.rd("MODE") == v
    assert not await spi.status() & ST_ERR


@cocotb.test()
async def test_sck_speeds(dut):
    """Register write / read at SCK = clk / 4 (several phases), clk / 4.5 (drifting phase), clk / 5 and clk / 8."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    r = random.Random(11)
    for period, phase in ((80, 3), (80, 9), (80, 13), (80, 19), (90, 5), (100, 11), (160, 2)):
        spi.period, spi.phase = period, phase
        vals = [r.getrandbits(16) for _ in range(3)]
        await spi.write(REG["MODE"], [vals[0], vals[1]])
        await m.wr("IRQ_EN", vals[2] & 0xF)
        back, st = await spi.read(REG["MODE"], 2)
        assert back == [vals[0] & 0x7FF, vals[1]], f"SCK period {period} ns phase {phase}: {back}"
        assert await m.rd("IRQ_EN") == vals[2] & 0xF
        assert not st & ST_ERR


@cocotb.test()
async def test_uart_tx(dut):
    """UART TX program on engine 0, pin 0 = uio[0]: 8 engine cycles per bit at CLKDIV 3 (32 clocks per bit)."""
    b, spi, two = await bring_up(dut, period_ns=80.0, phase_ns=13.0)
    m = Mimic(spi)
    await m.setup(clkdiv=3, **UART_TX)
    msg = b"Mimic!"
    rx = cocotb.start_soon(uart_rx(dut, lambda: b.pad(0), 32, len(msg)))
    for c in msg:
        await m.push(c)
    got = await rx
    assert bytes(got) == msg, f"UART {bytes(got)}"
    assert await m.rd("ERR") == 0


@cocotb.test()
async def test_spi_master(dut):
    """SPI master program (SCK 0, MOSI 1, MISO 2, CS 3 on uio) against a pin-level mode-0 slave."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    await m.setup(clkdiv=0, **SPI_MASTER)
    out, back = [0x9F, 0x3C, 0xA5], [0x5A, 0xC3, 0x0F]
    got = []
    sl = cocotb.start_soon(spi_slave(b, back, got))
    await m.push(8 * len(out) - 1)                         # header: number of bits - 1
    for x in out:
        await m.push(x << 56)
    rx = [await m.pop() & 0xFF for _ in out]
    await sl
    assert got == out, f"slave saw {[hex(x) for x in got]}"
    assert rx == back, f"master read {[hex(x) for x in rx]}"


@cocotb.test()
async def test_i2c_master(dut):
    """I2C master program (SCL 4, SDA 5, open drain by OE, pull-ups on the board) against a 24C-style memory at 0x50."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    mem = I2cMemory(b)
    cocotb.start_soon(mem.run())
    await m.setup(clkdiv=3, **I2C_MASTER)
    data = [0xDE, 0xAD, 0x42]
    cmds = [i2c_w(0xA0, start=True), i2c_w(0x10)] + [i2c_w(x) for x in data[:-1]] + [i2c_w(data[-1], stop=True)]
    for c in cmds:
        await m.push(c)
    acks = [await m.pop() & 1 for _ in cmds]
    assert acks == [0] * len(cmds), f"write ACKs {acks}"
    assert list(mem.mem[0x10:0x13]) == data, "memory content"
    cmds = [i2c_w(0xA0, start=True), i2c_w(0x10), i2c_w(0xA1, start=True), i2c_r(False), i2c_r(False), i2c_r(True, stop=True)]
    for c in cmds:
        await m.push(c)
    res = [await m.pop() for _ in cmds]
    assert [x & 1 for x in res[:3]] == [0, 0, 0], "address / pointer / read address ACKs"
    assert [x & 0xFF for x in res[3:]] == data, f"read {[hex(x & 0xFF) for x in res[3:]]}"
    # a NACK: nobody at 0x58
    await m.push(i2c_w(0xB0, start=True, stop=True))
    assert await m.pop() & 1 == 1, "NACK from an absent device"


@cocotb.test()
async def test_engine1_split_pads(dut):
    """Two-engine build only: UART TX on engine 1 (pad group 1: pin 0 = uo[2]; over the 4-bit link pin 3 = uo[5]) concurrently with UART TX on
    engine 0 (uio[0]); an engine-1 input."""
    b, spi, two = await bring_up(dut)
    if not two:
        dut._log.info("single-engine build: nothing to test")
        return
    m0, m1 = Mimic(spi, 0), Mimic(spi, 1)
    # 1-bit link: engine 1 pin 0 = uo[2] / ui[3]; 4-bit link: ui[3..5] / uo[2..4] carry the link, engine 1 uses pin 3 = uo[5] / ui[6]
    p1 = 3 if spi.width == 4 else 0
    assert int(dut.uo_out.value) >> 5 == 0x7, "released engine-1 output pads read high"
    await m0.setup(clkdiv=3, **UART_TX)
    u1 = dict(UART_TX, pinctrl=p1 | (1 << 4) | (p1 << 8) | (1 << 12) | (p1 << 20), pin_out=1 << p1, pin_oe=1 << p1)
    await m1.setup(clkdiv=1, **u1)                        # 16 clocks per bit
    a, z = b"engine0", b"one!"
    rx0 = cocotb.start_soon(uart_rx(dut, lambda: b.pad(0), 32, len(a)))
    rx1 = cocotb.start_soon(uart_rx(dut, lambda: b.uo(2 + p1), 16, len(z)))
    for i in range(max(len(a), len(z))):
        if i < len(a):
            await m0.push(a[i])
        if i < len(z):
            await m1.push(z[i])
    assert bytes(await rx0) == a
    assert bytes(await rx1) == z
    # engine 1 input pad: ui[3 + p1] -> pad 8 + p1 = engine 1 pin p1
    b.set_ui(0x08 << p1, 0x08 << p1)
    await ClockCycles(dut.clk, 4)
    assert (await m1.rd("PIN_IN")) >> p1 & 1 == 1
    b.set_ui(0x08 << p1, 0)
    await ClockCycles(dut.clk, 4)
    assert (await m1.rd("PIN_IN")) >> p1 & 1 == 0
    if spi.width == 4:
        assert (await m1.rd("PIN_IN")) & 0x7 == 0, "4-bit link: engine 1 pins 0..2 read 0"


@cocotb.test()
async def test_irq(dut):
    """IRQ pin (uo[1]) and STATUS[7]: TX-level and PROG sources of each engine, enable / disable, flag clear."""
    b, spi, two = await bring_up(dut)
    engines = [Mimic(spi, 0)] + ([Mimic(spi, 1)] if two else [])
    assert b.uo(1) == 0, "IRQ low after reset"
    for m in engines:
        await m.wr("IRQ_EN", 1)                            # TX level <= TX_THRESH (0): the empty TX FIFO raises it
        await ClockCycles(dut.clk, 4)
        assert b.uo(1) == 1, f"engine {m.e}: TX-level IRQ"
        assert await spi.status() & 0x80, "STATUS[7] follows the IRQ pin"
        await m.wr("IRQ_EN", 0)
        await ClockCycles(dut.clk, 4)
        assert b.uo(1) == 0, f"engine {m.e}: IRQ disabled"
        await m.wr("IRQ_EN", 4)                            # PROG: FLAGS[3:0]
        await m.wr("FLAGS_SET", 0x02)
        await ClockCycles(dut.clk, 4)
        assert b.uo(1) == 1, f"engine {m.e}: PROG IRQ from FLAGS_SET"
        await m.wr("FLAGS", 0x02)                          # W1C
        await ClockCycles(dut.clk, 4)
        assert b.uo(1) == 0, f"engine {m.e}: PROG IRQ cleared"
        await m.wr("IRQ_EN", 0)


@cocotb.test()
async def test_link_width(dut):
    """Switchable link: 1 -> 4 bits (LINK at 0x3F8, applied at CS_n rise), width in byte 0 / on MISO while idle / in LINK, register bursts,
    program image, FIFO streaming, aborts and minimum-gap frames at SCK = clk / 4 in the 4-bit mode, back to 1 bit by LINK = 0 and by a
    frame without SCK edges, an aborted LINK write."""
    b, spi, two = await bring_up(dut, period_ns=80.0, phase_ns=9.0)
    m = Mimic(spi)
    if spi.width == 4:                                     # MIMIC_LINK_WIDTH=4 run: start from 1 bit here
        await spi.recover()
    assert (await spi.xfer([0, 0]))[0] == 0x00, "1-bit link: byte 0 = 0x00"
    assert b.uo(0) == 0, "1-bit link: MISO low while CS_n is high"
    assert (await spi.read(SpiHost.LINK))[0] == [0]
    # an aborted LINK write changes nothing
    await spi.xfer([0x83, 0xF8, 1, 0, 0, 0, 0, 0, 0, 0], nbits=8 * 6)
    assert (await spi.xfer([0, 0]))[0] == 0x00, "still 1 bit after an aborted LINK write"
    await spi.set_width(4)
    assert (await spi.xfer([0, 0]))[0] == 0xF0, "4-bit link: byte 0 = 0xF0"
    assert b.uo(0) == 1, "4-bit link: dout[0] high while CS_n is high"
    assert (await spi.read(SpiHost.LINK))[0] == [1]
    assert (await m.rd("ID")) & 0xFFFF_FFFF == 0x4D49_4D43
    # register burst
    r = random.Random(13)
    vals = [r.getrandbits(11), r.getrandbits(16)]
    await spi.write(REG["MODE"], vals)
    assert (await spi.read(REG["MODE"], 2))[0] == vals
    await spi.write(REG["CLKDIV"], [0x1234], strobe=0x01)
    assert await m.rd("CLKDIV") == (vals[1] & 0xFF00) | 0x34
    # program image + read-back
    slots = 64 if two else 128
    image = [r.getrandbits(64) for _ in range(slots)]
    await spi.write(REG["PROG"], image)
    back, st = await spi.read(REG["PROG"], slots)
    assert back == image, "program read-back over the 4-bit link"
    # FIFO streaming (echo), frames ending at word boundaries
    await m.setup("echo", 0, 3, 0, 0, 0)
    nw = 8 if two else 16
    data = [r.getrandbits(64) for _ in range(nw)]
    await spi.write(REG["TXFIFO"], data, inc=False)
    got = []
    for n in ((3, 5) if two else (3, 5, 8)):
        got += (await spi.read(REG["RXFIFO"], n, inc=False))[0]
    assert got == data, "echo over the 4-bit link"
    assert await m.rd("ERR") == 0
    # abort inside a write word (2 edges per byte)
    await m.wr("MODE", 0x111)
    await spi.xfer([0xC0, REG["MODE"], 0x22, 0x02, 0, 0, 0, 0, 0, 0], nbits=2 * 5 + 1)
    assert await spi.status() & ST_ERR
    assert await m.rd("MODE") == 0x111
    assert (await spi.xfer([0, 0]))[0] == 0xF0, "an aborted frame keeps the width"
    # minimum gaps, several phases at clk / 4
    spi.gap_ns = 3 * 20
    for ph in (3, 9, 13, 19):
        spi.phase = ph
        v = r.getrandbits(11)
        await m.wr("MODE", v)
        assert await m.rd("MODE") == v
    assert not await spi.status() & ST_ERR
    # back to 1 bit by LINK = 0
    await spi.set_width(1)
    assert (await spi.xfer([0, 0]))[0] == 0x00
    assert (await spi.read(SpiHost.LINK))[0] == [0]
    assert (await m.rd("ID")) & 0xFFFF_FFFF == 0x4D49_4D43
    # 4 bits again, then the host-side recovery: a frame without SCK edges
    await spi.set_width(4)
    assert (await spi.read(SpiHost.LINK))[0] == [1]
    await spi.recover()
    assert (await spi.xfer([0, 0]))[0] == 0x00, "recovered to 1 bit"
    assert (await m.rd("ID")) & 0xFFFF_FFFF == 0x4D49_4D43


@cocotb.test()
async def test_crc_unit(dut):
    """CRC unit (build option TT_CRC, ID FEATURES bit 0; skipped without it): register reset values; CRC-32 of 64-bit words fed as nibbles
    (`out null, 4 crc`) against binascii.crc32; CRC_VALUE. A unit per engine: every engine at once, then byte feeds (`out null, 8 crc`):
    the 8-stage unit returns the CRC, the 4-stage unit (TT_CRC_STAGES = 4) halts the engine with ERR.ILLEGAL; never a wrong CRC.
    One shared unit (TT_CRC = shared, FEATURES bit 3): CRC_OWNER (0x148) resets to 0; for each owner in turn the owner computes CRCs, both
    engine windows show the same CRC_VALUE, the other engine's first CRC instruction is ILLEGAL and its RESTART leaves the unit alone, and
    byte feeds work (8 stages). A unit in one engine only (TT_CRC = e0 / e1): the CRC tests run on that engine; the other engine's CRC
    registers are unmapped and its first CRC instruction is ILLEGAL."""
    b, spi, two = await bring_up(dut)
    engines = [Mimic(spi, e) for e in ((0, 1) if two else (0,))]
    ids = {m.e: await m.rd("ID") for m in engines}
    crc_eng = [m for m in engines if ids[m.e] >> 48 & 1]
    if not crc_eng:
        dut._log.info("built without the CRC unit: nothing to test")
        return
    shared = bool(ids[crc_eng[0].e] >> 51 & 1)
    rnd = random.Random(0x4C11DB7)
    crc = lambda w: binascii.crc32(w.to_bytes(8, "little"))
    pair = lambda c: c << 32 | c                          # mov isr, crc: the 32-bit result in both halves
    for m in crc_eng:
        exp = dict(CRC_CFG=0x11F, CRC_POLY=0x04C1_1DB7, CRC_INIT=0xFFFF_FFFF, CRC_XOROUT=0xFFFF_FFFF, CRC_RAW=0xFFFF_FFFF)
        for r, e in exp.items():
            assert await m.rd(r) == e, f"engine {m.e}: {r} after reset"
    setup = dict(pinctrl=0, shiftctrl=3, pin_out=0, pin_oe=0, clkdiv=0)
    for m in engines:
        if m in crc_eng:
            continue
        assert await m.rd("CRC_CFG") == 0
        assert await spi.status() & ST_ERR, f"engine {m.e} has no CRC unit: CRC_CFG must be unmapped"
        assert not await spi.status() & ST_ERR
        await m.setup("crc_nibble", **setup)
        await m.push(rnd.getrandbits(64))
        await ClockCycles(dut.clk, 100)
        assert await m.rd("ERR") == 0x8, f"engine {m.e} has no CRC unit: `crc init` must be ILLEGAL"
        assert not (await spi.status()) & (1 << 3 * m.e), f"engine {m.e} still enabled after ILLEGAL"
        await m.wr("CTRL", 0xC)
        dut._log.info(f"engine {m.e}: no CRC unit (registers unmapped, CRC instructions ILLEGAL)")
    if shared:
        assert two, "FEATURES says the CRC is shared on a single-engine build"
        for m in engines:
            assert (await m.rd("ID")) >> 51 & 1, f"engine {m.e}: FEATURES bit 3 (shared CRC)"
        assert (await spi.read(0x148))[0][0] == 0, "CRC_OWNER after reset"
        for owner in (0, 1):
            m, other = engines[owner], engines[1 - owner]
            await other.wr("CTRL", 0xC)                   # stop the old owner before moving the unit
            await spi.write(0x148, [owner])
            assert (await spi.read(0x148))[0][0] == owner, "CRC_OWNER read-back"
            await m.setup("crc_nibble", **setup)
            ws = [0x3938373635343332, 0, (1 << 64) - 1] + [rnd.getrandbits(64) for _ in range(3)]
            for w in ws:
                await m.push(w)
                got = await m.pop()
                assert got == pair(crc(w)), f"owner {owner}: CRC-32 of {w:#018x} = {got:#x}, expected {pair(crc(w)):#x}"
            for v in engines:                             # one unit, seen through both engine windows
                assert await v.rd("CRC_VALUE") == crc(ws[-1]), f"owner {owner}: CRC_VALUE through engine {v.e}'s window"
            assert await m.rd("ERR") == 0, f"owner {owner}: ERR after the nibble feeds"
            # the other engine: RESTART does not touch the unit, its first CRC instruction (`crc init`) is ILLEGAL
            await other.setup("crc_nibble", **setup)
            assert await m.rd("CRC_VALUE") == crc(ws[-1]), f"owner {owner}: the other engine's RESTART changed the CRC"
            await other.push(rnd.getrandbits(64))
            await ClockCycles(dut.clk, 100)
            assert await other.rd("ERR") == 0x8, f"owner {owner}: engine {other.e}'s CRC instruction is not ILLEGAL"
            assert not (await spi.status()) & (1 << 3 * other.e), f"owner {owner}: engine {other.e} still enabled after ILLEGAL"
            assert await m.rd("CRC_VALUE") == crc(ws[-1]), f"owner {owner}: the other engine's CRC instruction changed the CRC"
            # byte feeds (8 stages)
            await m.setup("crc_byte", **setup)
            w = rnd.getrandbits(64)
            await m.push(w)
            got = await m.pop()
            assert got == pair(crc(w)), f"owner {owner}: byte feeds: {got:#x}, expected {pair(crc(w)):#x}"
            assert await m.rd("ERR") == 0
        await engines[1].wr("CTRL", 0xC)
        await spi.write(0x148, [0])
        dut._log.info("CRC unit: one shared unit, CRC_OWNER works both ways, 8 stages")
        return
    for m in crc_eng:
        await m.setup("crc_nibble", **setup)
    words = {m.e: [0x3938373635343332, 0, (1 << 64) - 1] + [rnd.getrandbits(64) for _ in range(3)] for m in crc_eng}
    for i in range(6):
        for m in crc_eng:
            await m.push(words[m.e][i])
        for m in crc_eng:
            w = words[m.e][i]
            got = await m.pop()
            assert got == pair(crc(w)), f"engine {m.e}: CRC-32 of {w:#018x} = {got:#x}, expected {pair(crc(w)):#x}"
    for m in crc_eng:
        assert await m.rd("CRC_VALUE") == crc(words[m.e][-1])
        assert await m.rd("ERR") == 0, f"engine {m.e}: ERR after the nibble feeds"
    # byte feeds
    m = crc_eng[0]
    await m.setup("crc_byte", **setup)
    w = rnd.getrandbits(64)
    await m.push(w)
    await ClockCycles(dut.clk, 200)
    st = await spi.status()
    if st & (4 << 3 * m.e):                               # RX_AVAIL: an 8-stage unit
        got = await m.rd("RXFIFO")
        assert got == pair(crc(w)), f"byte feeds: {got:#x}, expected {pair(crc(w)):#x}"
        assert await m.rd("ERR") == 0
        dut._log.info("CRC unit: 8 stages (byte feeds)")
    else:                                                 # a 4-stage unit: the first `out null, 8 crc` is ILLEGAL
        assert await m.rd("ERR") == 0x8, "byte feeds: neither a CRC nor ERR.ILLEGAL"
        assert not st & (1 << 3 * m.e), f"engine {m.e} halted (EN = 0)"
        dut._log.info("CRC unit: 4 stages (byte feeds are ILLEGAL)")
