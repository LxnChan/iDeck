/* SPDX-License-Identifier: GPL-3.0-or-later
 * Madeira Converter Exception: see LICENSE-EXCEPTION.md
 * Keep implicit keyed events local to each isolated Wine pseudo-process.
 * Original Wine source retains its own copyright/licensing through inclusion. */
#define NtWaitForKeyedEvent ios_original_NtWaitForKeyedEvent
#define NtReleaseKeyedEvent ios_original_NtReleaseKeyedEvent
#define NtCreateSection ios_original_NtCreateSection
#include "../../wine/dlls/ntdll/unix/sync.c"
#undef NtWaitForKeyedEvent
#undef NtReleaseKeyedEvent
#undef NtCreateSection
#include <pthread.h>

/* Numeric-only discriminator for a same-file second load rejected before the
 * image mapper. Never log object names, command lines or file contents, and
 * never perform an extra server call or change the original operation/result. */
NTSTATUS WINAPI NtCreateSection(HANDLE *handle, ACCESS_MASK access,
    const OBJECT_ATTRIBUTES *attr, const LARGE_INTEGER *size, ULONG protect,
    ULONG sec_flags, HANDLE file)
{
    NTSTATUS status=ios_original_NtCreateSection(handle,access,attr,size,protect,sec_flags,file);
    const char *trace=getenv("MADEIRA_CEF64_SECTION_TRACE"),*session=getenv("MADEIRA_STEAM_UI_SESSION");
    if((sec_flags & SEC_IMAGE) && trace && !strcmp(trace,"1") &&
       session && !strcmp(session,"1"))
    {
        static unsigned records;
        if(__sync_add_and_fetch(&records,1)<=2048)
            dprintf(2,"[cef64-section-create] tid=%04x pid=%04x peb=%p file=%p mapping=%p flags=%x status=%x\n",
                (unsigned)(ULONG_PTR)NtCurrentTeb()->ClientId.UniqueThread,
                (unsigned)(ULONG_PTR)NtCurrentTeb()->ClientId.UniqueProcess,
                NtCurrentTeb()->Peb,file,!status && handle?*handle:NULL,(unsigned)sec_flags,(unsigned)status);
    }
    return status;
}

/* Native globals are shared by iOS pseudo-processes, but server handles are
 * process-local. This applies to InitOnce and direct NT keyed-event callers
 * outside a diagnostic session too. The loader-created
 * global keyed_event belongs only to the initial process.
 *
 * Retire entries after the owner's server connection closes. Wine then owns
 * handle cleanup; NtClose here could target a surviving process's handle. */
static pthread_mutex_t ios_keyed_lock = PTHREAD_MUTEX_INITIALIZER;
static struct { PEB *peb; HANDLE pid, event; } ios_keyed_processes[128];
static NTSTATUS ios_keyed_resolve(HANDLE *handle)
{
    TEB *teb; unsigned i, available=128; NTSTATUS status=STATUS_NO_MEMORY;
    if (*handle) return STATUS_SUCCESS;
    teb=NtCurrentTeb();
    pthread_mutex_lock(&ios_keyed_lock);
    for(i=0;i<128;i++) {
        if(ios_keyed_processes[i].peb==teb->Peb &&
           ios_keyed_processes[i].pid==teb->ClientId.UniqueProcess) {
            *handle=ios_keyed_processes[i].event;status=STATUS_SUCCESS;break;
        }
        if(!ios_keyed_processes[i].peb && available==128) available=i;
    }
    /* Search every live entry before reusing a hole, or a surviving owner
     * could acquire a second event and strand waiters on its first one. */
    if(i==128 && available<128) {
        HANDLE event=NULL;
        status=NtCreateKeyedEvent(&event,GENERIC_READ|GENERIC_WRITE,NULL,0);
        if(!status) {
            ios_keyed_processes[available].peb=teb->Peb;
            ios_keyed_processes[available].pid=teb->ClientId.UniqueProcess;
            ios_keyed_processes[available].event=event;
            *handle=event;
            dprintf(2,"[keyed-event-local] pid=%04x peb=%p ready\n",
                    (unsigned)(ULONG_PTR)teb->ClientId.UniqueProcess,teb->Peb);
        }
    }
    pthread_mutex_unlock(&ios_keyed_lock);
    return status;
}

void ios_keyed_release_process(void *peb, HANDLE pid)
{
    unsigned i;
    pthread_mutex_lock(&ios_keyed_lock);
    for(i=0;i<128;i++)
        if(ios_keyed_processes[i].peb==peb && ios_keyed_processes[i].pid==pid)
            memset(&ios_keyed_processes[i],0,sizeof(ios_keyed_processes[i]));
    pthread_mutex_unlock(&ios_keyed_lock);
}

static void ios_keyed_observe(HANDLE requested, NTSTATUS status, const char *operation)
{
    static unsigned samples;
    if (!requested && (status & 0x80000000U) &&
        __atomic_fetch_add(&samples,1,__ATOMIC_RELAXED)<32)
        dprintf(2,"[keyed-event] op=%s status=%08x pid=%04x peb=%p\n",
                operation,(unsigned)status,(unsigned)(ULONG_PTR)NtCurrentTeb()->ClientId.UniqueProcess,
                NtCurrentTeb()->Peb);
}
NTSTATUS WINAPI NtWaitForKeyedEvent(HANDLE h,const void *key,BOOLEAN alertable,const LARGE_INTEGER *timeout)
{
    HANDLE requested=h;
    NTSTATUS status=ios_keyed_resolve(&h);
    if(!status) status=ios_original_NtWaitForKeyedEvent(h,key,alertable,timeout);
    ios_keyed_observe(requested,status,"wait");return status;
}
NTSTATUS WINAPI NtReleaseKeyedEvent(HANDLE h,const void *key,BOOLEAN alertable,const LARGE_INTEGER *timeout)
{
    HANDLE requested=h;
    NTSTATUS status=ios_keyed_resolve(&h);
    if(!status) status=ios_original_NtReleaseKeyedEvent(h,key,alertable,timeout);
    ios_keyed_observe(requested,status,"release");return status;
}
