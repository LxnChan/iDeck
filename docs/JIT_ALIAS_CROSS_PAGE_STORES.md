# Cross-page JIT alias stores, LSE atomics, and SIGBUS write classification

Recovery checkpoint: annotated tag `checkpoint/20261204-cross-page-alias-stores`
at `3bfd54a1c8fdeef073f3b47a0f73d9ab4261a49e`, pushed to `origin` before editing.
Existing untracked `output/` contents remain separate from the checkpoint and
commits. No GitHub Release was created.

## Reported failure

A build 327 device log running a 64-bit .NET 6.0.36 (CoreCLR) application
terminates with CoreCLR fatal internal error `c0000005` after executing an
uncommitted address `0x718c20c6e0` inside the 512 KB JIT code heap
`[0x718c200000, 0x718c280000)`.

Three defects in `build/ntdll-unix/signal_arm64_ios.c` appear directly in the
same log:

1. **Cross-page alias store overflow**: CoreCLR commits guest RWX page
   `0x718c200000+0x4000` at pool offset `0x1650c000`, loads
   `System.Reflection.Primitives.dll` into pool offset `0x16510000+0x8000`, and
   then commits the adjacent guest RWX page `0x718c204000+0x4000` at pool offset
   `0x16518000`. The two adjacent 16 KB guest pages are non-contiguous in the RW
   pool. Most non-atomic store decoders in the Mach alias emulator (`STUR`,
   `STR`, `STLUR`, `STP`, `STR D/S/Q`) wrote the full store width directly to
   `rw_addr` for `fault_addr` without reconstructing the effective address or
   splitting across 16 KB host-page boundaries. When a multi-byte store inside
   the method at `RAX=0x718c203ff0` crossed `0x718c204000`, bytes past the 16 KB
   boundary spilled into `0x702c510000` (the unrelated DLL pool slot) and left
   the start of `0x718c204000` zeroed, turning a backward relative branch into a
   forward jump to uncommitted `0x718c20c6e0` (`+0x86e0`).
2. **Misclassified SIGBUS write faults on LSE atomics**: `bus_handler` used a
   bit-22 instruction heuristic (`!(insn & 0x00400000)`) instead of hardware
   `ESR_EL1.WnR`. For `CASAL` (`0xc8ebff20`), `LDADDAL` (`0xb8f50106`), and
   `SWPAL`, bit 22 is an ordering flag, so SMC write traps on these atomics were
   dispatched to FEX as `AV READ` rather than `AV WRITE`, skipping SMC code
   invalidation.
3. **Undecoded LSE atomic RMWs in the Mach alias path**: `LDADDAL W21, W6, [X8]`
   (`0xb8f50106`) hit `[store-undecoded]` on registered guest aliases even
   though the alias was valid and logically writable.

## Shared fix

All fixes live in the shared ARM64 iOS signal/exception layer
(`build/ntdll-unix/signal_arm64_ios.c`) with no application-specific branches:

- `ios_mach_emulate_plain_store` + `ios_mach_alias_write_span` unify all
  non-atomic GPR and SIMD&FP store encodings (unsigned imm12, imm9
  unscaled/pre/post-index, register offset, `STLUR*`, GPR `STP/STNP`, and
  SIMD&FP `STR`/`STUR`/`STP`/`STNP`), reconstructing the true effective address
  from `Rn`, verifying `fault_addr` containment, checking logical write
  permission across every touched 4 KB guest page, and splitting writes across
  16 KB host-page boundaries before updating any writeback register.
- When a cross-page store is refused on a secondary 4 KB page (e.g. a hot page
  crossing into an SMC-trapped or uncommitted page), the Mach path dispatches
  the exact denied secondary address immediately instead of letting the debounce
  fall back to `SIGBUS` with the primary page's address.
- `ios_mach_emulate_lse_atomic` emulates aligned `LDADD`, `LDCLR`, `LDEOR`,
  `LDSET`, `LDSMAX`, `LDSMIN`, `LDUMAX`, `LDUMIN` (and `ST*` aliases when
  `Rt == 31`) across 1/2/4/8-byte widths with `__ATOMIC_SEQ_CST` after the
  existing logical write gate and alias bounds checks.
- `ios_bus_fault_is_write` classifies `bus_handler` data aborts using hardware
  `ESR_EL1.WnR` (`EC == 0x24 || EC == 0x25`), with an instruction fallback that
  includes LSE atomics, `CAS*`, `CASP*`, and `SWP*`.

This applies to any application emitting multi-byte stores across non-contiguous
RWX alias pages (such as CoreCLR, Mono, V8, or JVM code heaps) or atomic RMWs on
RX-aliased memory.

## Validation

- `tests/release/test_jit_alias_cross_page_stores.py` compiles the production
  helpers from `build/ntdll-unix/signal_arm64_ios.c` (with ASan/UBSan in macOS
  CI) and covers non-contiguous 16 KB boundary writes with an intervening DLL
  canary, secondary-page FAR reconstruction, direct-RW neighbor straddles,
  secondary 4 KB SMC-trap and uncommitted-tail refusals without partial writes
  or register writeback, all 8 LSE atomic ops plus concurrent 80,000-increment
  atomicity, and `ESR_EL1.WnR` plus fallback write classification.
- Full release suite (`tests/release/`) and host static checks pass locally;
  macOS CI validates C compilation under ASan/UBSan and cross-compiles the iOS
  ARM64 runtime and IPA artifact. Full in-game execution still requires device
  testing.
