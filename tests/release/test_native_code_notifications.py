# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise Wine's native-code notification boundary with real mutexes.

A cache flush inside a locked guest invalidation used to reenter that same
cache. Native ownership must stop the recursion without skipping the syscall
or losing guest JIT, image, unknown-range, or global invalidations.
"""
import importlib.util
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from test_fault_page_repair import function

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "native_notification_overlay", ROOT / "build/wine-pe/apply-loader-patches.py")
overlay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overlay)

SHIM = r'''
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>
#include <pthread.h>
typedef int32_t NTSTATUS, LONG;
typedef uint32_t ULONG, UINT;
typedef uintptr_t ULONG_PTR;
typedef size_t SIZE_T;
typedef void *HANDLE;
typedef int BOOL, BOOLEAN;
#define TRUE 1
#define FALSE 0
#define STATUS_SUCCESS 0
#define STATUS_INVALID_PARAMETER ((NTSTATUS)0xc000000d)
#define WINAPI
#define SYSCALL_API
#define ERR(...) ((void)0)
static LONG InterlockedIncrement(LONG *p) { return __atomic_add_fetch(p, 1, __ATOMIC_RELAXED); }
static void *ios_jit_rx_base_global = (void *)0x148000000ULL;
struct ios_tail_carve { size_t off, size; int free; };
static struct ios_tail_carve ios_tail_carves[4];
static unsigned ios_tail_carve_n;
static pthread_mutex_t ios_tail_carve_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t cache_lock = PTHREAD_MUTEX_INITIALIZER;
static unsigned notifications, reentered, hardware_flushes, queries, recycled;
static unsigned force_unknown, raw_failure;
static uintptr_t __wine_unixlib_handle = 1;
static void (*pBTCpu64IosAddAliasMapping)(void);
static void binding(void) {}
static NTSTATUS __wine_unix_call(uintptr_t handle, unsigned ordinal, void *args);
static void observe(const void *addr, SIZE_T size)
{
    (void)addr; (void)size;
    notifications++;
    if (pthread_mutex_trylock(&cache_lock)) reentered++;
    else pthread_mutex_unlock(&cache_lock);
}
static void alloc_callback(void *addr, SIZE_T size, ULONG type, ULONG prot, BOOL after, NTSTATUS status)
{ (void)type; (void)prot; (void)after; (void)status; observe(addr, size); }
static void free_callback(void *addr, SIZE_T size, ULONG type, BOOL after, NTSTATUS status)
{ (void)type; (void)after; (void)status; observe(addr, size); }
static void (*pNotifyMemoryAlloc)(void *,SIZE_T,ULONG,ULONG,BOOL,NTSTATUS) = alloc_callback;
static void (*pNotifyMemoryFree)(void *,SIZE_T,ULONG,BOOL,NTSTATUS) = free_callback;
static void (*pNotifyMemoryProtect)(void *,SIZE_T,ULONG,BOOL,NTSTATUS) = free_callback;
static void (*pBTCpu64FlushInstructionCache)(const void *,SIZE_T) = observe;
static void (*pFlushInstructionCacheHeavy)(const void *,SIZE_T) = observe;
static void (*pBTCpu64NotifyMemoryDirty)(void *,SIZE_T);
static void dirty_callback(void *addr, SIZE_T size) { observe(addr, size); }
typedef struct { int InSyscallCallback; } CHPE_V2_CPU_AREA_INFO;
static CHPE_V2_CPU_AREA_INFO cpu_area;
static CHPE_V2_CPU_AREA_INFO *get_arm64ec_cpu_area(void) { return &cpu_area; }
static BOOL emulator_detached;
static BOOL RtlIsCurrentProcess(HANDLE process) { return process == (HANDLE)1; }
static NTSTATUS syscall_NtFlushInstructionCache(HANDLE process, const void *addr, SIZE_T size)
{ (void)process; (void)addr; (void)size; hardware_flushes++; return raw_failure; }
enum { CrossProcessPreVirtualAlloc, CrossProcessPostVirtualAlloc,
       CrossProcessPreVirtualFree, CrossProcessPostVirtualFree,
       CrossProcessPreVirtualProtect, CrossProcessPostVirtualProtect,
       CrossProcessFlushCache, CrossProcessFlushCacheHeavy, CrossProcessMemoryWrite };
typedef struct { uintptr_t addr; SIZE_T size; ULONG args[3]; UINT id, next; } CROSS_PROCESS_WORK_ENTRY;
typedef struct { int work_list, free_list; CROSS_PROCESS_WORK_ENTRY entries[1]; } CROSS_PROCESS_WORK_LIST;
typedef struct { void *CrossProcessWorkList; } CHPEV2_PROCESS_INFO;
static CHPEV2_PROCESS_INFO process_info;
static struct { CHPEV2_PROCESS_INFO *ChpeV2ProcessInfo; } peb = { &process_info };
#define RtlGetCurrentPeb() (&peb)
static CROSS_PROCESS_WORK_LIST queue;
static BOOLEAN queue_flush;
static CROSS_PROCESS_WORK_ENTRY *RtlWow64PopAllCrossProcessWorkFromWorkList(int *list, BOOLEAN *flush)
{ (void)list; *flush = queue_flush; return queue.entries; }
static void RtlWow64PushCrossProcessWorkOntoFreeList(int *list, CROSS_PROCESS_WORK_ENTRY *entry)
{ (void)list; (void)entry; recycled++; }
#define CROSS_PROCESS_LIST_ENTRY(list, next) (&queue.entries[(next)-1])
static BOOL ios_bulk_protect_suppressed(const char *via, const void *addr, SIZE_T size, ULONG prot)
{ (void)via; (void)addr; (void)size; (void)prot; return FALSE; }
static void send_cross_process_notification(HANDLE process, unsigned id, const void *addr, SIZE_T size, unsigned count)
{
    (void)process; (void)count;
    queue.entries[0] = (CROSS_PROCESS_WORK_ENTRY){ (uintptr_t)addr, size, {0}, id, 0 };
}
'''

HARNESS = r'''
static NTSTATUS __wine_unix_call(uintptr_t handle, unsigned ordinal, void *args)
{
    assert(handle == 1 && ordinal == 14);
    queries++;
    if (force_unknown) return STATUS_INVALID_PARAMETER;
    return unixcall_ios_query_emulator_range(args);
}
static unsigned owns(uintptr_t address, uint64_t length)
{
    struct ios_query_emulator_range_params p = {sizeof(p), 1, address, length, 99, 0};
    assert(!unixcall_ios_query_emulator_range(&p));
    return p.native;
}
static void cross(unsigned id, uintptr_t address, size_t length)
{
    send_cross_process_notification((HANDLE)2, id, (void *)address, length, 0);
    ProcessPendingCrossProcessEmulatorWork();
}
int main(void)
{
    const uintptr_t low = 0x134004000ULL, tail = 0x170000000ULL;
    const uintptr_t guest = 0x718bfc8000ULL, image = 0x150146000ULL;
    ios_tail_carves[0] = (struct ios_tail_carve){low - (uintptr_t)ios_jit_rx_base_global, 0x1000000, 0};
    ios_tail_carves[1] = (struct ios_tail_carve){tail - (uintptr_t)ios_jit_rx_base_global, 0x4000, 1};
    ios_tail_carve_n = 2;
    pBTCpu64IosAddAliasMapping = binding;
    pBTCpu64NotifyMemoryDirty = dirty_callback;
    process_info.CrossProcessWorkList = &queue;
    assert(sizeof(struct ios_query_emulator_range_params) == 32);
    assert(owns(low, 0) && owns(low, 0x1000000));
    assert(owns(0x134d3e000ULL, 4)); /* Device's native patch flush. */
    assert(owns(tail + 0x3fff, 1)); /* Retired native ownership survives free. */
    assert(!owns(low - 1, 2) && !owns(low + 0x1000000, 0));
    assert(!owns(tail + 0x3fff, 2) && !owns(tail, 0x4001));
    assert(!owns(guest, 4) && !owns(image, 4));
    assert(!owns(0, 0) && !owns(low, UINT64_MAX) && !owns(UINTPTR_MAX, 1));
    struct ios_query_emulator_range_params bad = {31, 1, low, 4, 0, 0};
    assert(unixcall_ios_query_emulator_range(&bad) == STATUS_INVALID_PARAMETER);
    bad.size = sizeof(bad); bad.version = 2;
    assert(unixcall_ios_query_emulator_range(&bad) == STATUS_INVALID_PARAMETER);
    assert(unixcall_ios_query_emulator_range(NULL) == STATUS_INVALID_PARAMETER);
    /* A donor transferred out of the native ledger must notify as guest code. */
    ios_tail_carve_n = 1;
    assert(!owns(tail, 4));
    ios_tail_carve_n = 2;

    /* Model a guest SMC invalidation holding its real, nonrecursive cache lock.
     * Disabling ownership recreates the original recursive callback. */
    pthread_mutex_lock(&cache_lock);
    force_unknown = 1;
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)0x134d3e000ULL, 4));
    assert(reentered == 1 && notifications == 1 && hardware_flushes == 1);
    force_unknown = 0;
    notifications = reentered = 0;
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)0x134d3e000ULL, 4));
    assert(!notifications && !reentered && hardware_flushes == 2);
    for (unsigned after = 0; after < 2; after++) {
        ios_notify_memory_alloc((void *)low, 0x1000, 0, 0x40, after, 0);
        ios_notify_memory_free((void *)low, 0, 0x8000, after, 0);
        ios_notify_memory_protect((void *)low, 0x1000, 0x20, after, 0);
    }
    for (unsigned id = 0; id <= CrossProcessMemoryWrite; id++) cross(id, low, 4);
    assert(!notifications && !reentered && recycled == 9);
    assert(!cpu_area.InSyscallCallback);
    pthread_mutex_unlock(&cache_lock);

    /* Representative CoreCLR/Mono guest JIT pages and PE copies in the SAME
     * pool retain notifications. Global flushes and mixed ranges do as well. */
    for (unsigned id = 0; id <= CrossProcessMemoryWrite; id++) cross(id, guest, 4);
    assert(notifications == 9 && !reentered && recycled == 18);
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)guest, 4));
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)image, 4));
    assert(!NtFlushInstructionCache((HANDLE)1, NULL, 0));
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)(tail + 0x3fff), 2));
    assert(notifications == 13 && hardware_flushes == 6);
    ios_notify_memory_alloc((void *)guest, 4, 0, 0x40, 0, 0);
    ios_notify_memory_free((void *)guest, 0, 0x8000, 1, 0);
    ios_notify_memory_protect((void *)guest, 4, 0x20, 1, 0);
    assert(notifications == 16);
    /* A remote operation must classify in the receiving process. */
    assert(!NtFlushInstructionCache((HANDLE)2, (void *)guest, 4));
    assert(notifications == 16);
    ProcessPendingCrossProcessEmulatorWork();
    assert(notifications == 17);
    queue_flush = 1;
    ProcessPendingCrossProcessEmulatorWork();
    assert(notifications == 18); /* Work-list overflow flushes everything. */
    queue_flush = 0;
    unsigned before_queries = queries;
    raw_failure = 1;
    assert(NtFlushInstructionCache((HANDLE)1, (void *)guest, 4) == 1);
    assert(notifications == 18 && queries == before_queries);
    raw_failure = 0;
    pBTCpu64IosAddAliasMapping = NULL;
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)low, 4));
    assert(notifications == 19 && queries == before_queries); /* Other hosts. */
    pBTCpu64IosAddAliasMapping = binding;
    __wine_unixlib_handle = 0;
    ios_notify_flush_cache((void *)low, 4);
    assert(notifications == 20 && queries == before_queries);
    __wine_unixlib_handle = 1;
    emulator_detached = TRUE;
    assert(!NtFlushInstructionCache((HANDLE)1, (void *)guest, 4));
    assert(notifications == 20 && !cpu_area.InSyscallCallback);
    return 0;
}
'''


class NativeCodeNotifications(unittest.TestCase):
    def test_production_notification_reentry_and_guest_coverage(self):
        wine = Path(os.environ.get("IDECK_TEST_WINE_SOURCE", ROOT / "wine"))
        if not (wine / "dlls/ntdll/signal_arm64ec.c").is_file():
            self.skipTest("Requires the pinned Wine checkout")
        compiler = shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a host C compiler (present in IPA CI)")
        with tempfile.TemporaryDirectory(prefix="ideck-native-notify-") as directory:
            work = Path(directory)
            source = work / "dlls/ntdll"
            source.mkdir(parents=True)
            for name in ("loader.c", "signal_arm64ec.c", "unixlib.h"):
                shutil.copyfile(wine / "dlls/ntdll" / name, source / name)
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            overlay.apply(work)
            patched = (source / "signal_arm64ec.c").read_bytes()
            overlay.apply(work)
            self.assertEqual(patched, (source / "signal_arm64ec.c").read_bytes())
            pe = patched.decode()
            header = (source / "unixlib.h").read_text(encoding="utf-8")
            params = function(header, "struct ios_query_emulator_range_params\n") + ";\n"
            native = function((ROOT / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8"),
                              "NTSTATUS unixcall_ios_query_emulator_range(")
            start = pe.index("static BOOL ios_emulator_native_range(")
            end = pe.index("/**********************************************************************", start)
            production = "\n".join((
                function(pe, "static inline BOOL enter_syscall_callback("),
                function(pe, "static inline void leave_syscall_callback("), pe[start:end],
                function(pe, "NTSTATUS SYSCALL_API NtFlushInstructionCache("),
                function(pe, "void WINAPI ProcessPendingCrossProcessEmulatorWork(")))
            # Every callback invocation, including cross-process and early-return
            # paths, must go through the shared boundary exactly once.
            for name in ("pNotifyMemoryAlloc", "pNotifyMemoryFree", "pNotifyMemoryProtect",
                         "pBTCpu64FlushInstructionCache", "pFlushInstructionCacheHeavy",
                         "pBTCpu64NotifyMemoryDirty"):
                self.assertEqual(pe.count(name + "("), 1, name)
            enum = header.split("enum ntdll_unix_funcs", 1)[1].split("};", 1)[0]
            enum = re.sub(r"/\*.*?\*/", "", enum, flags=re.S)
            entries = re.findall(r"\bunix_\w+", enum)
            self.assertEqual(entries.index("unix_ios_query_emulator_range"), 14)
            loader = (ROOT / "build/ntdll-unix/loader_ios.c").read_text(encoding="utf-8")
            tables = re.findall(r"(?:static )?const unixlib_entry_t unix_call_(?:wow64_)?funcs\[\] =\s*\{(.*?)\};", loader, re.S)
            self.assertEqual(len(tables), 3)
            for table in tables:
                table = re.sub(r"/\*.*?\*/", "", table, flags=re.S)
                self.assertEqual(len([entry for entry in table.split(",") if entry.strip()]), 15)
            self.assertIn("ios_wrap_unix_call(14, a, unixcall_ios_query_emulator_range)", loader)
            program = SHIM + params + "enum { unix_ios_query_emulator_range = 14 };\n" + native + production + HARNESS
            path = work / "notifications.c"
            path.write_text(program, encoding="utf-8")
            executable = work / ("notifications.exe" if os.name == "nt" else "notifications")
            subprocess.run([compiler, "-std=c11", "-Werror", "-pthread", str(path), "-o", str(executable)],
                           check=True, text=True, timeout=30)
            subprocess.run([str(executable)], check=True, capture_output=True, text=True, timeout=10)


if __name__ == "__main__":
    unittest.main()
