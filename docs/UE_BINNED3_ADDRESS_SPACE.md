# Unreal Binned3 startup address space

Recovery checkpoints, annotated and pushed without GitHub Releases:

- `checkpoint/startup-settings-20261210-104300` at `985b46a`.
- `checkpoint/guest-arena-20261210-105447` at `0cf21ef`.
- `checkpoint/guest-paths-20261210-111200` at `2571550`.
- `checkpoint/arena-order-20261210-132000` at `c2b361c`.
- `checkpoint/guest-tail-ownership-20261210-143631` at `a339942`.

Preexisting native console work is backed up separately under
`F:\iDeck-checkpoints\startup-settings-20261210-104300` and excluded from these
commits. Device logs and game binaries are not committed.

## Root cause and evidence

Build 354 correctly loads the Wine ARM64EC `msvcp140` and `vcruntime140` pair;
the earlier memory-copy import failure is absent. The reported game then asks
for a 48 GiB reserve with `MEM_RESERVE | MEM_TOP_DOWN`, `PAGE_NOACCESS`, and a
null address. The host map has only a 32 GiB contiguous tail because iDeck
reserves `[0x7c00000000, 0x8000000000)` for the emulator. The allocation fails
with `STATUS_NO_MEMORY`; there is no window creation or presentation afterward.

Offline inspection of the user-provided executable establishes the caller:

- SHA-256: `498b3bd52c0a5b8131d474858ada084de1a419ed41862414fde3948dd8784297`.
- Preferred base: `0x140000000`; device base: `0x7067150000`.
- Binned3 constructor at RVA `0x11ad2c0` rounds `0x7fffffff` down to 1 GiB,
  then multiplies by 48 pools and calls the virtual block reserve helper.
- The helper's `VirtualAlloc` call at RVA `0x1315e68` uses `0x102000` and
  `PAGE_NOACCESS`. Its failure path calls the engine's out-of-memory handler.
- The observed final wait returns to RVA `0x67c6c06`, in the C++ static
  initialization helper. It calls `SleepConditionVariableSRW` on the condition
  variable at RVA `0x8b6e0f0`, matching the device's parked address exactly.

The allocation is virtual address capacity, not a request to commit 48 GiB of
physical memory. Reporting less RAM or silently returning a shorter reservation
would not satisfy this allocator's contract.

## Shared fix

Before the Wine task starts, inspect the selected x64 PE or its normal
`Binaries/Win64` child for the Binned3 markers and constructor arithmetic.
Executable names and Steam app IDs are not used. A match publishes the 48 GiB
requirement through the existing launch environment. Missing, unreadable,
oversized, malformed, and unrelated files keep the default layout.

On the measured 512 GiB iOS address map, the native Wine planner first tries
an 8 GiB emulator arena at `[0x7200000000, 0x7400000000)`, in place of the
unclaimed CEF cage. This leaves `[0x7400000000, 0x8000000000)` contiguous for
the guest. The arena remains exclusively registered and is published through
the existing emulator channel; no FEX sources are changed. The fixed Mach map
does not overwrite existing mappings. If reservation or registration fails,
restore the cage where available and try the original arena ladder.

Build 357's device log exposed an initialization-order defect in the first
implementation: the compact arena was attempted after Wine placed its initial
TEB/PEB at the top of that same band. The no-overwrite reservation correctly
failed with `KERN_NO_SPACE`, and the fallback reproduced the original 48 GiB
failure. Reserve and register the compact arena during `virtual_init`, at the
existing cage-holdback stage, before initial thread state is allocated. Later
dispatcher setup reuses the once-only planner without reserving a second arena.

Explicit arena caps, disabled/probe arena modes, constrained address maps, and
CEF-owned layouts retain their existing policy. `env.MADEIRA_GUEST_RESERVE_MB =
0` disables the automatic layout; `49152` permits other launchers to declare
the same requirement without a recognized PE. This switch is read before the
task starts, so changing it requires a new iDeck process.

## Build 361 follow-up: preserve ownership through placement and startup

The next device log confirmed that the early planner ran, but its existing
CoreAnimation avoidance code moved the successfully fixed arena out of
`[0x7200000000, 0x7400000000)` to `0x7847250000`. The measured tag-51 allocation
span was `[0x7047248000, 0x7847248000)`, or 32 GiB. The legacy planner treated
all windows as hints and accepted the relocated arena, leaving only about
23 GiB above it. A separate 32 MiB startup spill at `0x7c00000000` also split
the guest tail. The game again failed its full 48 GiB reserve and waited in
the same C++ initialization condition variable for over five minutes.

The compact candidate now retains its exact fixed placement. The tag-51 span
is an advisory measurement of successful allocations, not an exclusive native
mapping; other arena plans retain their existing avoidance policy. Immediately
after the compact arena succeeds, the planner holds the entire guest tail
`[0x7400000000, 0x8000000000)` with a no-overwrite native `PROT_NONE` mapping.
This prevents small startup requests from fragmenting it. If either range is
already occupied, the planner preserves the existing mapping and reports the
failure; it never invents capacity or returns a partial reservation.

The shared `allocate_virtual_memory` path adopts the held backing for one
matching 48 GiB `MEM_RESERVE` / `PAGE_NOACCESS` request. This covers both
`NtAllocateVirtualMemory` and `NtAllocateVirtualMemoryEx`, including their
address bounds and alignment. Adoption runs under `virtual_mutex` and creates
an ordinary Wine view without unmapping the hold, so there is no release and
reacquire race. Incompatible requests leave the hold intact. A view metadata
allocation failure permits a later retry. Normal commit and release operations
continue through the existing Wine view machinery. No application names, game
binaries, FEX sources, or preexisting console changes are included in this fix.

The preexisting console changes are also preserved under
`F:\iDeck-checkpoints\guest-tail-ownership-20261210-143631`.

## Validation and limits

The host regression compiles the production native planner with a mapping
simulator. It reproduces the old 48 GiB failure, checks the new full reservation,
and exercises occupied-map and registration failures without overwriting a
foreign mapping. It also checks normal callers, explicit settings, malformed
requirements, constrained devices, and CEF exclusions. Swift tests exercise
the production PE classifier, corrupt inputs, bootstrap lookup, and environment
cleanup on macOS CI. Directory traversal uses enumerator depth and resolves
symlink roots, including macOS's temporary-directory aliases.
The native regression also reproduces build 357's late TEB/PEB collision and
checks that the production boot helper prevents it while preserving the full
guest tail and making repeated planner calls harmless.

The follow-up native regressions include the measured 32 GiB CoreAnimation
span, the earlier 32 MiB spill, a foreign mapping in the tail, both allocation
entry points, exact bounds and alignment, incompatible allocation flags,
single-use adoption, overlapping views, and retry after view allocation failure.
The hold and adoption tests compile the production helpers. The default,
explicit, constrained, CEF, and registration-failure cases remain covered.

An iPad run is still required to establish that the game proceeds to a window,
to check its graphics path, and to measure emulator capacity during play. The
8 GiB arena has less capacity than the default 16 GiB arena; a game with many
emulator allocations could exhaust it. Detection covers the verified Binned3
constructor, not every Unreal version or allocator. No claim of compatibility
for all Unreal games is made.

The full native hold also uses part of the measured CoreAnimation span. In
build 361's geometry, about 6.9 GiB of that span remains outside both holds,
shared by native graphics allocations and Wine furniture. Host simulation
verifies ownership, not native graphics pressure; sustained rendering on the
device still needs validation.

The Settings fix applies symmetric outer margins to the shared detail form,
including the external-storage branch. Actual simulator screenshots and section
frames cover the sidebar, collapsed sidebar, and navigation round trips.
