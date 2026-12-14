# SWD line trace: seeing the wire when SWD misbehaves

`pod bench swd-trace` / the `bench_swd_trace` MCP tool capture what is actually on
the SWD wires (pod GP14 SWDIO, GP15 SWCLK) around one SWD operation, and record the
first invalid ACK at its detection point, before the pod's recovery code touches the
line. Use it when SWD results do not match what the debug stack reports: intermittent
`ack=7`, unexpected faults during reset or reconnect, flash-algorithm failures whose
wire behaviour is unclear, or when checking that a new SWD routine or flash algorithm
frames transfers the way the ADIv5 spec expects.

It is off by default. Nothing captures unless you invoke it, and invoking it changes
no existing behaviour: reads, writes, resets and flashing all run exactly as before
when no trace is armed.

## Why it exists

When an SWD transfer returns a bad ACK, the pod's normal error path drains the
possible data phase and performs a line reset before it logs anything. The log
therefore describes the line after recovery, not at the moment of the failure. The
original intermittent `ack=7` on pod-b ([DEF-001](../../context/defects/DEF-001-initial-swd-ack7.md))
could not be attributed this way:
six resets reproduced the symptom, but no waveform existed for any of them.

The trace fixes that. It starts a logic-analyser capture on PIO0, runs one SWD
operation, stops the capture, and ships the samples to the host. Two pieces of
evidence come back with it:

- **A VCD waveform** of SWDIO and SWCLK covering the whole operation, openable in
  GTKWave, PulseView or sigrok.
- **A detection record**: while the trace runs, the first invalid ACK is captured
  at detection, before recovery. It carries the operation (read/write), the
  request address, the request byte, the raw ACK bits and the retry count. A clean
  run returns `detection: None`.

## What it can and cannot show

The waveform separates the hypotheses that a bare `ack=7` cannot:

| Observation in the trace | Points at |
|---|---|
| Target drives `111` in the ACK window | Target-side silence: debug port not answering (reset, power, or the port itself) |
| SWDIO quiet or held high by the pull-up through the window | No target response; also consistent with a dead or unpowered target |
| Request or data phases misaligned against SWCLK | Host-side framing or sampling: wrong turnaround, clock polarity, or drive timing |
| Clean request, clean ACK, wrong data | Target-side data or parity problem, not a transport failure |

It is digital evidence only. Clean-looking edges do not rule out analogue causes
(ringing, supply dips); those need a voltage probe and are out of scope here.

There is no pre-trigger history: the capture starts when the trace starts, not when
an error appears. That is sufficient because arming and the operation run inside one
REPL command, so the latency between them is sub-millisecond.

## Using it

### Prerequisites

The pod firmware must carry the trace modules. Deploy the package as described in
[debug-stack.md](debug-stack.md) section "Deployment" (copy `annealage_pod` to the
pod's `/lib`). The host tooling (`pod` CLI, MCP server) must be current; the trace
client method and MCP tool ship with it.

### CLI

```
pod bench swd-trace <label> [--action sysreset|halt|info] [--pins 14-15]
                    [--rate 12.5e6] [--depth 320000] [--sm-id 1] [--out swd-trace.vcd]
```

| Flag | Default | Meaning |
|---|---|---|
| `--action` | `sysreset` | The SWD operation to bracket: `sysreset` (SYSRESETREQ and resume), `halt` (reset and halt), `info` (DPIDR/CPUID reads only, the mildest option) |
| `--pins` | `14-15` | Contiguous GPIOs traced. `14-15` is SWDIO/SWCLK; `13-15` adds nRST as a third channel (a control: a normal SYSRESETREQ does not pulse GP13) |
| `--rate` | `12.5e6` | LA sample rate in Hz |
| `--depth` | `320000` | Samples requested; the buffer caps at 20000 words (80 KB), so width 2 stops at 320000 samples |
| `--sm-id` | `1` | PIO0 state machine. Default 1 because sm0 is the SPI target's home; sm1 keeps both resident |
| `--out` | `swd-trace.vcd` | Output VCD path |

Example, reproducing a reset reconnect with the trace on:

```
pod bench swd-trace pod-b --action sysreset --out reset-trace.vcd
```

The command prints a dict. The fields that matter for diagnosis:

- `ok`, `complete`: the capture ran to its word count.
- `events`: the pod's diaglog lines since the trace started (SYSRESETREQ write
  begin/end, reconnect begin/end), with their sequence numbers.
- `detection`: the detection-time record, or `None` when no invalid ACK occurred.
- `rate`, `words`, `samples`: the actual capture geometry.

### MCP

`bench_swd_trace` mirrors the CLI: `label` (required), then `action`, `pins`
(`[first, last]`), `rate`, `depth`, `out_path`, `sm_id`. It is an instrument
operation, so it lives in the `bench_` namespace even though its default action
resets the DUT.

### Python client

```python
pod = Pod.from_entry(entry)
r = pod.swd_trace(action="sysreset", pins=(14, 15), out_path="trace.vcd")
# r: {ok, out_path, width, rate, clkdiv, words, complete, samples,
#     events, detection, action}
```

### Directly on the pod

`annealage_pod.debug.ops.swd_trace(action, pins, rate, depth, sm_id, port,
accept_timeout)` is the on-pod entry point; the host methods above are thin
wrappers over it. It streams samples over TCP port 3337 (3333-3336 are flash,
dump, LA and GDB) in the `la_stream` wire format: a 16-byte little-endian header
(words, width, clkdiv, complete) then the packed samples.

## Reading the result

### The detection record

When an invalid ACK occurs inside the traced operation, `detection` holds:

```python
{'op': 'read', 'addr': 0, 'req': 165, 'ack': 7, 'raw': 7, 'retries': 1}
```

- `op` / `addr`: which transfer failed (e.g. `read` of DP address 0, the DPIDR).
- `req`: the request byte as sent, LSB-first framing. `165` = `0xA5`, the DPIDR
  read request.
- `ack` / `raw`: the observed ACK value and the raw sampled bits.
- `retries`: how many times the transfer was retried before the invalid ACK.

This is captured at detection, before `_recover_invalid_ack` drains the line, so
it describes the wire at the failure instant. Only the first invalid ACK in a
trace is recorded.

A caveat when reading raw waveforms: do not scan the VCD for an `ack=7` bit
pattern by hand. A line reset drives SWDIO high for 50+ clocks, and a naive scan
finds `111` inside that run and reports false ACK failures. The detection record
samples only at genuine request boundaries; trust it, not a raw bit search.

### The VCD

Open `swd-trace.vcd` in GTKWave or PulseView. Channels are named `SWDIO`,
`SWCLK` for the default pins, or `NRST`, `SWDIO`, `SWCLK` for `13-15`. A SWD
frame on the wire is: request (8 bits, LSB-first), turnaround, ACK (3 bits), then
for a read: 32 data bits + parity + turnaround; for a write: data + parity +
turnaround. The pod's PIO samples input bits late in the SWCLK-high plateau, so
read SWDIO against the rising edge with a little setup margin.

### Sizing the window

The capture buffer is 20000 words (80 KB). At width 2 that is 320000 samples:

| Rate | Window at width 2 | Use |
|---|---|---|
| 12.5 MHz (default) | ~25.6 ms | General use; covers a SYSRESETREQ write plus the first ~16 ms of reconnect, where the historical ack=7 landed |
| 25 MHz | ~12.8 ms | Tighter timing resolution when the operation is known to be short |

Width 3 (`--pins 13-15`) gives 20000 words x 32 bits // 3 = ~213000 samples, so
the window drops from ~25.6 ms to ~17 ms at 12.5 MHz. Use it only when the nRST
channel matters more than window length. The pod reports the actual rate and word
count in the result, so coverage is always verifiable after the fact. If the
operation of interest lands outside the window, raise the rate or shorten what the
operation does before it (the trace starts sampling before the action runs).

## Interaction with the rest of the pod

- **Arbiter**: the trace claims PIO0 sm1 under the owner name `swd-trace`. A
  plain LA capture on the same SM while a trace holds it is refused
  (`PioConflict`), and vice versa. The SPI target on sm0 and Wi-Fi on PIO2 are
  unaffected; hardware-validated coexistence is recorded in
  [logic-analyser.md](logic-analyser.md) checklist item 9 and DEF-001.
- **SWD session**: the trace runs through the cached debug session. PIO0 (LA) and
  PIO1 (SWD) are independent blocks, so the session survives the trace; a trace
  does not close or resume anything beyond what its `action` does.
- **REPL slot**: the pod's REPL has one slot. A trace holds it for the duration of
  the operation (hundreds of milliseconds); a busy pod reports busy rather than
  wedging, per the usual guard behaviour.
- **Detection hook**: `swd_pio.trace_armed` is the only state the trace touches
  outside the LA. It is disarmed before and after every trace, including on error
  paths, so a crashed trace cannot leave reads and writes recording.

## Validation status

Hardware-validated on pod-b (Waveshare RP2350B-Plus-W) with a Seeed Arch Mix
(MIMXRT1052) DUT on 2026-12-15:

- The `info` trace decoded a live DPIDR read bit-for-bit (request `0xA5`, ACK OK,
  data `0x0bd11477`, parity correct), proving PIO0 can sample GP14/15 while PIO1
  drives them.
- The detection record was verified with a stubbed invalid-ACK read: armed, it
  records the request byte, raw ACK bits and retry count; disarmed, nothing.
- Coexistence and teardown: the trace ran with the SPI target resident on PIO0
  sm0 and Wi-Fi live; the arbiter refused a conflicting LA, and no claims or armed
  state remained afterwards.

The intermittent ack=7 itself did not recur during the validation batch; the
instrument is proven, the root cause is still open (DEF-001). The design rationale
and the phased plan live in [plan/swd-trace.md](plan/swd-trace.md); the on-pod API
entry is documented in [debug-stack.md](debug-stack.md).