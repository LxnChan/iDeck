# Console runtime investigation, December 2, 2026

Recovery checkpoint: `checkpoint/20261202-console-runtime-before-fixes` at
`498e44301e5a029fbc0594649aa3b926e914168b`, pushed as an annotated tag.
Existing untracked `output/` files were left in place and excluded from the
change. Private device logs are not included in the repository.

## Directory output

The reported CMD thread stays inside `server_ioctl_file`, waiting on an async
object. CMD queries volume information before printing a normal `dir` listing.
Wine's volume queries contact mountmgr, whose device can open even though the
embedded runtime has no mountmgr driver to complete its requests.

The native file-query overlay bypasses mountmgr on iOS. Filesystem attributes
continue through Wine's existing host filesystem fallback. Volume information
uses the prefix's existing persistent serial and an empty label for all caller
architectures, extending the previous WoW64-only fallback. File ID queries use
the same serial. This covers other volume-query callers, including installers
and file managers, without a CMD-specific branch. Non-iOS queries retain their
mountmgr path.

## Windows left after process exit

The Python process and its conhost both finish with status zero. The window is
absent from Wine's subsequent window tree. Native compositor layers previously
depended only on the client's `pDestroyWindow` callback, which process teardown
can bypass.

The server's common window destruction path now invokes the same native cleanup
before freeing the window handle. The hook queues UI work asynchronously and
does not call Wine. Both GDI and Metal layers are removed. Normal destruction
and repeated cleanup remain idempotent. This also applies to other applications
and to windows of a process that terminates without client cleanup.

## Git Bash and MSYS fixed memory

The log records an 8 GiB MSYS reservation at `0x800000000` (32 GiB). Its requested
address lies in an iOS region that the device refuses to map. The generic jumbo
fallback incorrectly reports success at `0x7800000000`, but MSYS commits 3 MiB
at its original address and then dereferences the failed commit's null result.
The public MSYS runtime's `cygheap_init` and `cygheap_fixup_in_child` use the
fixed `CYGHEAP_STORAGE_LOW` address for both operations.

Failed reservations at in-range fixed addresses now retain their original
error. Committed allocations are never redirected by this fallback. Existing
speculative ASLR hints above the advertised address limit and explicitly
enabled CEF compatibility layouts retain their reservation-only retry.

This corrects the shared allocator contract; it does **not** make this MSYS
build's hardcoded heap address available. Git Bash remains a device compatibility
limitation. Enabling it requires a runtime with a compatible memory layout or
guest address translation that supports this fixed range. Silently redirecting
the reservation cannot provide that translation. No FEX sources were changed.

## Validation

`tests/release/test_console_runtime.py` compiles production volume-query code
with iOS and desktop paths. It checks that iOS sends no mountmgr requests,
returns volume metadata for native callers, and handles short buffers; desktop
mountmgr queries still return their label and serial. It also exercises the
reservation retry predicate with fixed, null, out-of-range, small, and committed
requests, and checks the server-to-compositor cleanup connection and handle
conversion. The file overlay is applied twice to check idempotence.

These host regressions and the IPA build do not reproduce iPad execution.
Device validation still needs normal `dir`, `dir /b`, `vol`, a second console
after the first exits, Python `exit()`, and Git Bash launch. Confirm that
consoles disappear after exit, other windows remain interactive, and Git Bash's
remaining fixed-address failure does not affect the desktop session.
