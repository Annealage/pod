# Annealage Pod - feature reference (website source-of-truth)

This file is the verified capability reference for Annealage Pod, written from the
RP2350 codebase, docs, and git history (branch `main`, 2026-06-25). It is the
durable source-of-truth the marketing `/pod` page and the `/docs/pod` Starlight pages
should be checked against, so the site cannot drift from the code again.

Conventions used here:

- **Target:** only the RP2350 (Raspberry Pi Pico 2 W) variant is described. The earlier
  ESP32-S3 design is not the current product and is getting no new features; treat any
  ESP32-S3 detail on the existing site (synthetic CMSIS-DAP-v2 probe, ESP-IDF, on-board
  relays, on-board INA228) as superseded. See "Corrections" at the end.
- **Status tags per capability:** `[validated]` = exercised on real hardware (an
  nRF52840 DUT) with a recorded result; `[landing]` = implemented, partial or
  validation in progress; `[carrier]` = needs the upcoming purpose-built carrier board,
  not available on a bare Pico; `[planned]` = not yet built.
- Capability altitude only. Exact API signatures live in the repo docs under
  `docs/pod/` and `src/host/README.md`; this file names tools/commands/ports but is
  not an API dump.

---

## What Annealage Pod is

Annealage Pod is a Wi-Fi hardware-in-the-loop test rig. It flashes, debugs, resets, and
exercises a device-under-test (DUT) over the network, with the debugger running on the
pod itself, so there is no wired host PC and no separate debug probe in the loop. A host
`pod` CLI, Python client, and MCP server are the control plane; an AI agent or an
engineer drives the same iteration loop over Wi-Fi.

Suggested one-line blurb (rewritten from the locked CLAUDE.md line, which led on USB/IP -
the least-finished part - and is better led by the on-pod debugger, the actual
differentiator):

> Wi-Fi hardware-in-the-loop test rig: flash, debug, and exercise a device-under-test
> over the network, with the debugger running on the pod itself. No wired host, no
> separate probe.

Keep or edit; flagged because it changes emphasis from the current line.

It replaces a multi-board, wired-USB probe carrier (the dual-RP2040 Octoprobe Tentacle)
with a single network-attached board.

Target users: professional embedded and PCB engineers. The software is open source
(AGPL-3.0), and the hardware designs are open hardware (CERN-OHL-S-2.0).

---

## Hardware target

Runs on an off-the-shelf **Raspberry Pi Pico 2 W** (RP2350, CYW43 Wi-Fi). Today the dev
setup is a bare Pico 2 W plus jumper wires to the DUT. The native USB controller is the
DUT host port; pod management rides Wi-Fi.

The defining architecture point: instead of the pod *being* a USB debug probe that a host
PC drives, the pod *runs the debugger itself* in MicroPython (PIO-driven SWD, an ADIv5
DP/AP/MEM-AP stack, a Cortex-M control layer, a flash loader, and a GDB server), and
exposes flash/debug/reset/capture operations over Wi-Fi.

---

## Readiness at a glance

Annealage Pod is a shipping, first-class product (alongside Annealage Canvas). The core
debug-and-test workflow is validated on hardware today; the DUT UART-over-TCP bridge is
planned, and per-rail power telemetry plus opto-relays arrive with the carrier board.

| Subsystem | Status | One-line |
|---|---|---|
| On-pod SWD debugger (DP/AP/MEM-AP, Cortex-M) | `[validated]` | Drives SWD locally; no external probe |
| Flash a DUT over Wi-Fi | `[validated]` | generic CMSIS-FLM flash algorithm runner |
| GDB through the pod | `[validated]` | Real `arm-none-eabi-gdb` over Wi-Fi |
| Logic analyser | `[validated]` | PIO capture, streamed to host, decoded to VCD |
| DUT peripherals (I2C + SPI target, GPIO, ADC) | `[validated]` | Pod acts as I2C target or SPI target (stream + register-file), drives GPIO / reads ADC |
| Networking + discovery (mDNS, IPv6-first) | `[validated]` | Browsable `_annealage-pod._tcp`, dual-stack |
| Management REPL over Wi-Fi | `[validated]` | Socket REPL, persistent auto-reconnect session |
| USB/IP DUT export - enumerate + attach | `[validated]` | Host sees + binds the DUT |
| USB/IP DUT export - forwarded DUT REPL | `[validated]` | CDC REPL over the forward; reliable under sustained attach/detach churn |
| DUT UART-over-TCP bridge | `[landing]` | On-device + mDNS-advertised (uart-port); listener/session validated on hardware, DUT byte-path pending a loopback |
| INA228 power telemetry, opto-relays, power switching | `[carrier]` | Needs the upcoming carrier board |

How to frame this on the page: lead with the validated core (debug, flash, GDB, logic
analyser, peripherals, networking). Present USB/IP as "enumerate and attach a DUT's USB
to your host, with a full forwarded DUT REPL session validated over the attach and
reliable under sustained attach/detach churn." Present UART-over-TCP as landing (on the
bare Pico now, mDNS-advertised, the listener and one-client session validated on hardware,
the DUT byte-path pending a loopback), not as a finished feature. Opto-relays and INA228
telemetry are not bare-Pico features; they belong to the carrier tease below. USB/IP is also the one
host-OS-bound capability (a Linux host in practice; see the subsystem section);
every other capability is plain TCP/Python and host-OS-agnostic, and the
quickstart does not require USB/IP.

---

## DUT compatibility

Per-DUT-family status of the SWD debug / flash path. The on-pod debugger
speaks SWD to ARM Cortex-M targets only. Any Cortex-M with a CMSIS pack is
reachable in principle through the generic FLM runner (the host supplies the
algo from the target's CMSIS Device Family Pack, resolved from a local cache
or downloaded from the vendor index on demand via `dut_flm`/`pod flm`), but a
family is listed validated only after the operations were exercised on that
silicon.

| DUT family | Status | Flash path | Validated operations | Known limits |
|---|---|---|---|---|
| nRF52840 | validated | generic CMSIS-FLM (validated) | SWD debug (halt / resume / reset, FPB breakpoints, DWT watchpoints), GDB through the pod, register/memory peek-poke, flash + verify over Wi-Fi, USB/IP CDC forward | USB/IP forward validated for the CDC class only; bulk / MSC unproven |
| i.MX RT1052 (Seeed Arch Mix) | validated (flash) | generic CMSIS-FLM, NXP pack's QuadSPI algorithm (validated) | SWD identify, sector erase + program + read-back CRC verify of external QSPI flash over Wi-Fi, bulk memory read, reset back into the DUT's own firmware | mass erase, ELF flash, and GDB not yet exercised; the board's flash is not the pack default, so its DUT block declares `flash_algorithm` |
| STM32 | pending | generic CMSIS-FLM | none yet (no STM32 DUT wired) | FLM generality on real STM32 silicon is unproven; needs per-target algo extraction plus validation on that silicon |
| RP2350 as DUT | pending | RP-native bootrom (not built); CMSIS-FLM in principle | none yet (no RP DUT wired) | needs SWD multidrop (dormant + TARGETSEL) bring-up; an interrupted SWD flash can wedge the RP2350's QSPI/XIP state so only a power cycle recovers (observed on the pod's own RP2350; `docs/pod/dev-notes.md`) |

Non-Cortex-M DUTs (ESP32-class and similar) are out of scope for the SWD
debug/flash path; they remain reachable over USB/IP, GPIO/ADC, and the
DUT-facing peripherals.

---

## Subsystems (capabilities)

### On-pod SWD debugger `[validated]`
The pod speaks SWD over a PIO state machine (pod GP14 = SWDIO, GP15 = SWCLK) at
9.375 MHz, with an ADIv5 DebugPort / MEM-AP stack and a Cortex-M control layer (halt,
resume, reset-and-halt, single-step, core-register and memory access, fault-cause
readout), FPB hardware breakpoints, and DWT data watchpoints (write/read/access,
reachable over GDB). Validated against an nRF52840 (DPIDR
`0x2BA01477`, CPUID read, 100/100 clean transfers).

### Flashing a DUT over Wi-Fi `[validated]`
A DUT image is streamed straight into pod RAM over TCP and programmed chunk-by-chunk
over SWD, with verify; it never touches a pod filesystem. Flashing runs a generic
CMSIS-FLM runner that executes a standard CMSIS pack flash algorithm in the target's
own SRAM, so any chip with a CMSIS pack is reachable (validated end-to-end on
nRF52840). It is the only flash path; there is no per-family fallback.

### GDB through the pod `[validated]`
A host-side translator presents a standard GDB remote-serial endpoint and bridges to a
small binary DAP RPC server on the pod. A stock `arm-none-eabi-gdb` connects over Wi-Fi
and gets reset-halt, register and memory read/write, a hardware breakpoint hit,
backtrace, single-step, continue and re-hit, and a clean detach. The pod holds no GDB
protocol state; the RSP semantics live host-side.

### Direct register / memory access `[validated]`
Single-shot SWD peek-poke without a full GDB session: read/write core registers (core
must be halted) and read/write target memory (live MEM-AP). Flash and the Cortex-M code
region are write-protected by policy. Validated on an nRF52840 (halt, read pc/sp/xpsr,
RAM read plus write/read-back/restore).

### Logic analyser `[validated]`
A PIO state machine samples up to 32 contiguous DUT GPIOs into a DMA RAM ring with
optional edge/level trigger, streams the capture to the host, and decodes to VCD.
Validated end-to-end including the live Wi-Fi round-trip and a two-channel 50/25 kHz
decode. Runs on PIO0; coexists with SWD (PIO1) and Wi-Fi (PIO2) simultaneously.

### DUT-facing peripherals `[validated]`
The pod can present hardware peripherals to a DUT-as-controller: a hardware I2C target
(a register-file responder on I2C1, address-match/ACK/clock-stretch in silicon), a PIO
SPI target (the pod is the SPI peripheral; stream/counter and register-file
personalities, SPI modes 0-3, DMA-driven so no MicroPython in the per-byte path,
byte-exact 125 kHz - 8 MHz against the test controller), plus
GPIO drive/read and ADC sampling. Validated against an nRF52840 controller. This is a
thin pass-through over MicroPython's `machine` module, not a gated API.

### USB/IP DUT export `[validated]`
The pod's native USB port hosts the DUT, and an in-tree C USB/IP server (port 3240)
exports it over Wi-Fi so a host can `usbip attach` and bind the DUT with a normal class
driver. Device enumeration, attach, and a full forwarded CDC REPL session (`usbip
attach` then `mpremote connect` over the attached tty) are validated on an nRF52840,
across repeated attach / round-trip / detach cycles, including sustained attach/detach
churn (100 cycles of attach -> forwarded round-trip -> detach at 0% Wi-Fi packet loss).

Host-OS scope: attaching needs a kernel-side USB/IP client, in practice Linux
(`vhci_hcd`); Windows via usbip-win is best-effort and untested with the pod,
and macOS has no client. All other pod capabilities (flash, GDB, peek-poke,
REPL, logic analyser, peripherals, CLI/MCP) are plain TCP/Python and
host-OS-agnostic.

### Networking and discovery `[validated]`
The pod advertises a browsable mDNS service `_annealage-pod._tcp` (`annealage-pod.local`)
with TXT records carrying its ports and identity. All pod TCP listeners are dual-stack
(IPv4 + IPv6). The host resolves a pod IPv6-first (self-authenticating via EUI-64), falls
back to a fingerprint-checked IPv4, then re-resolves via mDNS; it refuses to act on a
fingerprint mismatch, so it cannot flash or reset the wrong board after a DHCP change.

### Management REPL over Wi-Fi `[validated]`
The only management channel on a deployed pod is a Wi-Fi socket REPL (one client at a
time; a second connect is refused without evicting the active one). The host tooling adds
a persistent, auto-reconnecting streaming session: it tees DUT/pod stdout to a log file
and the console, accepts async stdin, survives drops and reboots with backoff, and can
chain setup (soft-reset, file copy, exec, mount) before connecting. A backup UART REPL on
GP0/GP1 survives the native-USB switch to host mode.

---

### Local benches (no pod) `[validated]`

Dev boards with a built-in programmer (validated on a NUCLEO-H563ZI with its ST-LINK) can be driven through the same `dut_*` / `pod dut` verbs without a pod. pyOCD (a default dependency) drives the probe from the host, using targets and flash algorithms from the shared CMSIS pack cache (`pod pack`). Each channel (debug, uart, usb, instruments) has a route, so a bench can stream its UART from a host tty, run `dut_exec` over its own USB serial port, and borrow a registered pod's GPIO / ADC / logic analyser. Limits: flash algorithms are the pack default only (boards needing a named algorithm stay on a pod), and an ST-LINK halt holds only for the life of the process. Capturing a bench's bus with a borrowed pod's logic analyser is not yet hardware-validated.

## MCP surface

Transport is **stdio** via the `pod-mcp` console script that ships with the host tooling;
it is not an HTTP endpoint. The current page's `http://pod.local/mcp` is invented and
should be replaced. An agent adds it with, for example:

```
claude mcp add pod -- pod-mcp
```

The server wraps the `pod` client and exposes **30 tools** in three subject-first groups,
named so that a tool and its CLI invocation are derivable from each other (`dut_flash` is
`pod dut flash`, `bench_la` is `pod bench la`):

- **`pod_` - the pod as a managed device:** `pod_discover`, `pod_register`, `pod_info`,
  `pod_note` (free-text bench notes on the registry entry, shown by `pod_info`),
  `pod_exec` (run code on the pod's own interpreter), `pod_mount` (one-shot; unmounts on
  return), `pod_open` (persistent session on the pod's socket REPL; holds the pod's single
  REPL slot for its lifetime, excluding every other agent), `pod_log` (tail the pod's debug
  log).
- **`dut_` session - the DUT's own REPL:** `dut_open` (persistent, auto-reconnecting session
  on the DUT's CDC tty; brings the USB/IP link up itself when given no device; `recover=true`
  un-sticks a DUT latched in raw mode first) returns a session id, which
  `session_send` (write stdin, or send Ctrl-C / Ctrl-B / Ctrl-D via `control=`),
  `session_read` (tail by cursor) and `session_close` then take. A pod session and any number
  of DUT sessions are held at once, each identified by what it is attached to. `dut_exec` is
  the named one-shot: it runs over an open session when there is one, and otherwise over a
  fresh attach, reporting which route as `via`.
- **`dut_` debug over SWD (requires the DUT wired + powered):** `dut_identify` (probe and
  reconcile the wired DUT's SWD identity), `dut_halt`, `dut_resume`, `dut_reg` (reads, or
  writes when `value` is given), `dut_mem` (reads inline or to `out_path`, writes when `data`
  is given), `dut_gdb`. The register tools additionally require a halted core.
- **`dut_` flash and link:** `dut_flash`, `dut_erase`, `dut_flm` (report or install the CMSIS
  flash algorithm `dut_flash`/`dut_erase` use, including fetching one from the vendor index
  on demand), `dut_reset`, and `dut_link` with
  `action=status|up|down|reprobe`. `status` is a pure read and starts nothing;
  `up` brings the pod USB host + usbip server up and attaches, and is the only action that
  can activate the pod USB host, which has been observed to disturb the pod's Wi-Fi;
  `reprobe` recovers a DUT the pod is not exporting (mounted-but-unexportable, or a
  warm-reset edge-miss) without a cold cycle, and `up` tries it once automatically.
- **`bench_` - the pod's instruments pointed at the DUT:** `bench_gpio`, `bench_adc`,
  `bench_la`, `bench_device` (present the pod as an I2C or SPI device on the DUT's bus via
  `bus=`, with `action=up|status|down`), `bench_device_regs` (that device's register file),
  `bench_uart` (read-only tail of the DUT UART over TCP). The SPI device personality and the
  logic analyser coexist on PIO0's distinct state machines.

Read vs write: `pod_discover`, `pod_info`, `dut_identify`, `session_read`, `bench_adc`,
`bench_uart`, and `dut_link(action="status")` are read/query. `dut_flash`, `dut_erase`,
`dut_reset`, `pod_mount`, `bench_gpio` (drive), `bench_device`, `bench_device_regs`, and
`dut_link` with `up`/`down`/`reprobe` mutate state. `dut_reg` and `dut_mem` read or write
depending on whether a value is supplied, and `dut_flm` likewise reports with no options
and installs given any of `device`/`pack`/`download`/`force`. The SWD group is meaningful
only when a DUT is
attached for debug; the register tools need the core halted first.

To un-stick a silent forwarded DUT REPL, `dut_open(recover=true)` is the first,
non-destructive thing to try before `dut_reset`.

---

## Quickstart (real flow)

The real command names and ports (the current page invents `annealage-pod flash`,
`pod bench uart tail dut`, and an HTTP MCP URL; none of those exist):

1. **Flash the pod firmware** onto a Pico 2 W and set Wi-Fi credentials in `config.py`
   (template `config.example.py`). `make flash` programs it over an attached probe with
   both cores halted.
2. **Wire the DUT to the pod** - at minimum SWD: pod GP14 to SWDIO, GP15 to SWCLK, and a
   common ground. See the pinout below.
3. **Install the host tooling** (`pip install` the `src/host` package; it pulls the
   `ampremote` fork from git). 
4. **Find and register the pod:** `pod discover`, then `pod register <label>` (browses
   mDNS and stores the pod's handles + identity fingerprint).
5. **Drive the DUT:** `pod dut flash <label> firmware.bin`, `pod dut reset <label>`,
   `pod dut gdb <label>` (prints a `target extended-remote host:port` for your gdb),
   `pod bench la <label> --pins 16-19 --out cap.vcd`, `pod open <label>` (live streaming REPL).
6. **For an agent:** `claude mcp add pod -- pod-mcp`, then the 30 tools above are
   available over Wi-Fi.

Ports in use: socket REPL `8266`, USB/IP `3240`, GDB/DAP RPC `3335`, flash-in `3333`,
memory-out `3334`, logic-analyser-out `3336`.

---

## Stack

- **Board:** Raspberry Pi Pico 2 W (RP2350, CYW43 Wi-Fi).
- **Firmware:** MicroPython (rp2 port), composed with `mbm` to add the in-tree
  `machine-usbhost`, `network-mdns`, and a no-Werror TinyUSB host. There is **no ESP-IDF**
  on this target; the page's "ESP-IDF 5.5" is ESP32-S3-only.
- **Debug stack:** pure MicroPython (`annealage_pod.debug`) - PIO SWD, ADIv5 DP/AP/MEM-AP,
  Cortex-M, FPB, a generic CMSIS-FLM flash runner, and a binary
  DAP RPC server with a host-side GDB RSP translator.
- **USB/IP:** an in-tree C module (`usbip`) implemented as an lwIP-RAW callback state
  machine with static buffer pools (no libc malloc on the network path), forwarding raw
  URBs; a TinyUSB host backend (`usbhost`) runs the DUT enumeration. The pod is a raw
  forwarder and deliberately runs no USB class drivers of its own.
- **Discovery:** native lwIP mDNS responder; service `_annealage-pod._tcp`,
  hostname `annealage-pod.local`.
- **Host tooling:** Python `pod` CLI + `Pod` client + `pod-mcp` MCP server, talking to the
  pod over `ampremote` (a git-pinned async fork of `mpremote`) and raw TCP for the binary
  streams.

---

## Pico 2 W wiring / pinout

3.3V logic only (RP2350 GPIOs are not 5V tolerant); a common ground on every connection is
mandatory; ADC reference is 3.3V. GP23/24/25/29 are internal CYW43 Wi-Fi pins and are not
on the header. GP0/GP1 are reserved for the backup UART REPL.

**Validated interfaces** (firmware-assigned and exercised on hardware):

| DUT connection | Pod side | DUT side |
|---|---|---|
| SWD debug / flash | GP14 SWDIO, GP15 SWCLK, GND | SWDIO, SWCLK, GND |
| I2C (pod = target) | GP10 SDA, GP11 SCL, GND | SDA, SCL, GND |
| SPI (pod = target) | GP16 MISO, GP17 CS, GP18 SCK, GP19 MOSI, GND | MISO, CS, SCK, MOSI, GND |
| GPIO functional | any free GP, GND | pin under test |
| ADC measure | GP26 / GP27 / GP28, GND | 0-3.3V analog node |
| Logic-analyser taps | GP16-GP21 (default block), GND | signals to observe |
| Backup pod console | GP0 TX, GP1 RX (to a probe, not the DUT) | n/a |

**Suggested interfaces** (no firmware pin assigned yet, or assigned-but-not-bench-tested -
do not present these as finished):

| DUT connection | Pod side (suggested) | Status |
|---|---|---|
| DUT reset (nRST) | GP13 | assigned in code, not yet hardware-tested |
| DUT UART bridge | GP4 TX, GP5 RX (UART1) | suggested; TCP listener validated, DUT byte-path pending a loopback |
| USB host (USB/IP) | native USB connector | cabling / VBUS / current limit unspecified |

PIO block map (do not violate): PIO0 = free block (logic analyser OR SPI target), PIO1 =
SWD, PIO2 = CYW43 Wi-Fi (reserved; building a state machine there hard-wedges the chip).
GP16-GP19 are shared between the SPI target and the LA default block, and both are PIO0
consumers, so use one at a time (the runtime PIO arbiter enforces this), or move the LA to
GP2-GP9.

The deep, hobbyist-followable wiring reference (with electrical rules, the full pin-budget
table, and collision warnings) lives at `docs/pod/hardware-setup.md`.

---

## Upcoming: off-the-shelf Pod hardware

Today Annealage Pod runs on an off-the-shelf Raspberry Pi Pico 2 W with jumper wires to
the DUT. A purpose-built Annealage Pod carrier board is in development: it adds per-rail
INA228 power telemetry, opto-isolated relays, and DUT power switching (the features the
bare Pico cannot provide), on a board that wires the DUT interfaces for you. This is the
right home for any "coming soon" tease on the site; do not present these power/relay
features as available on the current product.

---

## Corrections to the current /pod and /docs/pod pages

Every Pod fact on the current site came from the brand blurb, not the code, and describes
the older ESP32-S3 design. Specific fixes:

- **Wrong hardware and architecture.** The page describes an ESP32-S3 that exports a
  *synthetic CMSIS-DAP-v2 probe* over USB/IP. The current product is an RP2350 that *runs
  the debugger itself*; there is no synthetic probe. Rebuild the architecture section
  around the on-pod debugger.
- **"ESP-IDF 5.5"** - wrong for RP2350; it is MicroPython on the rp2 port, no ESP-IDF.
- **"Seven opto-isolated relays" and INA228 telemetry** - not on the bare Pico; these move
  to the upcoming carrier board. Reframe under the hardware tease, not as current features.
- **"UART-over-TCP"** - not implemented on RP2350 (the port is advertised in mDNS but
  nothing binds it yet). Remove from the present feature list; it is planned.
- **MCP endpoint** - the page's `http://pod.local/mcp` does not exist. The MCP server is
  stdio via the `pod-mcp` console script.
- **CLI names** - `annealage-pod flash` and `pod uart tail dut` are invented. The real CLI is
  `pod <verb>` for the pod itself and `pod dut <verb>` / `pod bench <verb>` for the DUT and the
  instruments (`pod dut flash`, `pod dut reset`, `pod dut gdb`, `pod open`, `pod bench la`, ...).
  The DUT UART tap is `pod bench uart`.
- **No MCP action list** - the page has none; use the 28-tool list above.
- **Missing the actual differentiators** - the on-pod debugger, GDB-through-pod, the PIO
  logic analyser, IPv6-first discovery, and the 27-tool MCP surface are the strongest,
  validated capabilities and are absent from the page.

Note on positioning: "shipping now" for Pod (alongside Canvas) is retained per the product
owner. Keep that framing; just lead with the validated core and mark USB/IP bulk + UART as
landing/planned rather than claiming them done.
