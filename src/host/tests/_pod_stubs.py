"""Stubs for the on-pod modules that need machine/rp2, shared by the pod-side
test files (test_ops_swd, test_flm_pod).

ops and flm import swd_dap, swd_pio, netutil and _rp2_pinmap, which pull in
hardware modules, so stand-ins are registered in sys.modules before ops/flm are
imported. flm binds `LinkError` from swd_dap at import time, so every attribute
is created here exactly once (whichever test file imports first) and never
replaced afterwards: the result does not depend on collection order.
"""

import os
import sys
import types

_MPY = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "mpy"))

# Values mirror the real swd_dap.
_SWD_DAP_CONSTANTS = (
    ("DHCSR", 0xE000EDF0), ("DBGKEY", 0xA05F << 16),
    ("C_DEBUGEN", 1 << 0), ("C_HALT", 1 << 1), ("C_MASKINTS", 1 << 3),
    ("S_HALT", 1 << 17), ("S_RESET_ST", 1 << 25),
)


def install():
    """Register the stubs (idempotent) and return the swd_dap stub."""
    if _MPY not in sys.path:
        sys.path.insert(0, _MPY)

    for name in ("annealage_pod.debug.swd_dap", "annealage_pod.debug.netutil",
                 "annealage_pod._rp2_pinmap"):
        sys.modules.setdefault(name, types.ModuleType(name))
    swd_dap = sys.modules["annealage_pod.debug.swd_dap"]

    for name, value in _SWD_DAP_CONSTANTS:
        if not hasattr(swd_dap, name):
            setattr(swd_dap, name, value)
    for name in ("TransferError", "SWDError"):
        if not hasattr(swd_dap, name):
            setattr(swd_dap, name, type(name, (Exception,), {}))
    if not hasattr(swd_dap, "LinkError"):
        swd_dap.LinkError = (swd_dap.TransferError, swd_dap.SWDError)

    # ops imports swd_pio for DEFAULT_CLKDIV (evaluated in default arguments at
    # import); the real swd_pio pulls in rp2.
    swd_pio = sys.modules.setdefault(
        "annealage_pod.debug.swd_pio", types.ModuleType("annealage_pod.debug.swd_pio"))
    if not hasattr(swd_pio, "DEFAULT_CLKDIV"):
        swd_pio.DEFAULT_CLKDIV = 16
    return swd_dap
