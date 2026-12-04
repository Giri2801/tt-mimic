`default_nettype none
`timescale 1ns / 1ps

/* Testbench of the Mimic chip top (tt_um_giri2801_mimic) for the cocotb tests in test.py (RTL and gate level).
   Pads: a uio pad reads the chip's driver when its OE is set, else the pull-up (1); an external open-drain driver of the test
   (ext_oe[i] = 1, ext_val[i] = 0) pulls it low (wired AND: I2C), or a push-pull device drives ext_val onto a released pad.
*/
module tb ();

  // Dump the top-level signals to a FST file (the whole design makes gate-level runs slow). View with gtkwave or surfer.
  initial begin
    $dumpfile("tb.fst");
    $dumpvars(1, tb);
    #1;
  end

  reg clk;
  reg rst_n;
  reg ena;
  reg [7:0] ui_in;
  reg [7:0] ext_val;
  reg [7:0] ext_oe;
  wire [7:0] uio_in;
  wire [7:0] uo_out;
  wire [7:0] uio_out;
  wire [7:0] uio_oe;

  assign uio_in = ((uio_oe & uio_out) | ~uio_oe) & (~ext_oe | ext_val);

  tt_um_giri2801_mimic user_project (
      .ui_in  (ui_in),    // Dedicated inputs
      .uo_out (uo_out),   // Dedicated outputs
      .uio_in (uio_in),   // IOs: Input path
      .uio_out(uio_out),  // IOs: Output path
      .uio_oe (uio_oe),   // IOs: Enable path (active high: 0=input, 1=output)
      .ena    (ena),      // enable - goes high when design is selected
      .clk    (clk),      // clock
      .rst_n  (rst_n)     // not reset
  );

endmodule
