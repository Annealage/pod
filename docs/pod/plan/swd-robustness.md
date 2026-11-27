# SWD robustness: reset ladder, target profiles, safe flashing

Cross-cutting plan. Source: the 2026-11 i.MX RT1052 (Seeed Arch Mix, pod-b) incident, where an interrupted multi-stream flash left a mixed image, SWD went dead (ack=7), and recovery first needed the ROM serial downloader and later worked through an nRST (POR_B) reset-then-race halt.

## What the incident showed

| Finding | Evidence | Status |
|---|---|---|
| SYSRESETREQ + `VC_CORERESET` catch works on a running app | `flm_begin dhcsr=0x00030003`, full 568 KB flash OK | observed |
| The catch fails when the bootloader (Mboot) runs from flash | DHCSR=0x00010000, C_DEBUGEN clear | observed |
| On the RT1052, the debug header reset is POR_B: it resets the debug logic, the DP does not answer while it is low, and armed catches are lost | `nrst_connect_fail` x3 under reset | observed |
| Pulse, release, then a tight connect + halt loop recovers a dead board | `nrst_halt fails=2 dhcsr=0x02030003` | observed |
| The first SWD access of a later 64 KB stream after the previous UnInit fails intermittently (ack=7, later WAIT) | streams 8 and 9 in several runs; the last full run did not hit it | intermittent, cause open |
| A reset-halt by nRST before each piece makes multi-stream flashing reliable | 18/18 pieces, two images | observed |
| Verify failed on this part because the first XIP read through FlexSPI answers SWD WAIT for longer than the transport retried; the block read gave up on the first WAIT and the relink reset then unmapped the flash. With WAIT retried, the read-back verify works | 676,800-byte image, 11 streams, per-chunk read-back and final CRC verify OK, 0 relinks (2026-11-23) | fixed |
| Before the algorithm's `Init` sets up the FlexSPI clock, any FlexSPI register or XIP access stalls the AHB-AP for good; only a reset (nRST) clears it | `write_dp 0x8: WAIT` after DAPABORT | observed |
| An interrupted flash leaves a mixed old/new image that boots into a state with dead SWD | original incident | `[INFERENCE]`, likely |
| App watchdog keeps counting while the core is halted between streams (WDBG=0 default) | theory from `mpy-usb2can`; no `algo_reset` record seen | unconfirmed |
| SIO readback of SWDIO/SWCLK is not a reliable indicator on its own | swdio=0 on a live board | observed; kept as the `pins` hint on `reset --mode nrst`, not used for verdicts |

The fixes added during the incident (`_ensure` retry, `_flm_begin` relink then `begin_nrst`, `_halt_under_nrst`, `_held_at_reset`) are ad hoc fallbacks in three places. This plan replaces them with one declared mechanism.

## Workstreams

### W1. Reset ladder (pod)

One function, `ops._acquire(want="halt"|"run", reason=...)`, owns every "get a usable, halted core" decision. Callers (`_ensure` with `under_reset`, `_flm_begin`, `reset(mode="halt")`, `erase_all`) use it; the scattered fallbacks go.

Rungs, in order, each skipped if the target profile disables it:

1. `connect` and SYSRESETREQ with vector catch (current `reset_and_halt`).
2. Halt in place (current fallback when the catch is missed).
3. Line re-sync and retry for `_RESYNC_MS`.
4. nRST reset per the profile's `reset_kind`:
   - `por`: pulse, release, tight connect + halt race (current `_halt_under_nrst`).
   - `debug_preserving`: hold low, connect, arm `VC_CORERESET` + halt, release.
5. Fail with a result that names the next manual step (ROM downloader / power cycle) from the profile.

Each attempt logs one `acquire rung=<n> ok=<0|1> ms=<t>` record. The result of every op that acquired the core carries `acquired_by` (rung name). The pod keeps the last rung that worked per session and starts from it next time (so a part that needs nRST stops paying the 3 s rung-3 wait on every stream).

Early exit: a WAIT or ack=7 on the first access after an UnInit skips straight to rung 3, and if rung 3 fails within 300 ms with the same ack, to rung 4.

Gate: on the Arch Mix, a dead board recovers with `pod dut reset --mode halt` and with a plain `pod dut flash`; on the nRF52840 canary, every acquire reports rung 1. Log shows the rung per stream.

### W2. Target profile (host registry + pod)

Extend the declared DUT block with an optional `debug` profile. Host resolves it (declared values, then a built-in table keyed by `target_family`, then defaults) and passes it to the pod with each flash/erase/reset call. Fields:

- `reset_kind`: `por` | `debug_preserving` | `none` (no nRST wired). Default `debug_preserving`.
- `nrst_pulse_ms` (default 50), `race_ms` (default 1000).
- `stream_reset`: `sysreset` | `nrst`, the reset used at each stream start. Default `sysreset`; MIMXRT1052 `nrst`.
- `verify`: `swd` | `algo` | `crc` | `none` (see W3). Default `swd`, MIMXRT1052 included.
- `watchdog`: optional list of `(addr, value, width)` writes run right after every halt (see W5).
- `recovery_hint`: free text appended to rung-5 failures, e.g. "boot the ROM serial downloader (BOOT_MODE=01) and use blhost".

Built-in table: nRF52 family, RP2040/RP2350, MIMXRT10xx. Start with these three; more only on hardware evidence.

`pod info` and `dut_identify` show the resolved profile and where each field came from.

Gate: Arch Mix flashes and verifies with no CLI flags; canary unchanged.

### W3. Verify that does not depend on SWD reads

The RT1052 read-back verify works since the WAIT retry fix, so this is no longer blocking. It stays as a speed improvement (a full-image read-back over SWD is slow) and for parts where flash is not readable over the AP.

1. `algo`: the FLM's optional `Verify` entry point, called inside `Init(3)`/`UnInit(3)`. The RT1052 QSPI algorithm does not ship one; the loader must record whether the symbol exists.
2. `crc`: a small position-independent CRC32 routine uploaded to target RAM next to the algorithm, run inside an `Init(3)` bracket, returning the CRC in R0. Host compares against its own CRC of the image.
3. `swd`: the current read-back.
4. `none`: skip, and say so in the result.

`--no-verify` stays as an override. A verify that cannot run reports `verify: unavailable (<reason>)`, distinct from a mismatch.

Gate: a deliberate one-byte corruption is reported as a mismatch through each method.

### W4. Interrupt-safe flashing

1. Stage before erase: the host sends the whole image before the first erase when it fits the pod staging budget; otherwise it streams, but the pod refuses to start erasing until the host has declared the full length and CRC. A Wi-Fi drop before the erase leaves the DUT untouched.
2. Order: program the vector table / boot header sector last, after all other sectors verify. A power or link loss then leaves the previous boot header erased or intact rather than pointing at a half image. Needs the profile to name the boot sector (RT1052: the FlexSPI config block and IVT at 0x60000000; flash at an offset leaves it untouched, so the rule applies to the image's first sector).
3. State: the pod records `flash_in_progress {addr, len, done}` in RAM and reports it in `dut_identify` and on the next flash; the host CLI prints "image invalid, resume or reflash" with the resume address.
4. Resume: `pod dut flash --resume` restarts at the first unverified sector.

Gate: killing the host mid-flash on the Arch Mix leaves a board that a plain rerun (or `--resume`) recovers with no ROM downloader.

### W5. Watchdog handling

Profile `watchdog` writes run after each halt in W1. For MIMXRT1052: WDOG1/WDOG2 WCR (WDBG set, or WDE clear if not yet locked) and RTWDOG CS (unlock sequence, then disable). Values come from the RT1050 reference manual, checked against `mpy-usb2can`'s `archmix_held_programmer.py`.

First, prove the theory: halt the Arch Mix app with its watchdog enabled, wait past the timeout, and check SRC_SRSR for a watchdog reset. Only add the writes if that shows a reset.

Gate: the SRSR test, then 20 consecutive full flashes with no inter-stream failure.

### W6. Stream-boundary root cause

The intermittent ack=7/WAIT after UnInit is still unexplained. W1 hides it; this finds it.

1. Log DHCSR, DP CTRL/STAT and the last AP address on the first failure (one record, not per retry).
2. Run 50 full flashes with `stream_reset=sysreset` and record which stream fails and the record above.
3. Candidates to separate: watchdog reset (W5, SRSR), AHB-AP stuck on an XIP access left by the halted core's prefetch (CTRL/STAT shows the AP busy), SYSRESETREQ timing on slow-boot parts (DHCSR S_RESET_ST).

Gate: a stated cause with a log that shows it, and the matching profile default.

### W7. Diagnostics

- `pod dut diagnose <label>` / MCP `dut_diagnose`: runs, without flashing, DPIDR read, nRST level before/during/after a pulse, DPIDR during and after reset, acquire ladder dry run, FLM presence, and the profile. Returns a verdict: `ok`, `no_target_power`, `nrst_not_wired`, `port_silent_running`, `port_silent_always`, `needs_rom_recovery`, with the evidence.
- `reset --mode nrst` keeps returning `pins` (the nRST, SWDIO and SWCLK input levels after the pulse) as a coarse hint, documented as such in `debug-stack.md`: a live DUT can read SWDIO 0, so it never decides a verdict. The verdict-grade pin levels come only from `diagnose`, with the PIO released and pull-up/pull-down both sampled (the method that gave a meaningful answer by hand).
- Lease message and partial-progress output name the acquire rung and the profile in use.

Gate: on a deliberately unplugged SWD cable, an unpowered DUT, and the Arch Mix in Mboot, `diagnose` returns three different correct verdicts.

### W8. Docs and tests

- `docs/pod/debug-stack.md`: reset ladder, profile, verify modes, flash state, diagnose.
- `docs/pod/troubleshooting.md`: the dead-SWD ladder for a consumer, ending at the ROM downloader.
- `docs/pod/hardware-setup.md`: nRST wiring note: debug-header reset may be POR-style (Arch Mix POR_B) and what that implies.
- Host tests: ladder order and rung skipping per profile, profile resolution precedence, verify mode selection and the `unavailable` vs mismatch distinction, flash-state resume address. Pod-side logic is tested with the existing stubbed `swd_dap` approach in `tests/test_ops_swd.py`.

## Order

```mermaid
flowchart LR
  W6a[W6 instrument] --> W1[W1 ladder]
  W2[W2 profile] --> W1
  W1 --> W5[W5 watchdog]
  W1 --> W7[W7 diagnose]
  W2 --> W3[W3 verify]
  W3 --> W4[W4 interrupt-safe]
  W5 --> W6b[W6 root cause]
  W4 --> W8[W8 docs]
  W7 --> W8
  W6b --> W8
```

1. W6 step 1 (instrumentation) first: cheap, and every later hardware run then produces evidence.
2. W2 profile schema, then W1 ladder on top of it. These remove the ad hoc fallbacks.
3. W5 test (watchdog proof), then W6 runs.
4. W3, then W4 (W4 depends on a verify that works on the RT1052).
5. W7 in parallel with W3/W4.
6. W8 throughout; final pass at the end.

## Hardware and coordination

- pod-b + Arch Mix is shared with `mpy-usb2can`; announce every deploy and reboot. Restore its original image after W4 and W6 tests.
- Every W gate runs on both pods: the nRF52840 canary must show no regression (rung 1, verify `swd`).
- W4's kill-mid-flash test can leave the Arch Mix needing the ROM downloader if it fails; schedule it with the user present.

## Out of scope

- Wi-Fi stall investigation and 64 KB chunking review: separate follow-up.
- Reviewer low items on the host (`_MEM_JOBS` pruning, `pod_log` timeout, `pod log --follow` busy loop, `_with_log` on raise, late log attach): tracked separately; fix alongside W8 if touched.
