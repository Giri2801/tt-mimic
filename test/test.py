# SPDX-FileCopyrightText: 2026 Giri and Varun
# SPDX-License-Identifier: Apache-2.0
"""cocotb tests of the Mimic chip top (tt_um_giri2801_mimic), RTL and gate level (allperiph docs/tt_chip.md):
SPI host link (register access, bursts, strobes, program load, FIFO streaming, aborted frames, back-to-back frames, SCK speeds),
then protocols on the pins: UART TX, SPI master against a pin-level slave, I2C master against a pin-level memory, and (two-engine
build) engine 1 on the split pads."""
import random

import cocotb
from cocotb.triggers import ClockCycles

from mimic_host import (Board, SpiHost, Mimic, REG, ST_ERR, MIMIC_ID, uart_rx, spi_slave, I2cMemory, i2c_w, i2c_r, until)

UART_TX = dict(prog="uart_tx", pinctrl=(1 << 4) | (1 << 12), shiftctrl=3, pin_out=1, pin_oe=1)
SPI_MASTER = dict(prog="spi_master", pinctrl=1 | (1 << 4) | (3 << 8) | (1 << 12) | (2 << 16),
                  shiftctrl=0xC | (8 << 8) | (8 << 16), pin_out=0x8, pin_oe=0xB)
I2C_MASTER = dict(prog="i2c_master", pinctrl=5 | (1 << 4) | (5 << 8) | (1 << 12) | (5 << 16) | (4 << 20),
                  shiftctrl=0, pin_out=0, pin_oe=0)


async def bring_up(dut, period_ns=100.0, phase_ns=7.0):
    b = Board(dut)
    await b.start()
    spi = SpiHost(b, period_ns, phase_ns)
    # build: the two-engine chip answers the shared block's ID2E at 0x100 ("M2E1"), the single-engine one reports it unmapped
    v, _ = await spi.read(0x100)
    two = (v[0] & 0xFFFFFFFF) == 0x4D324531
    await spi.status()                                    # clears the ERR of the probe on the single-engine build
    dut._log.info(f"build: {'two engines (G8)' if two else 'single engine'}")
    return b, spi, two


@cocotb.test()
async def test_reset_and_registers(dut):
    """Reset values, ID, single and burst register access, byte strobes, unmapped offsets, the STATUS byte."""
    b, spi, two = await bring_up(dut)
    m = Mimic(spi)
    assert await spi.status() == 0x00, "STATUS after reset"
    ident = await m.rd("ID")
    assert ident & ~(0xFF << 48) == MIMIC_ID, f"ID {ident:#x}"
    assert (ident >> 48) & 0xFF == (4 if two else 0), f"FEATURES {(ident >> 48) & 0xFF:#x}"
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
    await m.wr("MODE", 0x111)
    # write aborted after 3 data bytes: MODE unchanged, ERR reported
    await spi.xfer([0x80 | 0x40, REG["MODE"], 0x22, 0x02, 0x00, 0, 0, 0, 0, 0], nbits=8 * 5)
    assert await spi.status() & ST_ERR, "ERR after an aborted write"
    assert await m.rd("MODE") == 0x111, "aborted write must not land"
    # header aborted inside a byte
    await spi.xfer([0x80, REG["MODE"]], nbits=11)
    assert await spi.status() & ST_ERR
    assert await m.rd("MODE") == 0x111
    # status poll frames are clean
    for _ in range(3):
        assert not await spi.status() & ST_ERR
    # RX words: queue 4 via the echo program, abort a read 4 bits into the first word: that word is consumed
    await m.setup("echo", 0, 3, 0, 0, 0)
    await spi.write(REG["TXFIFO"], [10, 11, 12, 13], inc=False)
    await ClockCycles(dut.clk, 50)
    await spi.xfer([0x00, REG["RXFIFO"], 0] + [0] * 8, nbits=8 * 3 + 4)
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
    """Two-engine build only: UART TX on engine 1 (pad group 1: pin 0 = uo[2]) concurrently with UART TX on engine 0 (uio[0])."""
    b, spi, two = await bring_up(dut)
    if not two:
        dut._log.info("single-engine build: nothing to test")
        return
    m0, m1 = Mimic(spi, 0), Mimic(spi, 1)
    assert int(dut.uo_out.value) >> 2 == 0x3F, "released engine-1 output pads read high"
    await m0.setup(clkdiv=3, **UART_TX)
    await m1.setup(clkdiv=1, **UART_TX)                   # 16 clocks per bit
    a, z = b"engine0", b"one!"
    rx0 = cocotb.start_soon(uart_rx(dut, lambda: b.pad(0), 32, len(a)))
    rx1 = cocotb.start_soon(uart_rx(dut, lambda: b.uo(2), 16, len(z)))
    for i in range(max(len(a), len(z))):
        if i < len(a):
            await m0.push(a[i])
        if i < len(z):
            await m1.push(z[i])
    assert bytes(await rx0) == a
    assert bytes(await rx1) == z
    # engine 1 input pad: ui[3] -> pad 8 = engine 1 pin 0
    b.set_ui(0x08, 0x08)
    await ClockCycles(dut.clk, 4)
    assert (await m1.rd("PIN_IN")) & 1 == 1
    b.set_ui(0x08, 0)
    await ClockCycles(dut.clk, 4)
    assert (await m1.rd("PIN_IN")) & 1 == 0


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
