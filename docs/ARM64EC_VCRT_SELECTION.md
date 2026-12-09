# ARM64EC C++ exception runtime selection

## Failure mechanism

A native ARM64 Wine session can start an x64 game through its private ARM64EC
loader. System DLLs normally fall back to `windows/sysx64` when the image in
`system32` has the wrong architecture. A VC redistributable can replace a
`system32` DLL with an ARM64X image that passes the compatibility check, so that
fallback never runs. The game can then combine Wine's `msvcp140.dll` with
Microsoft's newly installed `vcruntime140.dll` in the same session.

The launch overlay already excludes both core DLLs from the Microsoft overlay
because the native C++ exception boundary requires Wine's implementations.
That exclusion did not govern later loader searches or installer replacements.
The reported startup ended during `MSVCP140.dll` initialization with an illegal
instruction at the module header, after the redistributable returned success.
The matching original IPA provides a more specific call site. The recorded
return address is `MSVCP140+0x7ddd4`: the preceding instruction at `+0x7ddd0`
branches to its `#memcpy` import stub at `+0x872c4`. That stub imports `memcpy`
from `vcruntime140.dll`. Its emulation branch sets the exit-thunk address to
the module base (zero exit-thunk RVA), matching the observed jump to the MZ
header. The original Wine vcruntime forwards `memcpy`, `memmove`, and `memset`
to native ARM64EC `ucrtbase`. Selecting the installed runtime breaks that
native-call assumption. This observed failure is a memory-copy import boundary
failure during C++ initialization; an actual C++ throw is not established.

## Shared correction

The ARM64EC DLL resolver now obtains both core DLLs from the dedicated
`sysx64` farm, including bare names, extensionless names, and explicit paths.
This enforces the existing exception-runtime requirement for every application
and child process, even after an installer changes `system32`. If that farm is
missing, the loader reports failure instead of using the unsafe installed pair.

Other VC runtime DLLs, MFC, application plugins, native ARM64, and WoW64 keep
their existing load policy. This is a shared runtime-selection correction,
not a complete implementation of Microsoft's native ARM64X C++ exception
runtime. Applications that require exports absent from Wine's core pair can
still need additional compatibility work.

## Validation boundary

`tests/release/test_builtin_vcrt_pair.py` compiles the production resolver and
reproduces acceptance of the installed compatible image before the patch. It
checks protected loads before/after installation, cached modules, explicit
application paths, missing farms, allocation errors, unrelated DLL routing,
and the non-ARM64EC branch. These are host resolver tests, not execution of
ARM64EC DLLs or an iPad game test. Existing loader-attach and native-notification
regressions also pass locally. Disassembly of the original IPA verifies the
memory-copy call site and the original Wine forwarders above. The IPA workflow
runs the complete release
suite and rebuilds the Windows runtime because the overlay is a hashed input.

Device follow-up must verify that both core DLLs load from `sysx64`, that the
reported game passes DLL initialization, and whether a later engine or graphics
failure appears. No device launch has been claimed as validated.

Recovery checkpoint: `checkpoint/vcrt-startup-20261209-172245` at `b158622`.
Existing uncommitted work was saved separately and excluded from this change.
