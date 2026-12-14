# RP2350 on-pod debug stack (`annealage_pod.debug`)

The pod debugs a DUT over SWD entirely in MicroPython: a PIO bit transport, an
ADIv5 DP/AP/MEM-AP layer, a generic CMSIS flash-algorithm runner, and a thin
high-level `ops` module that the host `pod` tool drives over the REPL. This is
the RP2350 target's replacement for exporting a synthetic CMSIS-DAP probe.

For the host-side `pod` CLI / library / MCP that calls into this, see
`src/host/README.md`. For development gotchas (USB-CDC dev transport, `resume`
+ PIO instruction memory, the nRF52 flash map), see `dev-notes.md`. For the
hardware-validated results, see `spike-findings.md` section 6.

## Hardware

- Pod `GP14` = SWDIO, `GP15` = SWCLK, common GND to the target.
- At 150 MHz, the default `clkdiv=16` gives 4.6875 MHz write / 2.34375 MHz
  read, inside the nRF52840's 8 MHz SWDCLK maximum (authoritative:
  `swd_pio.DEFAULT_CLKDIV`). `clkdiv=8` gives 9.375 MHz write / 4.6875 MHz
  read, with the write clock over that maximum.
- PIO allocation (authoritative map: `annealage_pod.debug.pio_arbiter.PIO_MAP`):
  CYW43 Wi-Fi runs on PIO2 (reserved, never claimable), the SWD transport uses
  PIO1 SM4, and the logic analyser uses PIO0 (the free block). Do not build a
  state machine on PIO2 - it hard-wedges Wi-Fi.
- Validated target: nRF52840 (PCA10059). Other Cortex-M targets work at the
  DP/AP/MEM-AP level; flashing runs the generic CMSIS-FLM runner against a
  per-target algo (validated on the nRF52840 only). Per-DUT-family status: the
  "DUT compatibility" table in [../website-features.md](../website-features.md).

## Layers

| Module | Role |
|---|---|
| `swd_pio.SWDPio` | SWD bit transport on a PIO state machine; raw DP/AP read/write, plus inlined `read_drw_block` / `write_drw_block` for fast block transfer. Scalar and block reads check parity and report errors. |
| `swd_dap.DebugPort` / `MEMAP` / `CortexM` | ADIv5 debug port (line bring-up, power, SELECT banking, sticky-error recovery, `resync`), MEM-AP (8/16/32-bit + 32-bit block with TAR auto-increment), and Cortex-M halt/resume/reset. |
| `flm.FLMFlasher` | Generic CMSIS flash-algorithm runner: loads a vendor FLM blob into target RAM and calls its Init/EraseSector/ProgramPage. Works for any chip with a CMSIS pack. |
| `dbgsrv` (pod) + `pod.gdbserver` (host) | GDB debugging: a binary debug-command server on the pod (port 3335) plus a host GDB RSP translator, so host `gdb` debugs a DUT through the pod. FPB hardware breakpoints live in `CortexM`. |
| `ops` | High-level entry points the host drives over the REPL. |

## Deployment

The package must be importable on the pod. Two ways:

- Resident (production): copy the package-root modules and `debug/*.py` under
  `/lib/annealage_pod/` on the pod, e.g.

  ```bash
  DEV=/dev/serial/by-id/usb-MicroPython_Board_in_FS_mode_<serial>-if00
  mpremote connect "$DEV" resume exec "import os
  for d in ('/lib','/lib/annealage_pod','/lib/annealage_pod/debug'):
      try: os.mkdir(d)
      except OSError: pass"
  for f in src/mpy/annealage_pod/*.py; do
    mpremote connect "$DEV" resume cp "$f" ":/lib/annealage_pod/${f##*/}"
  done
  for f in src/mpy/annealage_pod/debug/*.py; do
    mpremote connect "$DEV" resume cp "$f" ":/lib/annealage_pod/debug/${f##*/}"
  done
  ```

  To syntax-check a pod module without a board, run `mpy-cross -o /dev/null
  <file>`. `swd_pio.py` contains `@micropython.native` code and needs the
  architecture flag: `mpy-cross -march=armv7emsp -o /dev/null
  src/mpy/annealage_pod/debug/swd_pio.py` (without it: `SyntaxError: invalid
  arch`).

- Mounted (development): `mpremote connect <dev> mount src/mpy exec "..."` makes
  the repo package importable without copying. Re-mount after edits. Note the
  `resume` + PIO caveat below.

## `ops` API (the host-facing interface)

`ops` lazily creates one `DebugPort`/`MEMAP`/`CortexM` session and reuses it
across calls (so repeated host commands do not re-create PIO state machines).
All functions take an optional `clkdiv` (default `swd_pio.DEFAULT_CLKDIV` = 16).
Passing a different `clkdiv` than the live session rebuilds the SWD transport
at the new clock (the target's halt/breakpoint state is preserved).

Every function below except `stage_flm_blob`/`set_flm_algo`/`flm_algo_info`
also takes an optional `caller` keyword: a label the `Pod` client always
passes, naming whoever asked for the call. Two callers interleaving on the
shared session return wrong data rather than an error, so these entry points
are wrapped in a re-entrancy guard (`ops._guarded`, see
`plan/conflict-legibility.md` item 5): a second caller is refused with
`SwdBusy` while the first genuinely holds it, and for a few seconds after
(`ops.STICKY_S`) even once it has released, closing the gap a multi-call
`pod_exec` sequence opens between calls. `caller=None` (the default when
calling `ops.*` directly, e.g. from a human at the REPL) is never gated -
deliberate god-mode, not an oversight.

- `info() -> {dpidr, cpuid, part, flash_kb, ram_kb}` - identify the target.
- `flash_image_stream(port=3333, verify=True, flash_ranges=None, caller=None)` -
  the sector-aware transaction used by `Pod.flash_dut` for Intel HEX, ELF and
  flat binary images. Prefer Intel HEX; ELF also carries load addresses and is
  preferred over raw binary. A manual address is for binary only and must be
  checked against the build scripts or linker map. The host validates HEX
  records, addresses and overlaps before target access, even for mass erase.
  The transaction plans against the installed FLM erase-sector map, preserving
  existing bytes in partial sectors and gaps. Before reading a sector to
  preserve its contents, it runs CMSIS `Init(3)` to configure flash for reading.
  Each touched sector is erased and programmed once; when verification is
  enabled, the complete reconstructed sector is verified.
  The target stays halted throughout the transaction and is reset and resumed
  on success (RAM image data is resumed without another reset). After an erase
  attempt, a failure leaves it halted when SWD permits and reports attempted
  or possibly changed ranges and the target state when known. A lost connection
  can leave the target state unknown. This is not power-loss atomicity.
  Explicit mass erase discards existing flash data.
- `flash_stream(addr, total_len, port=3333, chunk=4096, verify=True, verify_region=None) -> {ok, addr, bytes, err, programmed, erase_start, erase_len, erase_complete, state}`
  Open a short-lived TCP receiver on `port`; the host connects and streams the
  image straight into a pod RAM buffer that is erased-once then programmed and
  verified chunk by chunk. If `verify_region` is `(start, length, source_crc)`,
  verification also compares the whole region's CRC before the final reset and
  returns it as `verify_crc`. `verify=False` disables both checks. Nothing is
  written to the pod filesystem. This is a lower-level API, not the default
  `Pod.flash_dut` image path.
- `flash_file(addr, path, verify=True) -> {ok, addr, bytes, ms}`
  Program from a pod-resident file in bounded chunks. Use when the image is
  already on the pod; otherwise prefer `flash_stream` (no filesystem).
  Every FLM operation (`flash_stream`, `flash_file`, `erase_all`) starts with a
  reset-and-halt (reset vector catch; the fallbacks are under "Silent debug
  port" below) so the algorithm's `Init` runs on a core
  fresh out of reset, before the DUT's application can arm a watchdog or touch
  peripherals. On success the DUT is reset and resumed. On a failure after flash
  was touched, the core is left halted after a reset (the half-written
  image is not booted); `state` is `{halted, swd}`, where `swd` is `ok` or the
  error from the reset-and-halt attempt. `bytes` is the count actually
  programmed; `erase_start`/`erase_len` give the erased range (partial if
  `erase_complete` is false). Recover with `dut_reset` or re-flash.
- `flash_crc(addr, length, clkdiv=16) -> {ok, crc, addr, length, err}` - CRC32 of a
  flash region read back over SWD (MEM-AP block reads, never held whole in RAM).
  A standalone diagnostic; unlike stream verification, it does not configure
  the target's flash mapping with the CMSIS algorithm. `Pod.flash_dut` verifies
  complete reconstructed sectors while the algorithm has the target configured,
  before resetting and resuming it. See `troubleshooting.md` Cause 3 for symptoms
  of a flash hole.

The flashing operations run the generic CMSIS-FLM algorithm in target SRAM
(`flm`, see "Generic CMSIS-FLM flashing" below), validated on the nRF52840.
- `dump_stream(addr, length, port=3334) -> {ok, addr, bytes, err}`
  Open a short-lived TCP sender on `port`; reads the target in bounded blocks
  and streams them to the host. The only path that returns target contents.
- `reset(mode="sysreset") -> {ok, mode}` - `sysreset` resets and runs.
- `reset(mode="halt") -> {ok, mode, halt}` - resets and halts the core. `halt` says
  how: `vector` (the reset vector catch fired, core at its first instruction),
  `nrst_race` (caught by the nRST pulse-and-race path, just after a reset) or
  `in_place` (the part ignored the vector catch for 150 ms, so the core was halted
  wherever it was, possibly mid-boot). `gdb_serve` returns the same `halt` value
  (`None` when `reset_halt` is off).
- Transfers answered with SWD WAIT are retried for up to 50 ms (a cold XIP read, a
  busy flash). After a failed access, `connect` and `resync` write ABORT with
  DAPABORT so a hung AP transaction does not stall the next access. A dead target
  costs up to about 6 s in `flash_file`/`flash_stream`/`erase_all`/`reset(halt)`
  (3 s of port retries plus up to three nRST pulse-and-race attempts, skipped if
  nRST stays low after the first), before the call fails.
- An invalid SWD ACK may conceal a transfer accepted by the target. The pod
  clocks out the possible data phase with SWDIO released, then performs a line
  reset. The triggering operation reports the invalid ACK; it is not replayed.
  The next DAP operation reconnects, including a successful DPIDR read, and
  reinitialises the cached DP SELECT and MEM-AP CSW state before use. If
  reconnect fails, that operation reports the failure.
- Silent debug port. When the port stops answering (a part that ran a bad image,
  or reset its debug pins after the algorithm's `UnInit`), the FLM entry points
  recover in steps. First the line is re-synced and reconnected for up to 3 s
  (the "relink"; `begin_relink` in the diag log). If the port is still silent,
  nRST is pulsed and the pod retries connect-and-halt in a tight loop from the
  release instant (the "nRST race"), up to three attempts of 1 s each. The race
  exists for parts whose reset input also holds the debug logic in reset while
  it is low and drops any armed halt on release, so nothing can be armed
  beforehand. A core caught this way reports `halt: "nrst_race"`, and the
  following reset-and-halt in the same operation is skipped because a second
  reset could lose the halt. The race needs the nRST wire; without it a dead
  target fails after the full wait. Diag records: `nrst_halt`, `nrst_no_halt`,
  `nrst_stuck_low`.
  If SWD drops during the final reset/resume, the pod reconnects for up to 3 s
  and retries that sequence once; a reconnect or retry failure is reported.
- `reset(mode="nrst", hold_ms=None) -> {ok, mode, level, pins}` - pulses the dedicated DUT reset wire
  (pod GP13, `hardware-setup.md` section 5g) instead of going over SWD, so it
  needs no debug session and is the path to try when SWD itself is unavailable:
  target unpowered, wedged, or access-port locked. The pod drives the line
  open-drain, so the **DUT must supply the reset pull-up**; `level` is the line
  after release and a 0 means it stayed low (no DUT pull-up, or the DUT is
  holding its own reset). `pins` is `{nrst, swdio, swclk}`, the input level
  (0/1) of each pin after the pulse; it is a coarse hint only (a live DUT can
  read `swdio` 0), not a verdict on the SWD link. `hold_ms` is the low time, a
  whole number of ms in 1..5000 (default 50); any other value, or `hold_ms` with
  another mode, raises `ValueError` on the host and on the pod. From the host:
  `pod dut reset <label> --mode nrst --hold-ms 200` or the `dut_reset` MCP tool's
  `hold_ms`. A target whose reset input is a POR-style line can need a longer
  hold than 50 ms. Implemented in `annealage_pod.debug.nrst`, which also
  exposes `park()` / `assert_reset()` / `release()` / `pulse()` for finer control.

  `nrst.park()` runs from `netboot.main()` at boot and is not optional: an
  RP2350 pad powers up with its internal pull-down enabled, so an unconfigured
  GP13 actively pulls the DUT's reset line down and can hold a DUT in reset from
  power-on. Parking is what makes "nobody is using nRST" mean inert.
- `close() -> {ok}` - resume the target and drop the cached session.
- `swd_trace(action="sysreset", pins=(14, 15), rate=12500000, depth=320000,
  sm_id=1, port=3337) -> {ok, err, action, port, events, detection, ...}` -
  brackets one SWD operation with a logic-analyser trace of the SWD lines
  (DEF-001). Starts the LA on PIO0 (input-only sampling of `pins` while PIO1
  drives them), runs the action through the cached session, streams the packed
  samples over TCP `port` in the `la_stream` wire format, and returns the
  diaglog events since the trace mark. `action` is `sysreset`, `halt`, or
  `info` (DPIDR/CPUID reads only). Inside the trace, `swd_pio.trace_armed`
  arms a detection record: the first invalid ACK is captured at detection
  (request byte, raw ACK bits, retry count) before `_recover_invalid_ack`
  drains the line; `detection` is that record or None. Off by default: nothing
  captures unless this entry point is called. Host surface: `pod bench
  swd-trace` / `bench_swd_trace`. User guide: `swd-trace.md`; design:
  `plan/swd-trace.md`.

Single-shot register/memory peek-poke (the host `read_reg`/`write_reg`/
`read_mem`/`write_mem` and their MCP/CLI tools drive these). Unlike `gdb_serve`,
these never auto-resume, so a `halt()` holds across calls until `resume()`:

- `halt() -> {ok, halted, dhcsr}` / `resume() -> {ok, halted}` - hold/release the
  core. Required around register access; `halt()` freezes the DUT (incl. its USB).
- `read_reg(regsel) -> {ok, regsel, value}` / `write_reg(regsel, value) -> {ok, ...}`
  Core register access (regsel 0..18: R0..R12, SP=13, LR=14, PC=15, xPSR=16,
  MSP=17, PSP=18). The core must be halted first - a running core returns
  `{ok: False}` (registers go through the debug DCRSR/DCRDR, which need a halt).
- `read_mem(addr, length) -> {ok, addr, length, hex}` (length <= 4096) - a live
  MEM-AP read; works halted or running. For bulk dumps use `dump_stream`.
- `write_mem(addr, hex, protect=None) -> {ok, addr, length}` - a live MEM-AP
  write to RAM / peripherals. `protect` is a list of `[lo, hi)` write-protected
  ranges the host supplies from the declared DUT flash geometry plus the
  Cortex-M code-region floor (see `registry.dut_protect_ranges`); a write
  overlapping one is refused. Without `protect` (a direct REPL caller) it falls
  back to the code-region backstop - everything below `0x20000000`, the
  architectural Cortex-M SRAM base, is flash/ROM and not word-writable. Flash
  programming proper goes through `flash_stream`/`flash_file` where available.
  The aligned/unaligned access is shared with `dbgsrv`.

### Recovering a wedged DUT (do this before a power-cycle)

When the DUT is unresponsive or suspected wedged - hung firmware, a stuck
peripheral, or a `soft_reset` that left its USB/serial enumerated-but-dead - the
first thing to try is a **SWD system reset through the pod**: `ops.reset()` /
`pod dut reset <label>` / the `dut_reset` MCP tool. SYSRESETREQ re-inits the core
*and* peripherals (including the USB controller), so a target whose USB-CDC/REPL
wedged re-enumerates cleanly with no physical replug or power-cycle. Use
`mode="halt"` to reset and halt instead of running (the result's `halt` says
whether the core is at the reset vector or was halted in place).
Only fall back to a physical power-cycle if the reset itself errors (e.g. SWD not
connected). Validated: an nRF52840 whose USB-CDC REPL hung after a `machine.soft_reset()`
came straight back after `ops.reset(mode="sysreset")` (a soft reset only re-inits
the VM; the full system reset is what re-cycles USB).

Driving it from the host REPL (USB-CDC for development):

```bash
DEV=/dev/serial/by-id/usb-MicroPython_Board_in_FS_mode_<serial>-if00
mpremote connect "$DEV" resume exec "import annealage_pod.debug.ops as o; print(o.info())"
# -> {'part': 337984, 'flash_kb': 1024, 'ram_kb': 256, 'dpidr': 731911287, 'cpuid': 1091551809}
```

`flash_image_stream` / `flash_stream` / `dump_stream` need a host on the other
end of the TCP port, so they are normally invoked through `Pod.flash_dut` /
`Pod.read_dut` rather than a bare `exec` (which would block at `accept`).

`dump_stream` is paced by SWD MEM-AP reads: about 20 KiB/s, so 8 MiB takes about
7 minutes through `pod dut mem <label> <addr> <len> --out FILE` (the CLI blocks
until done). The MCP `dut_mem` tool cannot block that long: the MCP client drops
a tool call after its request timeout (30 s by default; `timeout` in the MCP
server config or `OMP_MCP_TIMEOUT_MS`). An `out_path` read above 256 KiB
(262144 bytes, about 13 s) therefore runs as a background job on the host.
`dut_mem` returns `{job, status: "running", bytes_written, length, out_path}`
at once, and `dut_mem(label, job=<id>)` polls it until `status` is `done` or
`failed` (`bytes_written` shows progress; a short read is `failed`). One job per
label runs at a time, and it holds the pod's REPL slot while it runs.

## Lower-level API (advanced / bring-up)

```python
import annealage_pod.debug.swd_dap as dap
dp = dap.DebugPort(swdio=14, swclk=15, sm_id=4)   # clkdiv default 16
dp.connect()                                       # line reset + DPIDR + power-up
ap = dap.MEMAP(dp)
cm = dap.CortexM(ap)
cm.halt()
print(hex(ap.read32(0xE000ED00)))                  # CPUID
words = ap.read_block32(0x10000000, 16)            # block read, TAR auto-increment
cm.resume()
```

Flashing goes through `flm.FLMFlasher` against a CMSIS algorithm dict; see
"Generic CMSIS-FLM flashing" below for the driving example.

## Throughput

On the nRF52840 at 9.375 MHz: program ~2900 words/s, block read/verify ~7800
words/s, end-to-end program+verify ~2246 words/s (8.77 KB/s). The write path is
the bound; reads were the original bottleneck until `read_drw_block` was inlined.

## Generic CMSIS-FLM flashing

The generic path runs a standard CMSIS flash algorithm on the target and works
for any chip with a CMSIS pack. `flm.FLMFlasher` takes an `algo` dict (the blob,
entry points, `begin_data`/`begin_stack`/`static_base`, flash geometry,
`page_size`, and the erase-sector map) sourced from the target's CMSIS Device
Family Pack.

The pod carries no algorithms of its own. The host extracts one from the
target's pack on demand and installs it with `ops.set_flm_algo(algo)`, which
holds it for the VM lifetime; `ops.flm_algo_info()` reports what is installed
without echoing the blob back. `ops.erase_all` / `ops.flash_file` /
`ops.flash_stream` / `ops.flash_image_stream` raise if nothing is installed yet.

The image is shipped in base64 chunks via `ops.stage_flm_blob()` rather than as
one source literal, since a vendor algorithm runs to tens of KB and the pod
would otherwise hold the source text, the decoded bytes and the compiled code
at once.

Host side, `pod.cmsis_pack` resolves the pack (explicit path, then the local
cache, then an opt-in download from the vendor index) and `pod.flm` parses the
`.FLM` - an ELF32 ARM image whose `PrgCode`/`PrgData` sections become the blob,
whose symbols give the entry points, and whose `DevDscr` holds the
`FlashDevice` struct with the geometry and sector map. From the CLI:

```
pod flm <label>                          # what the pod has installed
pod flm <label> --device nRF52840_xxAA   # resolve from the pack cache + install
pod flm <label> --algorithm MIMXRT105x_QuadSPI_4KB_SEC   # pick one by .FLM stem
pod flm <label> --pack /path/to/x.pack   # or from an explicit pack
pod dut flash <label> fw.hex              # installs automatically if needed
```

The device name defaults to the DUT's declared `target_family` in the registry.
Packs are cached in `$ANNEALAGE_POD_PACK_CACHE` (default
`~/.cache/annealage-pod/cmsis-packs`).

Without a name the pack's default algorithm is used, or the one covering an
address when a flash targets a sub-region like the nRF UICR. That default suits
the vendor's evaluation board, which isn't always the board on the bench: the
i.MX RT1052 pack defaults to HyperFlash, while the Seeed Arch Mix carries QSPI
NOR. Declare the right one once with `pod dut identify <label> --adopt
--dut-flash-algorithm MIMXRT105x_QuadSPI_4KB_SEC` and flash/erase use it. The
pod reports the installed algorithm's name, so one left over from an earlier
session is replaced rather than run against the wrong flash. An unknown name is
an error listing the device's algorithms.

`page_size` is the *program* granularity (`FlashDevice.szPage`); erase
granularity comes from the `sectors` map, a list of `(offset_from_flash_base,
sector_size)` entries where each applies until the next one's offset. Omitting
it means uniform sectors of `page_size` (correct for the nRF52, wrong for parts
like the STM32F4 whose sectors run 16K/64K/128K).

Each operation re-uploads the algorithm once (`FLMFlasher.reload()`) because
every operation ends by resuming the DUT, which then runs its own firmware over
the load region. Within an operation `load()` is a no-op, so a multi-page
program does not re-upload per page.

Driving it directly once you have an `algo` dict for the target:

```python
import annealage_pod.debug.swd_dap as dap, annealage_pod.debug.flm as flm
dp = dap.DebugPort(swdio=14, swclk=15, sm_id=4); dp.connect()
ap = dap.MEMAP(dp); cm = dap.CortexM(ap)
f = flm.FLMFlasher(ap, cm, algo)  # algo: a CMSIS-FLM algo dict for the target
f.program(0x000FF000, open("img.bin", "rb").read(), erase=True, verify=True)
```

The runner loads the blob into target SRAM, then for each entry point sets the
call frame (R0..R3 args, R9 = static_base, SP = begin_stack, LR = the blob's
BKPT trampoline, PC = entry, xPSR Thumb) and resumes **with interrupts masked**
(`C_MASKINTS`, set while halted then held across the resume; otherwise an
interrupt vectors into the target's firmware and the algo never returns).
Validated on the nRF52840 (FLM erase+program+verify, ~570 ms / 1 KB).

## GDB debugging through the pod (Phase 3)

A host `arm-none-eabi-gdb` debugs a DUT through the pod. Architecture is hybrid:
the pod runs a small, stateless **binary debug-command server** (`dbgsrv`, port
3335, alongside flash 3333 / dump 3334) exposing read/write register, read/write
memory, halt/step/continue, reset, breakpoint set/clear, and an interruptible
`RESUME_WAIT`; a host-side **GDB RSP translator** (`pod.gdbserver`) speaks the
gdb remote protocol to gdb and the binary protocol to the pod. All RSP state,
`target.xml`, the Cortex-M register map and software-breakpoint bookkeeping live
on the host (CPython), so the pod code stays small and the link cost is one
round-trip per gdb operation (gdb's `g`/`m` batch into single commands).

Hardware breakpoints use the Cortex-M FPB (`CortexM.set_breakpoint` /
`clear_breakpoint` in `swd_dap.py`). Ctrl-C interrupt is carried as a framed
flag on the `RESUME_WAIT` re-arm (no out-of-band byte), so a continue is
interruptible within one wait-window without corrupting the wire framing.

Data watchpoints use the Cortex-M DWT. gdb's watchpoint packets map to DWT
comparator FUNCTION codes: `Z2` (write watchpoint) -> FUNCTION 6, `Z3` (read
watchpoint) -> FUNCTION 5, `Z4` (access watchpoint) -> FUNCTION 7. The RSP
translator issues `dbgsrv` `OP_WATCH_SET` / `OP_WATCH_CLEAR`, which drive
`swd_dap.DWT` to program / free a comparator. Comparators are cleared on session
teardown alongside the FPB. Validated on the nRF52840.

Usage:

```bash
pod dut gdb lab1 --listen-port 5005      # starts the pod dbgsrv + a local RSP listener
# then, in another shell:
arm-none-eabi-gdb -q firmware.elf \
    -ex 'target extended-remote 127.0.0.1:5005' \
    -ex 'hbreak main' -ex 'continue'
```

`pod dut gdb` reset-halts the DUT by default (`--no-reset-halt` to attach to a
running target). The session leaves the DUT in a defined state on exit (FPB
cleared) on every path including disconnect. There is also a `gdb` MCP tool.

Validated on the nRF52840: connect + reset-halt, read registers and memory,
set an FPB hardware breakpoint that hits, backtrace, single-step, and continue,
through the pod over Wi-Fi.

## Debug log (pod side)

`annealage_pod.diaglog` keeps a 256-entry RAM ring of text events. `swd_dap` logs every `TransferError` (identical consecutive events collapse into `repeat n=N`), `flm` logs every algorithm call (pc, r0, r1, return code, ms) and `ops` logs operation start, erase range and the end state. The ring survives a reader disconnect, not a pod reset (the boot id in the header changes). It is always on.

`flm._call` reads DHCSR before resuming the algorithm (the read clears `S_RESET_ST`), then fails the call with `target reset during algo call` if the bit is set while polling. A watchdog or brown-out reset mid-algorithm is reported as that, not as a later SWD ack error.

The listener (`LOG_PORT` in `config.py`, default 8268, `log-port` in the mDNS TXT record) accepts one reader and drains the ring without blocking. `flash_stream` and each algorithm call also call `diaglog.drain()`, because a synchronous operation holds the event loop and the listener task cannot run during it. A reader that cannot keep up sees `# dropped N` and never slows the operation. A failed FLM operation also returns the last 20 events in `state.log`.

## Debug log (host side)

The pod serves its debug log on a separate TCP listener (`log-port` in the mDNS TXT record, default 8268), so it can be read while the REPL is held or wedged. One reader at a time: a second connect gets `# busy` and is closed. On connect the pod sends a `# annealage-pod-log v1 boot=<id> now_ms=<ticks_ms>` header, replays its RAM ring, then streams live lines. Event lines are `<seq> <ms> <tag> k=v ...`; `# dropped <N>` marks a gap; other `#` lines are meta. The ring survives a reader disconnect but not a pod reset, which shows as a new boot id.

The host reads it with `pod.podlog.PodLogCapture`, which writes every line to `<label>-<UTC timestamp>.log` under `$ANNEALAGE_POD_LOG_DIR` (default `~/.cache/annealage-pod/logs`) and keeps the last lines in memory. It never raises into its caller: a pod with no listener, an unreachable pod or a busy listener leaves `capture.error` set. It reconnects after a disconnect (skipping events already seen) and notes a boot id change in the file.

- `pod dut flash` / `pod dut erase` (and `dut_flash` / `dut_erase`, `Pod.flash_dut` / `Pod.erase_dut`) capture the log while they run. The result gains `log_file`; a failed result also gains `log_tail` (the last 40 lines) and, when the listener could not be read, `log_error`. Opt out with `--no-log` / `capture_log=false`.
- `pod log <label> [--seconds N] [--follow] [--out FILE] [--tail N]` prints the backlog and exits once the stream has been idle for 1 s; `--follow` streams until Ctrl-C.
- `pod_log(label, seconds=2, max_lines=200)` returns `{lines, dropped, boot, error, log_file}`.

## Limitations

- Flashing: the generic CMSIS-FLM path works, validated on the nRF52840. It is
  the only flash backend (see `docs/pod/plan/cmsis-flash-completion.md`);
  RP-native (bootrom) flashing is not built and needs an RP DUT wired to
  validate. Other CMSIS-FLM targets resolve an `algo` dict from that part's
  CMSIS Device Family Pack via the host-side on-demand pack lookup
  (`pod.cmsis_pack`), but need validation on that silicon - it has only run
  against the nRF52840.
- The nRF52840's 8 MHz SWDCLK maximum rules out `clkdiv=8`, whose write clock
  is 9.375 MHz.
- `resume` + editing PIO modules accumulates PIO instruction memory; clear with
  `rp2.PIO(1).remove_program()` or a soft reset (see `dev-notes.md`).
