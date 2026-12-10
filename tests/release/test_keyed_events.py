# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md.
"""Exercise process-local keyed events with Wine's actual InitOnce algorithm."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_console_runtime import production_function


ROOT = Path(__file__).resolve().parents[2]

SHIM = r'''
#include <assert.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdatomic.h>
static int test_dprintf(int fd, const char *format, ...) __attribute__((format(printf,2,3)));
static int test_dprintf(int fd, const char *format, ...)
{ (void)fd; (void)format; return 0; }
#define dprintf test_dprintf
typedef void *HANDLE;
typedef uintptr_t ULONG_PTR;
typedef uint32_t NTSTATUS, DWORD, ULONG;
typedef int BOOLEAN;
typedef struct { long long QuadPart; } LARGE_INTEGER;
typedef struct { unsigned creates, arrivals; int fail; HANDLE event; } PEB;
typedef struct { PEB *Peb; struct { HANDLE UniqueProcess; } ClientId; } TEB;
static _Thread_local TEB current_teb;
#define NtCurrentTeb() (&current_teb)
#define WINAPI
#define STATUS_SUCCESS 0
#define STATUS_PENDING 0x103u
#define STATUS_TIMEOUT 0x102u
#define STATUS_UNSUCCESSFUL 0xc0000001u
#define STATUS_NO_MEMORY 0xc0000017u
#define STATUS_OBJECT_TYPE_MISMATCH 0xc0000024u
#define STATUS_INVALID_PARAMETER 0xc000000du
#define GENERIC_READ 1
#define GENERIC_WRITE 2
#define FALSE 0
#define RTL_RUN_ONCE_CHECK_ONLY 1
#define RTL_RUN_ONCE_ASYNC 2
#define RTL_RUN_ONCE_INIT_FAILED 4
typedef struct { void *Ptr; } RTL_RUN_ONCE;
typedef int (*PRTL_RUN_ONCE_INIT_FN)(RTL_RUN_ONCE *, void *, void **);
#define ReadPointerAcquire(p) __atomic_load_n((p), __ATOMIC_ACQUIRE)
static void *InterlockedCompareExchangePointer(void **p, void *value, void *expected)
{
    __atomic_compare_exchange_n(p, &expected, value, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST);
    return expected;
}
static void identify(PEB *peb, unsigned pid)
{ current_teb.Peb=peb; current_teb.ClientId.UniqueProcess=(HANDLE)(uintptr_t)pid; }
static NTSTATUS NtCreateKeyedEvent(HANDLE *out, int access, void *attr, int flags)
{
    PEB *p=current_teb.Peb;
    assert(access==(GENERIC_READ|GENERIC_WRITE) && !attr && !flags);
    if(p->fail) return STATUS_NO_MEMORY;
    /* Deliberately collide numeric handle values across process namespaces. */
    p->event=(HANDLE)(uintptr_t)(0x2000+4*++p->creates);
    *out=p->event;
    return STATUS_SUCCESS;
}
static HANDLE keyed_event=(HANDLE)0x10; /* The initial process's native global. */
struct rendezvous {
    struct rendezvous *next;
    PEB *peb;
    HANDLE pid;
    const void *key;
    int release, matched;
    pthread_cond_t cond;
};
static pthread_mutex_t server_lock=PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t server_changed=PTHREAD_COND_INITIALIZER;
static struct rendezvous *pending;
static unsigned waits, releases;
static NTSTATUS server_keyed(HANDLE handle, const void *key, BOOLEAN alertable,
                            const LARGE_INTEGER *timeout, int release)
{
    struct rendezvous entry={0}, **link;
    PEB *p=current_teb.Peb;
    (void)alertable;
    if(!handle) handle=keyed_event;
    if(!handle || handle!=p->event) return STATUS_OBJECT_TYPE_MISMATCH;
    if(timeout) return STATUS_TIMEOUT;
    pthread_mutex_lock(&server_lock);
    if(release) releases++;
    else { waits++; p->arrivals++; pthread_cond_broadcast(&server_changed); }
    for(link=&pending;*link;link=&(*link)->next)
        if((*link)->peb==p && (*link)->pid==current_teb.ClientId.UniqueProcess &&
           (*link)->key==key && (*link)->release!=release)
        {
            struct rendezvous *peer=*link;
            *link=peer->next;
            peer->matched=1;
            pthread_cond_signal(&peer->cond);
            pthread_mutex_unlock(&server_lock);
            return STATUS_SUCCESS;
        }
    entry.peb=p; entry.pid=current_teb.ClientId.UniqueProcess;
    entry.key=key; entry.release=release;
    pthread_cond_init(&entry.cond,NULL);
    entry.next=pending; pending=&entry;
    while(!entry.matched) pthread_cond_wait(&entry.cond,&server_lock);
    pthread_cond_destroy(&entry.cond);
    pthread_mutex_unlock(&server_lock);
    return STATUS_SUCCESS;
}
static NTSTATUS ios_original_NtWaitForKeyedEvent(HANDLE h, const void *key,
                                               BOOLEAN alertable, const LARGE_INTEGER *timeout)
{ return server_keyed(h,key,alertable,timeout,0); }
static NTSTATUS ios_original_NtReleaseKeyedEvent(HANDLE h, const void *key,
                                               BOOLEAN alertable, const LARGE_INTEGER *timeout)
{ return server_keyed(h,key,alertable,timeout,1); }
'''

MAIN = r'''
static void test_registry(void)
{
    PEB owners[129]={{0}};
    HANDLE handles[128], h;
    unsigned i;
    LARGE_INTEGER timeout={0};
    for(i=0;i<128;i++)
    {
        identify(&owners[i],i+1); h=NULL;
        assert(!ios_keyed_resolve(&h) && h);
        handles[i]=h;
        /* Explicit handles bypass resolution, even when they are invalid. */
        h=(HANDLE)0x10;
        assert(!ios_keyed_resolve(&h) && h==(HANDLE)0x10 && owners[i].creates==1);
        assert(NtWaitForKeyedEvent(h,&h,FALSE,&timeout)==STATUS_OBJECT_TYPE_MISMATCH);
        assert(NtWaitForKeyedEvent(NULL,&h,FALSE,&timeout)==STATUS_TIMEOUT);
        assert(NtReleaseKeyedEvent(NULL,&h,FALSE,&timeout)==STATUS_TIMEOUT);
    }
    identify(&owners[128],129); h=NULL;
    assert(ios_keyed_resolve(&h)==STATUS_NO_MEMORY && !h && !owners[128].creates);
    /* A wrong generation must not retire a live owner's cached event. */
    ios_keyed_release_process(&owners[0],(HANDLE)999);
    identify(&owners[0],1); h=NULL;
    assert(!ios_keyed_resolve(&h) && h==handles[0] && owners[0].creates==1);
    ios_keyed_release_process(&owners[0],(HANDLE)1);
    /* A hole before another owner's entry must not duplicate that entry. */
    identify(&owners[127],128); h=NULL;
    assert(!ios_keyed_resolve(&h) && h==handles[127] && owners[127].creates==1);
    identify(&owners[128],129); h=NULL; owners[128].fail=1;
    assert(ios_keyed_resolve(&h)==STATUS_NO_MEMORY && !h);
    owners[128].fail=0;
    assert(!ios_keyed_resolve(&h) && owners[128].creates==1);
    for(i=1;i<129;i++) ios_keyed_release_process(&owners[i],(HANDLE)(uintptr_t)(i+1));
    /* Sequential launches reuse capacity, including the same PEB address. */
    for(i=0;i<512;i++)
    {
        identify(&owners[0],i+1000); h=NULL;
        assert(!ios_keyed_resolve(&h) && h);
        ios_keyed_release_process(&owners[0],(HANDLE)(uintptr_t)(i+1000));
        ios_keyed_release_process(&owners[0],(HANDLE)(uintptr_t)(i+1000));
    }
    /* Either part of the process identity changing requires a new entry. */
    identify(&owners[0],2000); h=NULL; assert(!ios_keyed_resolve(&h));
    identify(&owners[0],2001); h=NULL; assert(!ios_keyed_resolve(&h));
    assert(owners[0].creates==515);
    identify(&owners[1],2001); h=NULL; assert(!ios_keyed_resolve(&h));
    ios_keyed_release_process(&owners[0],(HANDLE)2000);
    ios_keyed_release_process(&owners[0],(HANDLE)2001);
    ios_keyed_release_process(&owners[1],(HANDLE)2001);
}

enum { WORKERS=8 };
struct init_test {
    PEB peb;
    unsigned pid;
    RTL_RUN_ONCE once;
    unsigned attempts;
    atomic_uint successes, failures;
};
static int initialize(RTL_RUN_ONCE *once, void *param, void **context)
{
    struct init_test *test=param;
    unsigned attempt=++test->attempts;
    assert(once==&test->once);
    if(attempt==1)
    {
        /* Queue every other worker's stack node in the production wait chain. */
        pthread_mutex_lock(&server_lock);
        while(test->peb.arrivals<WORKERS-1)
            pthread_cond_wait(&server_changed,&server_lock);
        pthread_mutex_unlock(&server_lock);
        return 0;
    }
    assert(attempt==2);
    *context=(void *)(uintptr_t)(test->pid*4);
    return 1;
}
static void *init_worker(void *param)
{
    struct init_test *test=param;
    void *context=NULL;
    NTSTATUS status;
    identify(&test->peb,test->pid);
    status=RtlRunOnceExecuteOnce(&test->once,initialize,test,&context);
    if(status==STATUS_UNSUCCESSFUL) atomic_fetch_add(&test->failures,1);
    else {
        assert(status==STATUS_SUCCESS && context==(void *)(uintptr_t)(test->pid*4));
        atomic_fetch_add(&test->successes,1);
    }
    return NULL;
}
static void test_contended_initialization(void)
{
    struct init_test tests[2]={0};
    pthread_t threads[2][WORKERS];
    unsigned i,j;
    tests[0].pid=3000; tests[1].pid=3001;
    for(i=0;i<2;i++) for(j=0;j<WORKERS;j++)
        assert(!pthread_create(&threads[i][j],NULL,init_worker,&tests[i]));
    for(i=0;i<2;i++) for(j=0;j<WORKERS;j++) assert(!pthread_join(threads[i][j],NULL));
    assert(!pending && waits==releases && waits>=2*(WORKERS-1));
    for(i=0;i<2;i++)
    {
        void *context=NULL;
        assert(tests[i].peb.creates==1 && tests[i].attempts==2);
        assert(atomic_load(&tests[i].failures)==1 && atomic_load(&tests[i].successes)==WORKERS-1);
        assert(!RtlRunOnceBeginInitialize(&tests[i].once,RTL_RUN_ONCE_CHECK_ONLY,&context));
        assert(context==(void *)(uintptr_t)(tests[i].pid*4));
        ios_keyed_release_process(&tests[i].peb,(HANDLE)(uintptr_t)tests[i].pid);
    }
}
int main(void)
{
    test_registry();
    test_contended_initialization();
    puts("PASS: process-local keyed events, contended InitOnce failure/retry, and lifecycle reuse");
    return 0;
}
'''


class KeyedEvents(unittest.TestCase):
    def test_process_local_events_and_contended_run_once(self):
        compiler = os.environ.get("IDECK_TEST_CC") or shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a C compiler")
        source = (ROOT / "build/ntdll-unix/sync_ios.c").read_text(encoding="utf-8")
        resolver = source[source.index("static pthread_mutex_t ios_keyed_lock"):]
        wine = (ROOT / "wine/dlls/ntdll/sync.c").read_text(encoding="utf-8")
        functions = "\n".join(production_function(wine, signature) for signature in (
            "DWORD WINAPI RtlRunOnceBeginInitialize(",
            "DWORD WINAPI RtlRunOnceComplete(",
            "DWORD WINAPI RtlRunOnceExecuteOnce("))
        with tempfile.TemporaryDirectory(prefix="ideck-keyed-events-") as directory:
            path = Path(directory)
            cfile = path / "probe.c"
            binary = path / ("probe.exe" if os.name == "nt" else "probe")
            cfile.write_text(SHIM + resolver + functions + MAIN, encoding="utf-8")
            flags = [] if os.name == "nt" else ["-fsanitize=address,undefined"]
            subprocess.run([compiler, "-std=c11", "-D_POSIX_C_SOURCE=200809L", "-Wall", "-Wextra",
                            "-Werror", "-pthread", *flags, str(cfile), "-o", str(binary)],
                           check=True, timeout=60)
            for setting in (None, "0", "1"):
                env = os.environ.copy()
                env.pop("MADEIRA_STEAM_UI_SESSION", None)
                if setting is not None:
                    env["MADEIRA_STEAM_UI_SESSION"] = setting
                subprocess.run([str(binary)], check=True, timeout=20, env=env, cwd=directory)

    def test_child_exit_retires_events_before_identity_reuse(self):
        source = (ROOT / "build/ntdll-unix/server_ios.c").read_text(encoding="utf-8")
        exit_process = production_function(source, "void process_exit_wrapper(")
        release = "ios_keyed_release_process( dead_peb, NtCurrentTeb()->ClientId.UniqueProcess )"
        self.assertLess(exit_process.index("close( ios_proc_sockets[i].fd )"), exit_process.index(release))
        self.assertLess(exit_process.index(release), exit_process.index("ios_proc_sockets[i].peb = NULL"))
        incremental = (ROOT / "build/ntdll-unix/compile_patched.sh").read_text(encoding="utf-8")
        self.assertIn('compile_one "$BUILD_DIR/sync_ios.c" "sync.o"', incremental)
        archive_loop = incremental[incremental.index("    for obj in "):]
        self.assertIn("sync.o", archive_loop.split("; do", 1)[0])


if __name__ == "__main__":
    unittest.main()
