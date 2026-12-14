# `pod` host tooling

Host-side library, CLI, and MCP server for driving an Annealage Pod (RP2350)
over Wi-Fi: discover pods, run code, mount directories, and flash / reset / read
a DUT through the pod's on-pod debug stack. It is the network-native sibling of
`mpy-dev`, and the agent-facing frontend for the hardware iteration loop.

## Install

From the repository root, install the CLI and MCP server into an isolated tool environment:

```bash
uv tool install .
```

This installs the `pod` and `pod-mcp` commands. The package source is included from `src/host`, so there is no need to change directory or initialise the firmware submodule. Install requires Python 3.10+, `uv`, network access and `git`; it does not compile firmware. Ensure uv's tool binary directory is on `PATH` so your MCP client can launch `pod-mcp`.

Configure the MCP server in the client you use. Each command starts the local `pod-mcp` stdio server:

Claude Code (user scope is available across projects; project scope stores the server in the repository's `.mcp.json`):

```bash
claude mcp add --scope user pod -- pod-mcp
claude mcp add --scope project pod -- pod-mcp
```

Codex (`codex mcp add` writes to user config `~/.codex/config.toml`; project scope is `.codex/config.toml` and applies only for trusted projects):

```bash
codex mcp add pod -- pod-mcp
```

For project scope, add this to `.codex/config.toml`:

```toml
[mcp_servers.pod]
command = "pod-mcp"
```

oh-my-pi (use `/mcp add` in the interactive command prompt; choose user scope for your user configuration or project scope for this project):

```text
/mcp add pod --scope user -- pod-mcp
/mcp add pod --scope project -- pod-mcp
```

Choose one scope per client; the duplicate examples show the alternatives, not two servers to add. For development, `uv tool install --editable .` uses the checkout. Host tests are described in the [host tooling reference](../../docs/pod/host-tooling-reference.md).

`pod_register` is only for a network Pod discovered over mDNS. To add a board plugged directly into this host with a debugger such as MCU-Link, register it from the host CLI with `pod local add <label> --family <CMSIS-device> (--pyocd <probe-uid> | --from-mpy-dev <mpy-dev-name>)`. Add `--usb-tty /dev/serial/by-id/...` for its direct USB/CDC route; after that, MCP `dut_` tools can use the local bench label. This registration command is not currently exposed as an MCP tool.

The pod must have `annealage_pod.debug` resident at `/lib` for the DUT flash/reset/read verbs (deployment steps in [the debug-stack guide](../../docs/pod/debug-stack.md)).

## CLI

The tree mirrors the MCP surface: flat verbs address the pod itself, `pod dut <verb>`
addresses the device under test, and `pod bench <verb>` drives the pod's instruments. MCP
tool `dut_flash` is `pod dut flash`, `bench_la` is `pod bench la`, `bench_swd_trace` is
`pod bench swd-trace`.

For diagnosing intermittent SWD failures with `pod bench swd-trace`, see the
[SWD line trace guide](../../docs/pod/swd-trace.md).

The pod itself:

```
pod discover [--timeout S]            browse mDNS (_annealage-pod._tcp) for live pods
pod register <label> --address IP [--repl-port 8266]
pod unregister <label>                remove a pod from the registry
pod list                              show registered pods
pod info <label>                      show a registered pod's details
pod mount <label> <dir>               mount a host directory on the pod
pod exec <label> "<code>"             run MicroPython on the pod, print stdout
pod cp <label> <src> <dst>            copy a file (':path' = pod side)
pod pins <label> [--cached]           show the pod's own DUT-facing pin assignments
pod log <label> [--seconds N] [--follow] [--out FILE] [--tail N]
                                      print the pod's debug log: its RAM ring backlog, then exit once
                                      idle for 1 s; --follow streams live until Ctrl-C
pod flm <label> [--algorithm NAME] [--force]  report or install the DUT's CMSIS flash algorithm
pod install-udev [--vid f055] [--print]  host setup: make ModemManager ignore forwarded DUTs (needs sudo)
pod open <label> [--log FILE] [--mount DIR] [--exec CODE] [--cp SRC DST] [--soft-reset] [--no-reconnect]
                                      persistent session on the pod's socket REPL: stream stdout to
                                      console+file, type lines to stdin (auto-reconnects across
                                      drops; --mount/--exec/--cp/--soft-reset chain setup first)
pod open-raw <label>                  full raw-terminal passthrough to the pod's socket REPL
pod-mcp                               start the MCP stdio server (separate console script)
```

The device under test:

```
pod dut identify <label> [--dut-* ...] [--adopt]   show / set / verify the wired DUT
pod dut open <label> [device] [--recover] [--log FILE] [--mount DIR] [--exec CODE] [--cp SRC DST]
                                      persistent session on the DUT's CDC tty. Omit the device to
                                      use the configured USB route: a direct tty, or USB/IP for
                                      a pod route (which can disturb the pod's Wi-Fi).
                                      --recover un-sticks a DUT latched in raw mode (Ctrl-C +
                                      Ctrl-B) before connecting. Setup chained with --exec/--cp/
                                      --soft-reset runs on the DUT, not the pod
pod dut exec <label> "<code>"         run MicroPython on the DUT once
pod dut flash <label> <image> [--addr 0xADDR] [--target T] [--no-verify] [--no-log]
pod dut erase <label> [--no-log]                   erase the entire DUT flash
pod dut reset <label> [--mode sysreset|halt|nrst] [--hold-ms N]
pod dut halt <label>                  halt the DUT core over SWD (hold; no auto-resume)
pod dut resume <label>                resume the DUT core over SWD
pod dut reg <label> <reg> [value]     read a core register over SWD, or write it when value is given
                                      (core halted; reg 0..18 or pc/sp/lr/..)
pod dut mem <label> <addr> [len] [--data HEX] [--out PATH]
                                      read DUT memory over SWD as hex (<= 4096 bytes inline, or
                                      unbounded to --out; blocks until done, about 7 min for
                                      8 MiB), or write it with --data (RAM/peripherals; flash
                                      refused)
pod dut gdb <label> [--listen-port N] [--gdb-port 3335] [--no-reset-halt] [--resume-window-ms 200]
                                      (GDB path supports DWT data watchpoints: Z2/Z3/Z4 = write/read/access, plus FPB breakpoints)
pod dut link <label> [status|up|down|reprobe] [--no-ensure] [--port N]
                                      status (default) lists what the pod exports and which vhci
                                      ports are attached, and starts nothing; up attaches and prints
                                      the DUT tty; down detaches (--port N from `usbip port`, else
                                      every port for this pod); reprobe re-seeds a stale export
```

The pod's instruments, pointed at the DUT:

```
pod bench gpio <label> <pin> [--value 0|1] [--pull up|down]   read or drive a pod GPIO
pod bench adc <label> <pin>                                   sample a pod ADC channel
pod bench la <label> [--pins 16-23] [--rate 1e6] [--depth N] [--trigger 16:rise] [--out cap.vcd]
pod bench swd-trace <label> [--action sysreset|halt|info] [--pins 14-15] [--rate 12.5e6]
                      [--depth N] [--sm-id 1] [--out swd-trace.vcd]
                                      trace the SWD lines around one SWD operation (capture -> VCD)
pod bench device <label> [up|status|down] --bus i2c|spi
                          i2c: [--addr 0x42] [--regs 0xAB 0xCD ...] [--i2c-bus 1] [--scl 11] [--sda 10]
                          spi: [--mode 0..3] [--miso 16] [--mosi 19] [--sck 18] [--cs 17]
                               [--personality stream|regfile] [--table-size N]
                          down with --name '*' releases every instance
pod bench device-regs <label> --bus i2c|spi [--off 0] [--length N] [--write 0xAB ...] [--table read|write]
                                      read/write that device's register file
pod bench uart <label> [--port PORT] [--duration S] [--tx] [--out FILE]
                                      stream the DUT's UART (TCP bridge, or the uart tty route)
pod local add <label> --family DEV (--pyocd UID | --from-mpy-dev NAME) [--uart-tty P] [--usb-tty P] ...
pod route <label> debug|uart|usb|instruments <via> [--uid U] [--tty P] [--pod L]
pod pack list | fetch VENDOR NAME | path DEVICE
```

The registry lives at `~/.config/pod/pods.json` (override with `POD_CONFIG_DIR`).

### End-to-end example

```bash
pod discover                                  # find the pod on the network
pod register lab1 --address 192.168.0.121     # label it
pod info lab1
pod dut flash lab1 firmware.hex                  # stream-flash the DUT over Wi-Fi
pod dut reset lab1 --mode sysreset                # reset and run
pod exec lab1 "import machine; print(machine.freq())"
```

Prefer Intel HEX for firmware images; it carries load addresses. ELF also
carries addresses and is preferred over raw binary. Use `--addr` (decimal or
`0x` hex) only for a flat binary; check its address against the build scripts
or linker map rather than guessing. Addressed images require the DUT flash
geometry (`flash_base` and `flash_size`) in the registry.

HEX is validated before target access, including when mass erase is requested:
malformed records, conflicting overlaps and invalid address ranges are rejected.
An unextended data record crossing the 64 KiB boundary is rejected if the
file has no linear-address indication: 16-bit wrapping and 32-bit linear
addressing are ambiguous. An explicit extended address record disambiguates
the data that follows.
Identical overlapping bytes are accepted. On a pod-connected DUT, flash ranges
are checked against the selected CMSIS flash algorithm's geometry. Its
sector-aware transaction erases and programs each touched sector once, preserving
existing bytes in partial sectors and gaps between image ranges. With verification
enabled, the complete resulting sectors are verified. Nothing is written to the
pod filesystem. ELF segments may likewise overlap only where their bytes agree.

The target stays halted throughout the transaction and is reset and resumed on
success. After an erase attempt, a failure leaves it halted when SWD permits;
the result reports attempted or possibly changed ranges and the target state
when known. A lost connection can leave the target state unknown. This does not
make flashing atomic against power loss. An explicit mass erase, including
`pod dut erase`, discards existing flash data.

While `flash` and `erase` run, the pod's debug log is captured to a file under `$ANNEALAGE_POD_LOG_DIR` (default `~/.cache/annealage-pod/logs`) and returned as `log_file`; a failed result also carries `log_tail`, the last 40 log lines. `--no-log` skips the capture. `pod log <label>` reads the log directly (see `../../docs/pod/debug-stack.md`, "Debug log (host side)").

## Local benches (no pod)

A dev board with a built-in programmer (an ST-LINK on a Nucleo, a CMSIS-DAP probe) can be driven through the same `dut` verbs without a pod. pyOCD is installed with the package and drives the probe from this host; targets and flash algorithms come from the CMSIS pack cache (`pod pack`), never pyOCD's own.

```bash
pod pack fetch Keil STM32H5xx_DFP                 # once; cached under ~/.cache/annealage-pod/cmsis-packs
pod local add nucleo-h5 --family STM32H563ZITx --from-mpy-dev nucleo-h5 \
    --flash-base 0x08000000 --flash-size 0x200000  # probe uid + ttys taken from the mpy-dev registry
pod dut identify nucleo-h5
pod dut flash nucleo-h5 firmware.hex
pod dut reset nucleo-h5
pod bench uart nucleo-h5 --duration 5              # the probe's virtual COM port
pod route nucleo-h5 instruments pod --pod lab1     # borrow lab1's gpio / adc / logic analyser
```

Each channel of a registry entry has a route: `debug` (`pod` or `pyocd`), `uart` (`pod` or `tty`), `usb` (`pod` or `agent-direct`) and `instruments` (`pod`, optionally another pod's label, or `none`). A channel with no route uses the pod, so registered pods need no change; a pod can also route just its UART to a host tty (`pod route lab1 uart tty --tty /dev/serial/by-id/...`). `pod exec`, `pod mount` and the other pod-side verbs refuse an entry with no pod.

For a DUT connected directly to this host, register its stable USB/CDC tty:

```bash
pod route <label> usb agent-direct --tty /dev/serial/by-id/...
```

`pod dut exec` and `pod dut open`, the MCP `dut_exec` and `dut_open` tools,
and registry-backed Python clients use that tty without starting the pod USB
host. A direct route without a configured tty is an error, not a fallback to
the pod USB host. Supply a tty with the command above, or pass an explicit
`device` to MCP `dut_open` (the CLI also accepts `pod dut open <label> <device>`).
The explicit device can be used even when the direct route has no registered tty.

Limits: a `flash_algorithm` that isn't the pack's default for the flash address can't be selected in pyOCD, so `flash`/`erase` refuse it and that board stays on a pod. Probes that reset the target when a session closes (ST-LINK) only hold a `halt` for the life of the process, so a halt holds across MCP calls but not across separate CLI invocations. Host-attached probes and ttys are guarded by a host-local lock that names the holder; `force` bypasses it.

## DUT-facing peripherals

Beyond debugging the DUT, the pod can *present* peripherals to it: act as an I2C
target the DUT's controller talks to, drive/read GPIO, sample an ADC. The design
is thin passthrough plus a few curated helpers, not a heavy abstraction:

- For anything MicroPython's `machine` module exposes, just `pod exec` (or the
  `dut_exec` MCP tool) the code, e.g. `pod exec lab1 "from machine import Pin;
  print(Pin(25, Pin.OUT).value(1))"`. That is the universal escape hatch.
- The lifecycle-bearing cases get a curated helper so they persist correctly.
  The I2C target services the bus autonomously and must outlive a single call,
  so `pod bench device --bus i2c` brings it up and it stays up until
  `pod bench device ... down`.

These map to `annealage_pod.peripherals` on the pod (see
`../../docs/pod/peripherals.md`).

```bash
# Pod becomes an I2C device at 0x42 backing a register file [0xAB, 0xCD, ...].
# The DUT controller reads it with readfrom_mem(0x42, off, n); each side sees
# the other's writes. Bench wiring is I2C1, SCL=GP11, SDA=GP10.
pod bench device lab1 up --bus i2c --addr 0x42 --regs 0xAB 0xCD
pod bench device-regs lab1 --bus i2c --off 0 --length 2   # inspect what the DUT wrote
pod bench device-regs lab1 --bus i2c --off 0 --write 0x11 0x22   # seed from the host
pod bench gpio lab1 25 --value 1                       # drive GP25 high
pod bench gpio lab1 16 --pull up                       # read GP16 with a pull-up
pod bench adc lab1 26                                  # -> {'u16': ..., 'volts': ...}
pod bench device lab1 down --name '*'            # tear down all pod peripherals
```

## Python library

The host Python client is `pod.client.Pod`. A short example and implementation details are in the [host tooling architecture/reference](../../docs/pod/host-tooling-reference.md#python-client).

## MCP server

`pod-mcp` exposes the pod, DUT, and bench operations to an MCP client over local stdio. Connect it using the client-specific commands above. A typical agent loop is: edit DUT firmware, call `dut_flash`, call `dut_reset`, then observe with `dut_open` and `session_send` or exercise the DUT with a `bench_` tool.

Use `pod_open` or `dut_open` for a persistent REPL connection; the `session_*` tools operate on the returned session id. With no explicit `device`, `dut_open` uses the configured USB route: a direct tty or, for a pod route, the USB/IP link. `pod_info` reports this process's open sessions, not sessions held by other MCP server processes.

For session ownership, reconnect and mount behavior, and host-side architecture, see the [host tooling architecture/reference](../../docs/pod/host-tooling-reference.md#persistent-sessions).

`dut_link(action="up")` explicitly activates the pod's USB host, which may disturb its Wi-Fi management connection. A pod-routed DUT open or exec can also activate it; the `status` action starts nothing.

**DUT REPL silent or stuck?** Try `pod dut open <label> <tty> --recover` to send Ctrl-C/Ctrl-B without resetting. If the DUT is silent, host ModemManager may be toggling DTR; run `sudo pod install-udev` and reattach. For a wedged DUT, try `pod dut reset <label>`; see the [recovery guide](../../docs/pod/troubleshooting.md) for the escalation ladder.

## USB/IP DUT access

When the DUT's native USB is wired to the pod, `pod dut link <label> status` lists exports without starting anything; `pod dut link <label> up` attaches the DUT and prints its tty, and `down` detaches it. USB/IP is optional; direct host USB needs no forwarding. See [How-to: USB/IP](../../docs/pod/howto.md#talk-to-the-dut-over-usbip) for setup and [troubleshooting](../../docs/pod/troubleshooting.md) for recovery.

USB/IP attach requires the host's `usbip` client and Linux `vhci_hcd`. Full host setup, privilege configuration, and protocol/session details are in the [host tooling architecture/reference](../../docs/pod/host-tooling-reference.md#usbip-host-requirements).
