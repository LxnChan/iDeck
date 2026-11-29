# Atomic writes to guest JIT aliases

Recovery checkpoint: annotated tag `checkpoint/20261129-dotnet-alias-cas` at
`1df561418b8a1e2d8176152bd6e4afbb9efcf6ed`, pushed to `origin` before editing.
Existing untracked `output/` contents remain separate from the checkpoint and
commits. No GitHub Release was created.

## Reported failure

The supplied build 300 device log reaches Unity, MelonLoader 0.7.3, and CoreCLR
6.0.36. JIT attachment succeeds. The first undecoded alias store is instruction
`0xc8ebff20`, `CASAL X11, X0, [X25]`, targeting `0x718bfc7490`. An RW alias exists
at `0x702dcb3490`, and Wine permits the logical write, while the host mapping is
RX as required. The Mach handler nevertheless delivers an access violation.
Other self-modifying writes later trigger logical write traps, and the last
guest progress includes a nested code-invalidation notification. Subsequent
samples show the game thread waiting in a native synchronization call while
the console continues repainting. The private log is not included in the repo.

## Root cause and shared fix

The Mach CAS decoder was restricted to addresses inside the native JIT pool.
Guest anonymous JIT aliases were omitted even though they use the same physical
RW/RX arrangement. The instruction was already supported by the BSD store
emulator, but the resulting exception detour unnecessarily entered guest
exception and code-invalidation machinery.

The shared Mach alias path now handles scalar CAS instructions for byte,
halfword, word, and doubleword accesses, including their acquire/release
variants. Native pool and low pool bounds remain enforced. Guest accesses must
fit a contiguous registered RW alias. Misaligned operations and unsupported
FP/LR register encodings are declined. Atomic compare-exchange returns the
observed value with the correct zero extension and uses sequential consistency.
No mapping or RX permissions are changed.

The existing logical write gate remains ahead of emulation. An SMC trap still
reaches the translator before any bytes change. The successful alias write then
uses the existing PC advancement and write telemetry. The bounded `[mach-cas]`
diagnostic now distinguishes guest aliases with `guest=1`.

This applies to any application using these instructions in a registered JIT
alias; it contains no application-name condition. It does not change FEX source
or claim to repair every cause of nested invalidation or loader stalls.

## Validation

`tests/release/test_jit_alias_cas.py` compiles the production CAS helper, logical
write gate, and Mach dispatch block. The checkpoint version fails on guest-alias
dispatch with the original opcode; the changed version passes. Fixtures cover
all four widths and ordering variants, successful and failed comparisons, zero
registers, preserved neighboring bytes, logical write denial, missing/truncated
aliases, alignment, native and low pool boundaries, and unsupported encodings.
A concurrent test mixes emulated CAS with native atomic updates and verifies
80,000 increments without a lost update. macOS CI also uses address and undefined
behavior sanitizers for this test.

Local release/policy suite: 126 tests, one platform-dependent skip, no failures.
Existing alias write-trap and thunk cache regressions also pass. The Windows
host cannot execute the iPad game or its translated ARM64 instruction stream.
The original game and representative other games still require device testing;
passing these checks establishes the shared CAS fix, not full game compatibility.

The final delivery report records the completed IPA workflow and artifact.
