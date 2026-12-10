# Process-local implicit keyed events

Wine's `NtWaitForKeyedEvent(NULL, ...)` and `NtReleaseKeyedEvent(NULL, ...)`
use an implicit default event. Its numeric handle is local to the calling
Wine process. iDeck's pseudo-processes share native globals, so the
loader-created `keyed_event` cannot be reused by a child process.

Previously, `sync_ios.c` selected a process-local event only when
`MADEIRA_STEAM_UI_SESSION=1`. Ordinary application launches could interpret
the initial process's handle as a different object in the child, returning
`STATUS_OBJECT_TYPE_MISMATCH` (`0xc0000024`).

## Observed failure

Build 362 (`933c875`) successfully adopted the full 48 GiB guest reservation
and created the Unreal game window. Its media audio decoder thread then
faulted in the ARM64EC `ntdll.dll` implementation of
`RtlRunOnceExecuteOnce`, RVA `0x69468`, reading address `1`.

The shipped DLL's instruction at that RVA reads the next stack node while
`RtlRunOnceComplete` is inlined into the failed-initializer path. The previous
`NtReleaseKeyedEvent` returned `STATUS_OBJECT_TYPE_MISMATCH`. Wine's RunOnce
algorithm expects an implicit keyed wait to block until released. A failed
wait instead lets the waiting thread reuse its stack node while it remains
linked, corrupting the completion chain. Media initialization exposed the
synchronization fault; a graphics allocation failure did not cause this
exception.

## Shared fix

Both NT entry points now resolve implicit handles by `(TEB->Peb, process ID)`
for every application. Explicit handles and their original status results
pass through unchanged. ARM64EC and WoW64 calls reach these same native
wrappers. All `RtlRunOnceBeginInitialize`, `RtlRunOnceComplete`, and
`RtlRunOnceExecuteOnce` callers benefit, including media and COM users.
The current Wine SRW and condition-variable implementations use
`RtlWaitOnAddress`; they do not need a separate keyed-event change.

The resolver serializes event creation across threads. It searches all live
identities before reusing an empty slot, preventing duplicate defaults when
an earlier owner exits. Child exit retires only the matching identity after
closing its server connection and before publishing the process slot as
available. Wine's server closes the actual handles; native teardown does
not call `NtClose` using another process's namespace.

The registry retains its 128-live-owner bound and returns an allocation error
on exhaustion without falling back to a foreign handle. Retiring exited
owners makes this a simultaneous-owner bound rather than a session launch
limit. Incremental native builds refresh `sync.o` with `server.o`.

## Validation and limits

`tests/release/test_keyed_events.py` compiles the production resolver,
wrappers, and Wine RunOnce functions. Two simulated processes deliberately
reuse the same numeric handle values. Eight concurrent callers in each
process exercise failed initialization, stack waiter release, successful
retry, and completed context lookup. Other cases cover explicit invalid
handles, timeouts, creation failure, capacity exhaustion, identity changes,
holes before surviving entries, and 512 sequential launches with idempotent
retirement. The harness runs with the Steam session variable absent, `0`,
and `1`; POSIX hosts also enable ASan and UBSan.

These host cases model server rendezvous; they do not run the iOS syscall
dispatcher, GPU, or the game. A new device run is still needed to validate
startup beyond this exception. The observed H.264 decoder rejection is a
separate media capability limitation; this synchronization fix does not add
codecs or establish that every movie can play.

Recovery checkpoint: `checkpoint/default-keyed-events-20261210-152810`
at `933c875`. Existing local changes were preserved separately before editing.
