# DEF-001: Identify the initial intermittent SWD ACK=7

**Date:** 2026-12-12  
**Status:** Ready  
**Assignee:** Unassigned  
**Revision:** `595203c`  
**Discovered during:** Flashing and recovery on pod-b  
**Area:** SWD transport, target debug and flash

## Observed behaviour

Pod-b is a Waveshare RP2350B-Plus-W running MicroPython `v1.29.0-preview.498.gac4f682ccb`. Its DUT is a Seeed Arch Mix (MIMXRT1052DVL5B) running MicroPython `v1.30.0-preview`. During a flash sequence, `read_dp`, `write_dp`, `read_ap` and `write_ap` intermittently reported ACK=7. A recovery attempt after a dual-feed power-cycle failed; the G2 image was subsequently restored.

An ACK of 7 is a sampled `111` protocol result. It does not identify the component that failed. No analogue or digital waveform of the original first failure was captured. The records do not establish whether that failure followed UnInit, SYSRESETREQ, a power event, watchdog reset, an AP/XIP stall or marginal SWD framing or timing. The trigger remains unknown.

A later pod log provides a narrower observation. In `pod-b-20261211T222641.560412Z.log`, lines 250–263, pod uptime in milliseconds records:

| Event | Uptime (ms) |
|---|---:|
| `UnInit(3)` end | 7627460 |
| `sysreset` SYSRESETREQ write begin / end | 7627487 / 7627491 |
| `sysreset` reconnect begin / `read_dp 0x0: ack=7` / end | 7627492 / 7627496 / 7627509 |
| Subsequent `reset_and_halt` SYSRESETREQ write begin / end | 7674606 / 7674609 |
| `reset_and_halt` reconnect begin / `read_dp 0x0: ack=7` / end | 7674610 / 7674614 / 7674626 |

These later ACKs occurred during reset reconnect. They do not establish the cause or sequence of the historical first failure.

## Expected behaviour

SWD operations either complete with valid ACK and parity or report an error without corrupting subsequent framing. The initial physical failure should be attributable to a supported cause, not merely recovered from.

## Root cause analysis

**Incomplete:** the initiating physical cause is unknown. Target reset, power or debug-port silence, watchdog reset, AP/XIP stall and SWD framing or timing remain unproven hypotheses. A high ACK alone cannot distinguish them.

Two transport defects were separately fixed. Commit `6c899e1` fixed missing ACK or parity validation on posted and block reads; `05afddf` fixed the invalid-ACK framing cascade. Software fault injection verified error reporting, line recovery and later reconnection without replaying the failed operation. This was not a physical reproduction and does not establish what caused the first ACK. Commit `4f1bd8b` fixed a distinct ELF shared-sector double-erase bug, not the SWD trigger.

On an invalid ACK, `_recover_invalid_ack` drains the possible data and parity phase and performs a line reset before `swd_err` is logged. The normal error log is therefore post-recovery, not a record of the wire or target state at detection.

Subsequent tests included 1,000 DPIDR reads, 1,000 CPUID reads, 1,000 parity-checked block reads and three reset cycles. The restored G2 firmware CRC was verified as `0x3bb09e01`, along with the I2C fixture. These results do not explain the original failure.

## Next steps

1. Coordinate pod-b access with its owner. Preserve the firmware and filesystem; use a bounded read-only or backed-up scratch-sector reproducer before any destructive test. No mass erase.
2. Pre-arm capture of synchronised SWCLK, SWDIO, nRST and target supply/ground evidence where possible. Record the first invalid ACK at its detection point before recovery, with minimal non-blocking recording that does not perturb wire timing, and retain ordered diagnostic events. Keep the safe drain and line reset intact. Capture relevant DHCSR, DP CTRL/STAT, AP state and reset cause only where safe, without changing target state to collect diagnostics before recording the first error. Label reads obtained after recovery as post-recovery; they do not establish the original state.
3. Use the captured evidence to distinguish target reset, power or debug-port silence from SWD timing/framing and watchdog or XIP stalls. Record the setup, bounds, sequence and results, including failed reproduction attempts.

Tooling for step 2 exists as a plan: [swd-trace.md](../../docs/pod/plan/swd-trace.md), an off-by-default `pod bench swd-trace` / `bench_swd_trace` that brackets a chosen SWD operation with a logic-analyser trace of GP14/15 (no extra wiring).

The tooling is implemented (`pod bench swd-trace` / `bench_swd_trace`, Phases 1-3
of the plan). Phase 4 is the hardware gate on pod-b: validate PIO0 sampling of
GP14/15 with an `action=info` trace, reproduce with `action=sysreset`, and run the
coexistence/teardown checks. This needs pod-b, so coordinate access with its
fixture owner before running; the host package must be redeployed to the pod first
(`docs/pod/debug-stack.md` deployment section).

## Acceptance criteria

- A physical first failure is captured at invalid-ACK detection before recovery, with a pre-armed waveform and enough ordered evidence to identify the trigger and distinguish the relevant alternatives, or evidence explicitly rules out each alternative claimed to be excluded.
- The diagnosis connects the observed signal and target state to the failing SWD transaction; any fix addresses that cause and is checked against a bounded reproduction.
- Firmware and filesystem are preserved or restored and verified. The attempt and evidence are recorded.
- A workaround, retry or injected ACK alone does not count as a root cause. If the physical failure cannot be reproduced, record the attempt and leave this ticket open.

## Key files

- [SWD robustness plan](../../docs/pod/plan/swd-robustness.md): related reset and diagnostics workstreams.
- [SWD DAP](../../src/mpy/annealage_pod/debug/swd_dap.py#L170-L212): DP/AP ACK and parity checks; [reset paths](../../src/mpy/annealage_pod/debug/swd_dap.py#L459-L496) log reset and reconnect events.
- [SWD PIO](../../src/mpy/annealage_pod/debug/swd_pio.py#L253-L321): invalid-ACK recovery and transfers; [block reads](../../src/mpy/annealage_pod/debug/swd_pio.py#L388-L480) check ACK and parity.
- [Flash plan](../../src/host/pod/flash_plan.py): sector planning for the separate shared-sector fix.

## 2026-12-14 revalidation

A new incident used a stale `mcp__pod_dut_flash` server predating `4f1bd8b`. The pod logs `pod-b-20261214T011017.695568Z.log` and `pod-b-20261214T011114.291189Z.log` show the old per-segment `flash_stream` flow: successful segments at `0x60000000`, `0x60001000` and `0x6000c000`, each followed by SYSRESETREQ and resume. Erasing `0x6000c000` covered the whole 4 KiB sector, including the not-yet-written text segment beginning at `0x6000c400`. No fourth stream appears in the log.

Events 25391–25396 record the third SYSRESETREQ and reconnect, including `read_dp 0x0: ack=7` at 25394, followed by `flm_end halted=0`. Event 25397 reports `write_ap 0x4: ack=7` 2,537 ms after that end. A second old-path attempt completed its first 512-byte segment, then event 25435 reported `write_ap 0x0: ack=7`. The records establish old-server selection and exposure of a partial image; they do not establish that executing that image caused the physical ACK failure. No waveform was captured and the initiating cause remains open.

Disk space was reported full during separate builds. Neither flash result reported `ENOSPC`, and capacity was available during recovery.

After holding the DUT in place, a newly launched sector-safe server flashed the peer-requested final-on-2 firmware's matching HEX in one verified transaction, without mass erase. The 146 unique sectors ended at `0x6009c000`. ELF SHA256: `c26b96ac78f4b862d2bc29e7e82d5faf312af55c4f3b0e21d2fbab1da1b52c97`; HEX SHA256: `c4f745271b46a04575ed67151598d48ac3acf599ead0db2b53c80ed12681d51d`.

The DUT booted MicroPython `v1.30.0-preview` dated 2026-12-14. CPU-side CRCs `0x707a6f1a`, `0x2db73162` and `0x401901f8` matched the three addressed ranges. LittleFS was accessible, I2C scan returned `[66]`, the `i^0x5a` fixture check matched, and the fixture was released.

## 2026-12-14 bounded reproduction

Earlier records show the same ACK symptom before the 2026-12-11 and 2026-12-14 incidents. A 2026-11-14 pod log records `read_dp 0x0: ack=7` at the start of a 16 KiB flash stream, before `flm_begin`, followed by `write_ap 0x0: ack=7` after erase and programming. Its source image and preceding target state are unknown. On 2026-12-08, a 635,596-byte AIO-051 binary flash reported `read_dp` ACK=7 at stream boundaries and a final CRC mismatch; an immediate reflash of the same image verified. These records do not establish that the failures had the same physical cause.

With the fixture owner standing off, the first 4 KiB of that AIO-051 binary, SHA256 `ff1af953264f8f5b6971d0d4d757def5efc7f3a32d60c16f6da0731306c88672`, was placed in an Intel HEX at the previously tested scratch sector `0x60100000..0x60101000`. The sector was backed up before the test and is outside the installed firmware image and below LittleFS. The sample flash and restoration of the original sector both completed with verification. Two further SYSRESETREQ controls ran without flashing or calling the flash algorithm.

All six reset reconnects in those operations logged `read_dp 0x0: ack=7`: the reset-and-halt and final reset in each flash, and both reset-only controls. In each case the error was logged 4 ms after reconnect began; reconnect completed 11–12 ms after the error. The reset-only controls show that this ACK symptom can occur without an FLM operation. The flash CRC mismatch and `write_ap` ACK failures were not reproduced.

No pre-recovery waveform was captured, so this establishes the reset/reconnect timing but not whether the target debug port, SWD framing or another physical cause produced the ACK. Logs and the scratch backup are retained on the host under `~/.cache/annealage-pod/recovery/20261214-ack7-retry/`.

After the test the scratch sector matched its backup byte-for-byte. The three firmware CRCs remained `0x707a6f1a`, `0x2db73162` and `0x401901f8`; LittleFS was accessible, I2C scan returned `[66]`, and the 256-byte `i^0x5a` pattern matched. GPIO9 was input and its timer was absent. No mass erase or wiring change was made.

## 2026-12-15 SWD line trace hardware gate (Phase 4)

The off-by-default SWD line trace from [swd-trace.md](../../docs/pod/plan/swd-trace.md)
was deployed to pod-b and run against the Arch Mix DUT. Host surface: `pod bench
swd-trace` / `bench_swd_trace`; pod side `ops.swd_trace` with the armed detection
record in `swd_pio`. No wiring change; the LA samples GP14/15 on PIO0 while PIO1
drives them.

**Gate 1, cross-PIO sampling validated.** `action=info` at 12.5 MHz captured the
DPIDR read. The request byte `0xA5` appears exactly once; the ACK samples `001`
(OK) and the 32 data bits decode to `0x0bd11477`, matching the DPIDR read directly
off the target, with correct parity. This is the known-good control: PIO0 input-only
sampling of GP14/15 while PIO1 drives them reproduces a live SWD transaction
bit-for-bit. (The first attempt at 25 MHz oversampled SWCLK but the window was too
short to catch the connect; 12.5 MHz gives a ~16 ms window, enough.)

**Detection record functionally verified.** With `trace_armed` set, a read that
samples ack=7 records `{'op':'read','addr':0,'req':165,'ack':7,'raw':7,'retries':1}`
(`req` 165 = `0xA5`, the DPIDR read) at detection, before `_recover_invalid_ack`.
Disarmed, the same read records nothing. The hook changes no recovery behaviour.

**Gate 2, reproduction: not reproduced in this batch.** Six `action=sysreset`
traces (12.5 MHz, full AIRCR-write-to-reconnect window) all completed with
`detection: None` and reconnect events present; no invalid ACK was observed. The
2026-12-14 bounded reproduction had logged ack=7 on all six reset reconnects, so
the symptom is intermittent and did not recur here. Each trace's VCD and the pod's
`events`/`detection` are retained. A caveat for future waveform analysis: a naive
scan of the raw SWDIO for an `ack=7` bit pattern yields false positives inside the
line-reset run of 1s; the detection record, which only samples at genuine request
boundaries, is the authoritative signal, not a raw bit-pattern search.

**Gate 3, coexistence and teardown validated.** With the SPI target resident on
PIO0 sm0 and Wi-Fi live, an `action=info` trace on PIO0 sm1 completed. The arbiter
refused a plain LA capture on the SPI-held sm0 with `PioConflict: PIO0 sm0 held by
'spi_target'`; an LA on the free sm1 succeeded; the SPI target stayed functional
throughout. After the trace the `swd-trace` claim was gone, `trace_armed` was
disarmed, and a subsequent plain LA and SWD session worked. No residual claim.

**DUT state preserved.** No mass erase. `discover()` returns DPIDR `0xbd11477`,
AP IDR `0x4770041`, ROM base `0xe00fd003`, CPUID `0x411fc271`; LittleFS accessible
(4096 blocks, 41 free). The SPI target was released and the SWD session closed,
leaving the arbiter empty. The fixture lock was removed and the owner notified.

The initiating physical cause of the original ACK=7 remains open: the trace
instrument is validated and the detection record works, but the intermittent
failure did not recur during this batch, so no first-failure waveform was captured.
The ticket stays open per the acceptance criteria.
