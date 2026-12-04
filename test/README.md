# Testbench of the Mimic chip

cocotb tests of `tt_um_giri2801_mimic` (allperiph `docs/tt_chip.md` section 8): `test.py` (11 tests), `mimic_host.py` (SPI master for the
host link, register map, program loading, pin-level UART / SPI / I2C device models), `tb.v` (pads with pull-ups and external open-drain
drivers), `progs/` (Mimic programs: source and assembled image), `sram_models/` (the IHP SRAM behavioural models from the PDK, used with
`-DFUNCTIONAL` in RTL and gate-level runs).

| Test | What |
|---|---|
| `test_reset_and_registers` | reset values, ID, single / burst register access, byte strobes, unmapped offsets (STATUS ERR), PIN_OUT / PIN_OE / PIN_IN |
| `test_program_memory` | program image in one burst and read-back, strobed writes (read-modify-write on the two-engine macros), writes ignored / reads 0 while running |
| `test_fifo_streaming` | echo program, TX words in one frame, RX read in frames that stop at word boundaries, underflow |
| `test_aborts_and_back_to_back` | CS_n inside the header / a write word / a read word, minimum CS_n gap, status polls |
| `test_sck_speeds` | SCK = clk / 4 at four phases, clk / 4.5, clk / 5, clk / 8 |
| `test_uart_tx` | UART TX program on uio[0], waveform decoded |
| `test_spi_master` | SPI master program against a mode-0 slave model |
| `test_i2c_master` | I2C master program against a 24C-style memory model (write, repeated-START read, NACK) |
| `test_engine1_split_pads` | two-engine build: UART TX on both engines at once (engine 1 on uo[2]), engine 1 input on ui[3] |
| `test_irq` | IRQ pin and STATUS[7] from the TX-level and PROG sources of each engine |
| `test_link_width` | host link 1 -> 4 bits and back (LINK, frame without SCK edges), aborted LINK write, bursts, program image, streaming, aborts, minimum gaps at clk / 4 |

`MIMIC_LINK_WIDTH=4 make -B` runs every test over the 4-bit link (switched right after reset).

The tests run on cocotb 2.x (CI, `requirements.txt`) and 1.6 (`make MODULE=test` there).

## How to run

RTL simulation:

```sh
make -B
```

Gate-level simulation: harden the project (`./tt/tt_tool.py --harden`), copy `../runs/wokwi/final/nl/tt_um_giri2801_mimic.nl.v` to
`gate_level_netlist.v` and, with `PDK_ROOT` set (the IHP cell models come from the PDK):

```sh
make -B GATES=yes
```

## How to view the waveform file

`tb.fst` holds the top-level signals; `gtkwave tb.fst tb.gtkw` or `surfer tb.fst`.
