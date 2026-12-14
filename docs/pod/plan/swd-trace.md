# RP2350 pod: SWD line trace (reusable, off by default)

Cross-cutting plan. Source: DEF-001
(`context/defects/DEF-001-initial-swd-ack7.md`). The 2026-12-14 bounded
reproduction hit `read_dp 0x0: ack=7` on all six reset reconnects, including
two reset-only controls, but no waveform exists for any of them, and `swd_err`
is logged after `_recover_invalid_ack` has already drained the line, so the
pod's own log cannot say what was on the wire at detection. This plan adds a
reusable capture that brackets a chosen SWD operation with a logic-analyser
trace of the SWD lines themselves, on the existing wiring, with no resident
tracing and no automatic capture on error.

## What the trace can and cannot decide

The pod drives SWDIO GP14 / SWCLK GP15 from PIO1; the LA samples GPIO inputs on
PIO0. Input-only sampling of pins another SM drives is the same mechanism the
SPI cross-check validated (`spi-la-concurrency.md`): multiple state machines
may read a GPIO that one of them drives. Sampling GP14/15 from PIO0 while PIO1
keeps driving them is legal but not yet hardware-validated on this rig;
Phase 4 is that gate.

A captured waveform separates the two live hypotheses for ack=7:

- Target side: the target genuinely drives `111` in the ACK window
  (debug-port silence / reset hypotheses).
- Host side: the line is quiet or held by the pull-up through the window, or
  the request/turnaround phases are misaligned (framing / sampling
  hypotheses).

It cannot see analogue causes (ringing, supply dips) behind clean-looking
edges; those need a voltage probe. DEF-001 stays open until then.

## Phase 1: firmware, non-blocking LA lifecycle + `swd_trace` op

1. `logic_analyser.py`: split `capture()` into `start()` (build program and
   DMA, activate, no wait) and `finish()` (bounded wait, return the result
   dict). `capture()` stays start+finish so `la_capture`/`la_stream` are
   unchanged. Teardown is unchanged: per-program `remove_program`, never the
   no-arg block wipe (SPI-target co-tenant).

2. `ops.swd_trace(action="sysreset", pins=(14, 15), rate=12_500_000,
   depth=320000, sm_id=1, caller=None)`, wrapped in `@_guarded('swd-trace')`
   so a second caller is refused and holder attribution names the tracer. It
   uses the cached session objects directly (not other `ops` entry points, so
   the guard is not re-entered):

   - claim PIO0 sm1 through the arbiter under owner name `"swd-trace"` (a
     distinct owner, so a concurrent plain LA capture on the same SM is
     refused, not silently shared);
   - mark the diaglog seq;
   - start the LA input-only over `pins` (default GP14-15, width 2);
   - run the action: `info` (DPIDR/CPUID reads), `sysreset`
     (`cm.sysreset()` + resume) or `halt` (reset-and-halt path);
   - wait for DMA within the existing bounded budget; the op's own error
     (e.g. an invalid ACK) is captured, not raised past the release: SM
     stopped, program removed, claim released on every path;
   - return `{ok, action, events (diaglog lines with seq >= mark), error, ...}`
     and stream the packed samples over the `la_stream`-style TCP wire on
     port 3337 (3333-3336 are flash, dump, la and gdb).

   Window sizing: width 2 gives 20000 words = 320000 samples; at 12.5 MHz
   that is ~25.6 ms, covering the AIRCR write (~5 ms) through the first ~16 ms
   of reconnect, where the historical ack=7 landed (4 ms into reconnect, per
   DEF-001). The result reports the actual rate and window so the host can
   state coverage. `pins=(13, 15)` (width 3) adds nRST for ruling out the
   reset wire, at the cost of window length (~16 ms); the normal SYSRESETREQ
   path does not pulse GP13, so this is a control, not the trigger.

3. Detection-time record, off by default: a module flag in `swd_pio`
   (`trace_armed = False`). While armed, `read()`/`write()` record the first
   invalid ACK's request byte, raw ACK bits and retry count in a module record
   that `swd_trace` includes in its result and diaglog; cleared on arm and
   disarm. With the flag off (every existing caller) event content and
   behaviour do not change.

Phase 1 gate: `mpy-cross` compiles the touched modules (with
`-march=armv7emsp` for `swd_pio.py`) and the pod-side unit tests pass.

## Phase 2: host, `pod bench swd-trace` + `bench_swd_trace`

4. `client.py`: `Pod.swd_trace(...)` mirrors `logic_analyse`: a worker thread
   execs the on-pod command while the host connects to port 3337, receives the
   header + packed words, and decodes to VCD with `vcd.py` (channels
   `SWDIO,SWCLK`, or `NRST,SWDIO,SWCLK` for pins 13-15). Returns
   `{ok, out_path, rate, depth, complete, events, error}`.

5. CLI: `pod bench swd-trace <label> [--action sysreset|halt|info]
   [--pins 13-15] [--rate HZ] [--depth N] [--sm-id N] [--out trace.vcd]`,
   routed through `_instruments_pod` like the other bench commands.

6. MCP: `bench_swd_trace` with the same fields; `EXPECTED_TOOLS` in
   `test_mcp_surface.py` goes 30 to 31. Namespace is `bench_`, not `dut_`:
   the capture is an LA/instrument operation even though the default action is
   a DUT reset (`mcp-surface.md` puts instruments under bench).

Off by default, concretely: no default path changes (`la_capture`,
`la_stream`, flash, reset all keep their current behaviour); the detection
hook stays disarmed outside a trace; nothing captures on error or on a
schedule; both new entry points must be invoked explicitly. The single-client
REPL contract applies: a trace holds the REPL slot for its op (hundreds of ms),
and a busy pod reports busy rather than wedging.

Phase 2 gate: host tests green, including the command-builder test mirroring
`_la_stream_cmd` and the MCP surface count.

## Phase 3: docs

`debug-stack.md` (the `ops` API entry and the detection record),
`logic-analyser.md` (the non-blocking lifecycle and a new hardware-checklist
item), `src/host/README.md` (CLI + MCP rows), `plan/overview.md` (this plan,
already indexed), DEF-001 (link from Next steps, added with this plan).

## Phase 4: hardware gates (pod-b + Arch Mix, fixture owner coordination)

1. Cross-PIO sampling: with a live SWD session, run the trace with
   `action=info`; the VCD must decode the DPIDR read's request and ACK phases
   correctly. This is the known-good control in the same session and the
   validation that PIO0 can sample GP14/15 while PIO1 drives them; it becomes
   a `logic-analyser.md` checklist item.
2. Reproduction capture: `action=sysreset` reproduces the ACK (6/6
   historically); the VCD shows the ACK window; the failing reconnect is
   compared against the good read from gate 1 in the same session.
3. Coexistence and teardown: the trace runs with the SPI target resident
   (PIO0 sm0) and Wi-Fi live; afterwards the arbiter shows no claim, PIO0 is
   idle, and a plain LA capture still works.
4. Record waveform, events and detection-time record in DEF-001, including
   any failed attempts.

### Phase 4 results (2026-12-15, pod-b + Arch Mix)

Gates 1 and 3 passed; gate 2 did not reproduce. Recorded in DEF-001 with the
waveforms under `~/.cache/annealage-pod/recovery/20261215-swd-trace-gate/`.

1. **Cross-PIO sampling: validated.** `action=info` at 12.5 MHz decoded the
   DPIDR read bit-for-bit (request `0xA5`, ACK `001` OK, data `0x0bd11477`
   matching the target, parity correct). Marked as checklist item 9 in
   `logic-analyser.md`. A 25 MHz attempt oversampled SWCLK but the window was too
   short to catch the connect; 12.5 MHz gives the ~16 ms window the plan sized.
2. **Reproduction: not reproduced this batch.** Six `action=sysreset` traces all
   completed with `detection: None`; the intermittent ACK did not recur. Caveat
   recorded: a raw SWDIO bit-pattern scan for `ack=7` gives false positives inside
   the line-reset run of 1s; the armed detection record (sampling only at genuine
   request boundaries) is the authoritative signal. The detection record itself
   was functionally verified with a stubbed ack=7 read.
3. **Coexistence and teardown: validated.** Trace on PIO0 sm1 with the SPI target
   resident on sm0 and Wi-Fi live; the arbiter refused a plain LA on the held sm0
   (`PioConflict`), sm1 LA worked, the SPI target stayed up, and no `swd-trace`
   claim or armed flag remained afterwards.
4. DUT state preserved (no mass erase, LittleFS intact); fixture released and the
   owner notified.

## Limits and scope

- Digital evidence only. A trace showing the target driving `111` rules in
  target-side silence; a quiet line or host-side misalignment points at
  framing/sampling. Clean-looking edges do not rule out analogue causes.
- No pre-trigger history (post-trigger only, per `logic-analyser.md`);
  immediate start suffices because arm-to-op latency is sub-millisecond
  inside one exec.
- Out of scope: resident or automatic tracing, capture on `swd_err`, supply or
  rail measurement (carrier-gated, `carrier-hardware.md`), GDB-path tracing,
  and any change to the invalid-ACK recovery itself.