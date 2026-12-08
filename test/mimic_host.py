# SPDX-FileCopyrightText: 2026 Giri and Varun
# SPDX-License-Identifier: Apache-2.0
"""Host side of the Mimic chip for the cocotb tests: an SPI master on ui[0..2] / uo[0] that speaks the frame format of
allperiph docs/tt_chip.md section 3, the register map (docs/isa.md section 6), program loading, and pin-level device models
(UART receiver, SPI slave, I2C memory slave). Runs on cocotb 1.6 and 2.x."""
import random
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge, Timer

COCOTB2 = int(cocotb.__version__.split(".")[0]) >= 2
PROGS = Path(__file__).parent / "progs"
CLK_NS = 20                                   # 50 MHz

REG = dict(ID=0x000, CTRL=0x008, MODE=0x010, CLKDIV=0x018, PINCTRL=0x020, EXECCTRL=0x028, SHIFTCTRL=0x030, STATUS=0x038,
           TXFIFO=0x040, RXFIFO=0x048, IRQ_STATUS=0x050, IRQ_EN=0x058, IRQ_THRESH=0x060, FLAGS=0x068, FLAGS_SET=0x070,
           ERR=0x078, PIN_OUT=0x080, PIN_OE=0x088, PIN_IN=0x090, PROG=0x400,
           CRC_CFG=0x0A0, CRC_POLY=0x0A8, CRC_INIT=0x0B0, CRC_XOROUT=0x0B8, CRC_VALUE=0x0C0, CRC_CTRL=0x0C8, CRC_RAW=0x0D0)   # CRC: TT_CRC builds (shared unit: CRC_OWNER at 0x148 in the shared block)
ST_IRQ, ST_ERR = 0x80, 0x40                    # STATUS byte (docs/tt_chip.md 3.2); engine e: EN 1 << 3e, TX_FULL 2 << 3e, RX_AVAIL 4 << 3e
MIMIC_ID = 0x0000_0100_4D49_4D43


def make_clock(sig, period_ns):
    return Clock(sig, period_ns, unit="ns") if COCOTB2 else Clock(sig, period_ns, units="ns")


def timer(ns):
    return Timer(ns, unit="ns") if COCOTB2 else Timer(ns, units="ns")


def ival(sig):
    return int(sig.value)


class Board:
    """The pins around the chip: ui_in (SPI host bits 0..2 + engine 1 inputs 3..7), external drivers on the uio pads."""

    def __init__(self, dut):
        self.dut = dut
        self.ui = 0b100                       # CS_n high, SCK low
        self.ext_val = 0xFF
        self.ext_oe = 0x00

    async def start(self):
        d = self.dut
        cocotb.start_soon(make_clock(d.clk, CLK_NS).start())
        d.ena.value = 1
        d.ui_in.value = self.ui
        d.ext_val.value = self.ext_val
        d.ext_oe.value = self.ext_oe
        d.rst_n.value = 0
        await ClockCycles(d.clk, 10)
        d.rst_n.value = 1
        await ClockCycles(d.clk, 5)

    def set_ui(self, mask, val):
        self.ui = (self.ui & ~mask) | (val & mask)
        self.dut.ui_in.value = self.ui

    def drive(self, pad, v):
        """External driver on uio pad `pad`: v = 0 / 1 drives (0 also pulls an open-drain line low), None releases it."""
        if v is None:
            self.ext_oe &= ~(1 << pad)
        else:
            self.ext_oe |= 1 << pad
            self.ext_val = (self.ext_val & ~(1 << pad)) | ((v & 1) << pad)
        self.dut.ext_val.value = self.ext_val
        self.dut.ext_oe.value = self.ext_oe

    def pad(self, i):
        """Resolved level of uio pad i (what the chip and the devices see)."""
        return (ival(self.dut.uio_in) >> i) & 1

    def uo(self, i):
        return (ival(self.dut.uo_out) >> i) & 1


class SpiHost:
    """SPI master, mode 0, MSB first, 1 or 4 data bits per SCK edge (docs/tt_chip.md 3.4: D0 = ui[1] / uo[0], D1..D3 = ui[3..5] /
    uo[2..4] in the 4-bit mode). period_ns >= 4 clk (80 ns at 50 MHz); phase_ns = offset of the first edge from a clock edge."""

    LINK = 0x3F8

    def __init__(self, board, period_ns=100.0, phase_ns=7.0):
        self.b = board
        self.period = period_ns
        self.phase = phase_ns
        self.gap_ns = 3 * CLK_NS              # CS_n high time between frames
        self.width = 1                        # the chip's link width as this host believes it

    async def xfer(self, tx, nbits=None):
        """One frame (CS_n low ... high). Returns the bytes received. nbits = SCK edges to clock (default all bytes); fewer: CS_n
        rises after that many edges (abort)."""
        b, h, w = self.b, self.period / 2, self.width
        per = 8 // w                          # edges per byte
        nbits = per * len(tx) if nbits is None else nbits
        await RisingEdge(b.dut.clk)
        await timer(self.phase)
        b.set_ui(0b100, 0)                    # CS_n low
        await timer(h)
        rx = []
        cur = 0
        for i in range(nbits):
            if w == 1:
                b.set_ui(0b010, ((tx[i // 8] >> (7 - i % 8)) & 1) << 1)      # MOSI (SCK is low)
            else:
                nib = (tx[i // 2] >> (4 if i % 2 == 0 else 0)) & 0xF            # high nibble first
                b.set_ui(0b111010, ((nib & 1) << 1) | ((nib >> 1) << 3))
            await timer(h)
            if w == 1:
                cur = (cur << 1) | b.uo(0)                                     # sample at the rising edge
            else:
                cur = (cur << 4) | b.uo(0) | (b.uo(2) << 1) | (b.uo(3) << 2) | (b.uo(4) << 3)
            b.set_ui(0b001, 1)                # SCK high
            await timer(h)
            b.set_ui(0b001, 0)                # SCK low
            if i % per == per - 1:
                rx.append(cur)
                cur = 0
        await timer(h)
        b.set_ui(0b110 if w == 1 else 0b111110, 0b100)                         # CS_n high, data low
        await timer(self.gap_ns)
        return rx

    async def set_width(self, width):
        """Write LINK (window 0x3F8): the new width applies from the next frame."""
        await self.write(self.LINK, [1 if width == 4 else 0])
        self.width = width

    async def recover(self):
        """A frame without SCK edges: the chip returns to the 1-bit link whatever it was."""
        b = self.b
        await RisingEdge(b.dut.clk)
        b.set_ui(0b100, 0)
        await timer(4 * CLK_NS)
        b.set_ui(0b100, 0b100)
        await timer(self.gap_ns)
        self.width = 1

    # ---- register access (docs/tt_chip.md 3.2)
    async def write(self, addr, words, inc=True, strobe=None):
        """Write 64-bit words from addr. Returns the STATUS byte of the frame (byte 1)."""
        cmd = 0x80 | (0x40 if inc else 0) | (0x20 if strobe is not None else 0) | ((addr >> 8) & 0xF)
        tx = [cmd, addr & 0xFF] + ([strobe] if strobe is not None else [])
        for w in words:
            tx += list(int(w).to_bytes(8, "little"))
        return (await self.xfer(tx))[1]

    async def read(self, addr, n=1, inc=True):
        """Read n 64-bit words. Returns (words, STATUS byte)."""
        cmd = (0x40 if inc else 0) | ((addr >> 8) & 0xF)
        rx = await self.xfer([cmd, addr & 0xFF, 0] + [0] * (8 * n))
        return [int.from_bytes(bytes(rx[3 + 8 * k: 11 + 8 * k]), "little") for k in range(n)], rx[1]

    async def status(self):
        """2-byte status poll frame."""
        return (await self.xfer([0, 0]))[1]


def load_prog(name):
    words = [int(l, 16) for l in (PROGS / f"{name}.hex").read_text().split()]
    cfg = [int(l, 16) for l in (PROGS / f"{name}.cfg.hex").read_text().split()]
    return words, cfg


class Mimic:
    """One engine of the chip: engine 0 at 0x000 (program 0x400), engine 1 at 0x800 (program 0xC00)."""

    def __init__(self, spi, engine=0):
        self.spi = spi
        self.base = 0x800 * engine
        self.e = engine

    async def wr(self, reg, v, strobe=None):
        return await self.spi.write(self.base + REG[reg], [v], strobe=strobe)

    async def rd(self, reg):
        return (await self.spi.read(self.base + REG[reg]))[0][0]

    async def load(self, name, verify=False):
        """Write the used part of a program image (its last non-zero slot and one more: the fetch reads one word ahead)."""
        words, cfg = load_prog(name)
        last = max([i for i, w in enumerate(words) if w] + [0])
        slots = min(len(words) // 2, last // 2 + 2)
        image = [words[2 * k] | (words[2 * k + 1] << 32) for k in range(slots)]
        await self.spi.write(self.base + REG["PROG"], image)
        if verify:
            back, _ = await self.spi.read(self.base + REG["PROG"], slots)
            assert back == image, f"program {name} read-back mismatch"
        return cfg

    async def setup(self, prog, pinctrl, shiftctrl, pin_out, pin_oe, clkdiv, enable=True):
        await self.wr("CTRL", 0xC)                       # stop, flush
        await self.wr("FLAGS", 0xFF)
        await self.wr("ERR", 0x1F)
        await self.wr("PIN_OUT", pin_out)
        await self.wr("PIN_OE", pin_oe)
        cfg = await self.load(prog)
        await self.wr("PINCTRL", pinctrl | cfg[1])
        await self.wr("EXECCTRL", cfg[0])
        await self.wr("SHIFTCTRL", shiftctrl)
        await self.wr("CLKDIV", clkdiv)
        await self.wr("MODE", cfg[2])
        if enable:
            await self.wr("CTRL", 2)                     # restart
            await self.wr("CTRL", 1)                     # enable

    async def push(self, v):
        while (await self.spi.status()) & (2 << 3 * self.e):         # TX_FULL
            pass
        await self.wr("TXFIFO", v)

    async def pop(self, max_polls=2000):
        for _ in range(max_polls):
            if (await self.spi.status()) & (4 << 3 * self.e):        # RX_AVAIL
                return await self.rd("RXFIFO")
        raise AssertionError(f"engine {self.e}: RX FIFO stayed empty")


# ---------------------------------------------------------------- device models (pin level, sampled every clock)

async def until(dut, cond, max_clks=200000):
    for _ in range(max_clks):
        if cond():
            return
        await RisingEdge(dut.clk)
    raise AssertionError("timeout waiting for a pin condition")


async def uart_rx(dut, get, bit_clks, n):
    """Receive n 8N1 bytes (LSB first) from the line get()."""
    out = []
    for _ in range(n):
        await until(dut, lambda: get() == 0)
        await ClockCycles(dut.clk, bit_clks // 2)
        assert get() == 0, "UART start bit glitch"
        v = 0
        for i in range(8):
            await ClockCycles(dut.clk, bit_clks)
            v |= get() << i
        await ClockCycles(dut.clk, bit_clks)
        assert get() == 1, "UART stop bit low"
        out.append(v)
    return out


async def spi_slave(board, miso_bytes, got, sck=0, mosi=1, miso=2, cs=3):
    """Mode-0 SPI slave on uio pads: records MOSI bytes in `got`, shifts miso_bytes out (MSB first) while CS is low."""
    dut = board.dut
    bits = [(x >> (7 - i)) & 1 for x in miso_bytes for i in range(8)]
    await until(dut, lambda: board.pad(cs) == 0)
    k = 0
    board.drive(miso, bits[0] if bits else 0)
    prev, cur, nb = board.pad(sck), 0, 0
    while board.pad(cs) == 0:
        s = board.pad(sck)
        if s and not prev:
            cur = (cur << 1) | board.pad(mosi)
            nb += 1
            if nb % 8 == 0:
                got.append(cur & 0xFF)
        if prev and not s:
            k += 1
            board.drive(miso, bits[k] if k < len(bits) else 0)
        prev = s
        await RisingEdge(dut.clk)
    board.drive(miso, None)


class I2cMemory:
    """24C-style I2C slave (7-bit address) on uio pads scl / sda: write = register pointer then data, read from the pointer."""

    def __init__(self, board, addr7=0x50, scl=4, sda=5, size=256):
        self.b, self.addr7, self.scl, self.sda = board, addr7, scl, sda
        self.mem = bytearray(size)
        self.ptr = 0
        self.log = []

    def _scl(self):
        return self.b.pad(self.scl)

    def _sda(self):
        return self.b.pad(self.sda)

    async def _clk(self):
        await RisingEdge(self.b.dut.clk)

    async def _wait_scl(self, level):
        """Wait for SCL to reach level; returns 'start' / 'stop' if SDA moves while SCL is high, else None."""
        while self._scl() != level:
            s0 = self._sda()
            await self._clk()
            if self._scl() == 1 and level == 0 and s0 != self._sda():
                return "start" if s0 == 1 else "stop"
        return None

    async def _rx_byte(self):
        v = 0
        for _ in range(8):
            ev = await self._wait_scl(1)
            if ev:
                return ev
            v = (v << 1) | self._sda()
            ev = await self._wait_scl(0)
            if ev:
                return ev
        return v

    async def _ack(self, ack=True):
        if ack:
            self.b.drive(self.sda, 0)
        await self._wait_scl(1)
        await self._wait_scl(0)
        self.b.drive(self.sda, None)

    async def _tx_byte(self, v):
        for i in range(8):
            self.b.drive(self.sda, None if (v >> (7 - i)) & 1 else 0)
            await self._wait_scl(1)
            await self._wait_scl(0)
        self.b.drive(self.sda, None)
        await self._wait_scl(1)
        nack = self._sda()
        await self._wait_scl(0)
        return nack

    async def run(self):
        pending = None
        while True:
            if pending != "start":
                # wait for START: SDA falls while SCL is high
                while True:
                    s0 = self._sda()
                    await self._clk()
                    if self._scl() == 1 and s0 == 1 and self._sda() == 0:
                        break
            pending = None
            await self._wait_scl(0)
            a = await self._rx_byte()
            if isinstance(a, str):
                pending = a
                continue
            if a >> 1 != self.addr7:
                continue
            await self._ack()
            if a & 1:                                         # read
                while True:
                    v = self.mem[self.ptr % len(self.mem)]
                    self.ptr += 1
                    self.log.append(("rd", v))
                    if await self._tx_byte(v):
                        break                                 # master NACK: last byte
            else:
                first = True
                while True:
                    v = await self._rx_byte()
                    if isinstance(v, str):
                        pending = v
                        break
                    if first:
                        self.ptr = v
                        first = False
                    else:
                        self.mem[self.ptr % len(self.mem)] = v
                        self.log.append(("wr", self.ptr, v))
                        self.ptr += 1
                    await self._ack()


def i2c_w(b, start=False, stop=False):
    """i2c_master TX entry: write one byte (allperiph docs/protocols.md)."""
    return (start << 63) | (stop << 62) | (b << 53)


def i2c_r(nack, start=False, stop=False):
    """i2c_master TX entry: read one byte, ACK or NACK it."""
    return (start << 63) | (stop << 62) | (1 << 61) | (nack << 60)


def rnd64(r):
    return r.getrandbits(64)


__all__ = ["Board", "SpiHost", "Mimic", "REG", "ST_IRQ", "ST_ERR", "MIMIC_ID", "uart_rx", "spi_slave", "I2cMemory", "i2c_w", "i2c_r",
           "load_prog", "ClockCycles", "rnd64", "random", "until", "timer"]
