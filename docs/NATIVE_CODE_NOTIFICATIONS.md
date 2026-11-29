# Translator code cache notification boundary

Recovery checkpoint: annotated tag
`checkpoint/20261129-native-cache-notifications` at
`8a8c52cce5720141b4c306aecefde33dd5bebc1d`, pushed to `origin` before editing.
Existing untracked `output/` contents remain separate. No GitHub Release was
created, and no game files or private device logs are committed.

## Failure evidence

The supplied build 304 log confirms successful guest CAS emulation with
`guest=1`. The remaining stall follows an `[inval-nested]` notification for
`0x134d3e000`. This address is inside the native EC_CODE allocation
`[0x134004000, 0x135004000)`, rather than the CoreCLR guest JIT alias.
Other threads subsequently report an exclusive code-invalidation lock owned
by the main game thread, while that thread remains in a native wait.

Mapping the logged return address through the matching packaged translator
image identifies `InvalidateAlignedInterval`. Source inspection explains the
reentry: invalidating guest code holds the code buffer list and lookup cache
locks; removing a linked block patches an ARM branch and calls
`NtFlushInstructionCache` on its native RX address. Wine performs the hardware
flush, then forwards the same address to guest invalidation, which tries to
enter those cache locks again. Allowing recursive ownership of the outer
invalidation mutex does not make the inner locks recursive.

The game directory contains Unity IL2CPP, MelonLoader 0.7.3, a language mod,
and a D3D11 wrapper. Its local Windows loader log is a separate successful
Windows run, not evidence of an iPad launch. No game-specific behavior is
needed to explain or fix the native notification reentry.

## Shared fix

The versioned Wine overlay `build/wine-pe/native-code-notifications.patch`
routes allocation, free, protection, cache flush, heavy flush, and dirty-memory
notifications through one ownership check, including cross-process delivery
and the protection syscall's early-return path. The actual syscalls and
hardware cache flushes still execute. Native code storage must not be
registered or invalidated as guest instructions.

An append-only Unix bridge at ordinal 14 queries the native EC_CODE carve
ledger. Its 32-byte arguments have explicit size and version fields. The
query allocates nothing and invokes no PE callbacks while holding the ledger
mutex. Only a range wholly contained in one native allocation is classified
as native. Low pool wrapping offsets and retired native allocations are
supported; transferring a retired allocation to the image allocator removes
it from this ledger. Zero length tests one byte, covering MEM_RELEASE calls.

Guest anonymous JIT aliases, PE image copies in the same executable pool,
unknown ranges, mixed ranges, overflow, missing bridges, and global flushes
retain notifications. The EC code bitmap cannot substitute for this check:
native generated code deliberately has different dispatch semantics from
ARM64EC PE images. The bridge is enabled only with the existing iOS emulator
binding. Both native build entry points and the PE build apply the same
overlay; existing Unix ordinals remain unchanged and WoW64 rejects the new
private call. No FEX sources or FEX patches are modified.

This covers applications using the same translator cache machinery, including
other managed runtimes that generate or modify guest code. It is not an
application-name workaround or a claim of complete game compatibility.

## Validation boundaries

`tests/release/test_native_code_notifications.py` compiles the production
ownership query, notification wrappers, cache-flush syscall, callback gate,
and cross-process dispatcher with a real nonrecursive pthread mutex. Disabling
ownership reproduces recursive cache entry at the reported native address;
enabling it avoids reentry and still executes the hardware-flush stub.
Fixtures verify guest JIT and pool image notifications, every cross-process
notification kind, global flushes, allocation/free/protect calls, retired
ownership and donor removal, range boundaries, failed syscalls, missing
bindings, teardown, ABI validation, table lengths, and overlay idempotence.

The release suite also checks existing guest CAS, logical write traps, and
alias behavior. The POSIX syscall recovery harness requires the macOS CI
runner; the Windows host cannot compile its `sys/mman.h` dependency. The final
delivery report records the completed IPA workflow and artifact validation.
The original reproduction and other full application launches still require
device testing; the host regression validates the shared reentry fix.
