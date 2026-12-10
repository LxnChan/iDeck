# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise the actual native arena planner and the launch-time PE classifier."""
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
#include <errno.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef uintptr_t ULONG_PTR;
typedef size_t SIZE_T;
typedef uint64_t mach_vm_address_t, mach_vm_size_t;
typedef int kern_return_t, mach_msg_type_number_t, task_t;
typedef struct { uint64_t max_address; } task_vm_info_data_t;
typedef void *task_info_t;
typedef struct { void *LowestStartingAddress, *HighestEndingAddress; size_t Alignment; } MEM_ADDRESS_REQUIREMENTS;
typedef struct { int Type; void *Pointer; } MEM_EXTENDED_PARAMETER;
typedef unsigned int NTSTATUS;
#define TASK_VM_INFO 1
#define TASK_VM_INFO_COUNT 1
#define KERN_SUCCESS 0
#define KERN_FAILURE 1
#define VM_FLAGS_FIXED 0
#define VM_FLAGS_ANYWHERE 1
#define MEMORY_OBJECT_NULL 0
#define PROT_NONE 0
#define VM_PROT_ALL 7
#define VM_INHERIT_COPY 1
#define MEM_RESERVE 0x2000
#define MEM_RESERVE_PLACEHOLDER 0x40000
#define PAGE_NOACCESS 1
#define MemExtendedParameterAddressRequirements 1
#define MAP_FAILED ((void *)-1)
#define ARRAY_SIZE(a) (sizeof(a)/sizeof((a)[0]))
#define ERR(...) ((void)0)
#define dprintf(...) ((void)0)
static void *host_addr_space_limit = (void *)0x8000000000ULL;
static ULONG_PTR ios_cage_base = 0x7200000000ULL;
#define IOS_CAGE_BASE ios_cage_base
#define IOS_CAGE_REAL_SIZE 0x1ffff0000ULL
static int ios_cage_holdback_live, ios_sc_layout_mode, ios_sc_brp_layout;
static ULONG_PTR ios_fex_arena_base_unix, ios_fex_arena_end_unix;
static ULONG_PTR ios_guest_tail_base;
static SIZE_T ios_guest_tail_size;
static uint64_t ios_layerkit_lo, ios_layerkit_hi;
static int cef_owned, steam_layout, reject_registration;
static long long arena_cap;
static const char *request, *automatic, *arena_option;
static char published_base[64], published_size[64];
static const char *test_getenv(const char *key)
{
    if (!strcmp(key,"MADEIRA_GUEST_RESERVE_MB")) return request;
    if (!strcmp(key,"WINE_IOS_GUEST_RESERVE_MB")) return automatic;
    if (!strcmp(key,"MADEIRA_FEX_ARENA")) return arena_option;
    return NULL;
}
#define getenv test_getenv
static int test_setenv(const char *key, const char *value, int overwrite)
{
    (void)overwrite;
    if (!strcmp(key,"WINE_IOS_FEX_ARENA_BASE")) strcpy(published_base,value);
    if (!strcmp(key,"WINE_IOS_FEX_ARENA_SIZE")) strcpy(published_size,value);
    return 0;
}
#define setenv test_setenv
static long long madeira_cfg_int(const char *key, long long fallback)
{ return !strcmp(key,"arena-mb") ? arena_cap : fallback; }
static int ios_cef64_owned_layout(void) { return cef_owned; }
static int ios_steam64_layout(void) { return steam_layout; }
static task_t mach_task_self(void) { return 1; }
static int task_info(task_t t, int flavor, task_info_t out, mach_msg_type_number_t *count)
{ (void)t; (void)flavor; (void)count; ((task_vm_info_data_t *)out)->max_address=(uintptr_t)host_addr_space_limit; return 0; }
struct region { uint64_t base, size; };
static struct region regions[32];
static unsigned int region_count;
static int occupied(uint64_t base, uint64_t size)
{
    unsigned int i;
    for (i=0; i<region_count; i++)
        if (base < regions[i].base+regions[i].size && regions[i].base < base+size) return 1;
    return 0;
}
static int mach_vm_map(task_t task, mach_vm_address_t *addr, mach_vm_size_t size,
    uint64_t mask, int flags, int object, uint64_t offset, int copy, int prot, int maxprot, int inherit)
{
    uint64_t candidate = (*addr+mask)&~mask;
    (void)task; (void)object; (void)offset; (void)copy; (void)prot; (void)maxprot; (void)inherit;
    for (; candidate+size <= (uintptr_t)host_addr_space_limit; candidate += 0x10000)
    {
        if (candidate >= 0x7000000000ULL && !occupied(candidate,size))
        { regions[region_count++] = (struct region){candidate,size}; *addr=candidate; return 0; }
        if (flags == VM_FLAGS_FIXED) break;
    }
    return 1;
}
static int mach_vm_deallocate(task_t task, mach_vm_address_t addr, mach_vm_size_t size)
{
    unsigned int i; (void)task;
    for(i=0;i<region_count;i++) if(regions[i].base==addr && regions[i].size==size)
    { regions[i]=regions[--region_count]; return 0; }
    assert(!"deallocating a foreign mapping"); return 1;
}
static void *anon_mmap_tryfixed(void *base, size_t size, int prot, int flags)
{
    mach_vm_address_t addr=(uintptr_t)base; (void)prot; (void)flags;
    if(mach_vm_map(1,&addr,size,0,VM_FLAGS_FIXED,0,0,0,0,0,0)) return MAP_FAILED;
    return (void *)(uintptr_t)addr;
}
#define anon_mmap_fixed anon_mmap_tryfixed
static int mmap_add_fex_reserved_area(void *base, size_t size)
{ (void)base; (void)size; if(reject_registration) { reject_registration=0; return 0; } return 1; }
#define STEAM64_FEX_BASE 0x7c00000000ULL
#define STEAM64_FEX_SIZE 0x400000000ULL
#define STEAM64_FURNITURE_END 0x7400000000ULL
static int madeira_cef64_hold_get(int which,uint64_t *base,uint64_t *size)
{ (void)which; *base=STEAM64_FEX_BASE; *size=STEAM64_FEX_SIZE; return 1; }
static int madeira_cef64_hold_claim(int which) { (void)which; return 1; }
static int ios_sc_pa_hold_arena(mach_vm_address_t *addr, SIZE_T *size)
{ (void)addr; (void)size; return 0; }
static void ios_sc_pa_drop_hold(void) {}
#define NtCurrentProcess() 0
static NTSTATUS NtAllocateVirtualMemoryEx(int process,void **base,SIZE_T *size,int type,int prot,MEM_EXTENDED_PARAMETER *p,int n)
{ (void)process;(void)base;(void)size;(void)type;(void)prot;(void)p;(void)n;return 1; }
'''

MAIN = r'''
int main(int argc, char **argv)
{
    int mode=argc>1?atoi(argv[1]):0;
    mach_vm_address_t guest=0x7400000000ULL;
    automatic="49152";
    if(mode==1) automatic=NULL;
    if(mode==2) request="0";
    if(mode==3) arena_cap=8192;
    if(mode==4) automatic="49152junk";
    if(mode==5) host_addr_space_limit=(void *)0xfc0000000ULL;
    if(mode==6) ios_sc_layout_mode=2;
    if(mode==7) cef_owned=1;
    if(mode==8) steam_layout=1;
    if(mode==9) arena_option="0";
    if(mode==10) arena_option="probe";
    assert(ios_compact_guest_layout() == (mode==0 || mode>=11));
    if(mode>=5 && mode<=10) return 0;
    regions[region_count++] = (struct region){0x7000000000ULL,0x4b1ac000ULL};
    if(mode==11) regions[region_count++] = (struct region){0x7300000000ULL,0x10000};
    if(mode==12) reject_registration=1;
    /* Build 357 reserved the arena only after this top-down thread state.
     * Reproduce that ordering separately, then exercise the production boot
     * helper before allocating the same initial TEB/PEB region. */
    /* Build 361 measured a 32 GiB tag-51 span that includes the compact
     * candidate. Its advisory relocation moved the arena into the guest tail. */
    if(mode==14) {
        ios_layerkit_lo=0x7047248000ULL;
        ios_layerkit_hi=0x7847248000ULL;
    }
    if(mode==15) regions[region_count++] = (struct region){0x7c00000000ULL,0x10000};
    if(mode!=13) ios_reserve_initial_address_space();
    mach_vm_address_t thread_state=0x73ffdf0000ULL;
    while(occupied(thread_state,0x200000)) thread_state-=0x10000;
    assert(!mach_vm_map(1,&thread_state,0x200000,0xffff,VM_FLAGS_FIXED,0,0,0,0,0,0));
    unsigned int before=region_count;
    ios_reserve_fex_arena();
    if(mode!=13) {
        unsigned int after=region_count;
        ios_reserve_fex_arena();
        assert(region_count==after);
        if(mode==0) assert(before==after);
    }
    assert(strtoull(published_base,NULL,16)==ios_fex_arena_base_unix);
    assert(strtoull(published_size,NULL,16)==ios_fex_arena_end_unix-ios_fex_arena_base_unix);
    if(mode==0 || mode==14 || mode==15)
    {
        assert(ios_fex_arena_base_unix==0x7200000000ULL);
        assert(ios_fex_arena_end_unix==0x7400000000ULL);
        if(mode==15) {
            assert(!ios_guest_tail_size);
            assert(occupied(0x7c00000000ULL,0x10000));
        } else {
            assert(ios_guest_tail_base==0x7400000000ULL);
            assert(ios_guest_tail_size==0xc00000000ULL);
            /* The 32 MiB spill in build 361 must not fragment this hold. */
            mach_vm_address_t spill=0x7c00000000ULL;
            assert(mach_vm_map(1,&spill,0x2000000,0xffff,VM_FLAGS_FIXED,0,0,0,0,0,0));
            assert(occupied(guest,0xc00000000ULL));
        }
    }
    else
    {
        if(mode==3) assert(ios_fex_arena_end_unix-ios_fex_arena_base_unix==0x200000000ULL);
        else {
            assert(ios_fex_arena_base_unix==0x7c00000000ULL);
            assert(ios_fex_arena_end_unix==0x8000000000ULL);
        }
        assert(mach_vm_map(1,&guest,0xc00000000ULL,0xffff,VM_FLAGS_FIXED,0,0,0,0,0,0));
        if(mode==11) assert(occupied(0x7300000000ULL,0x10000));
        if(mode==12) assert(ios_cage_holdback_live);
    }
    return 0;
}
'''


class GuestArenaTests(unittest.TestCase):
    def compile_run(self, code, modes):
        cc = os.environ.get('IDECK_TEST_CC') or shutil.which('cc') or shutil.which('clang')
        if not cc:
            self.skipTest('A host C compiler is required')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'arena.c').write_text(code, encoding='utf-8')
            exe = path / ('arena.exe' if os.name == 'nt' else 'arena')
            built = subprocess.run([cc, '-std=c11', '-O0', str(path / 'arena.c'), '-o', str(exe)],
                                   capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            for mode in modes:
                with self.subTest(mode=mode):
                    result = subprocess.run([str(exe), str(mode)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_production_arena_preserves_guest_tail_and_legacy_fallbacks(self):
        source = (ROOT / 'build/ntdll-unix/virtual_ios.c').read_text(encoding='utf-8')
        code = SHIM + production_function(source, 'static int ios_compact_guest_layout(')
        code += production_function(source, 'void ios_reserve_fex_arena(void)\n{')
        code += production_function(source, 'static void ios_reserve_guest_tail(')
        code += production_function(source, 'static void ios_reserve_initial_address_space(') + MAIN
        init = production_function(source, 'void virtual_init(')
        self.assertLess(init.index('ios_reserve_initial_address_space();'), init.index('ios_wow_session_start();'))
        self.compile_run(code, range(16))

    def test_guest_tail_adoption_preserves_backing_and_allocation_constraints(self):
        source = (ROOT / 'build/ntdll-unix/virtual_ios.c').read_text(encoding='utf-8')
        code = SHIM + r'''
typedef unsigned int ULONG;
typedef int BOOL;
struct file_view { void *base; SIZE_T size; unsigned int protect; };
static struct file_view adopted;
static int view_exists, reject_view, create_calls;
static ULONG_PTR granularity_mask=0xffff;
static void *address_space_limit=(void *)0x8000000000ULL;
#define MEM_TOP_DOWN 0x100000
#define MEM_COMMIT 0x1000
static struct file_view *find_view_range(void *base, SIZE_T size)
{ (void)base; (void)size; return view_exists ? &adopted : NULL; }
static NTSTATUS create_view(struct file_view **view,void *base,SIZE_T size,unsigned int vprot)
{
    create_calls++;
    if(reject_view) return 0xc0000017u;
    adopted=(struct file_view){base,size,vprot}; *view=&adopted; view_exists=1; return 0;
}
'''
        code += production_function(source, 'static inline BOOL is_beyond_limit(')
        code += production_function(source, 'static int ios_guest_tail_adopt_view(')
        code += r'''
int main(int argc,char **argv)
{
    int mode=argc>1?atoi(argv[1]):0;
    void *base=NULL;
    struct file_view *view=NULL;
    NTSTATUS status=0xdeadbeef;
    SIZE_T size=0xc00000000ULL;
    ULONG type=MEM_RESERVE|MEM_TOP_DOWN, protect=PAGE_NOACCESS, attributes=0;
    ULONG_PTR low=0,high=0,align=0;
    ios_guest_tail_base=0x7400000000ULL;
    ios_guest_tail_size=size;
    if(mode==1) size=0x2000000; /* Build 361's early spill must not consume it. */
    if(mode==2) size+=0x10000;
    if(mode==3) base=(void *)0x7500000000ULL;
    if(mode==4) low=0x7400010000ULL;
    if(mode==5) high=0x7fffff0000ULL;
    if(mode==6) align=0x800000000ULL;
    if(mode==7) type|=MEM_COMMIT;
    if(mode==8) type|=MEM_RESERVE_PLACEHOLDER;
    if(mode==9) protect=4;
    if(mode==10) attributes=1;
    if(mode==11) view_exists=1;
    if(mode==12) reject_view=1;
    if(mode==13) { base=(void *)ios_guest_tail_base; low=ios_guest_tail_base; high=0x8000000000ULL; align=0x10000; }
    if(mode==14) type=MEM_RESERVE;
    if(mode==15) host_addr_space_limit=(void *)0x7fffffffffULL;
    if(mode==16) address_space_limit=(void *)0x7fffffffffULL;
    int handled=ios_guest_tail_adopt_view(&view,&base,size,type,protect,0,low,high,align,attributes,&status);
    if(mode==0 || mode==13 || mode==14) {
        assert(handled && !status && !ios_guest_tail_size && create_calls==1);
        assert(view==&adopted && base==(void *)0x7400000000ULL);
        assert(view->size==0xc00000000ULL && view->protect==0);
        assert(!ios_guest_tail_adopt_view(&view,&base,size,type,protect,0,low,high,align,attributes,&status));
        assert(create_calls==1);
    } else if(mode==12) {
        assert(handled && status==0xc0000017u && ios_guest_tail_size==size);
        reject_view=0;
        assert(ios_guest_tail_adopt_view(&view,&base,size,type,protect,0,low,high,align,attributes,&status));
        assert(!status && !ios_guest_tail_size && create_calls==2);
    } else {
        assert(!handled && status==0xdeadbeef && !create_calls);
        assert(ios_guest_tail_size==0xc00000000ULL);
    }
    return 0;
}
'''
        allocator = production_function(source, 'static NTSTATUS allocate_virtual_memory(')
        self.assertLess(allocator.index('server_enter_uninterrupted_section('),
                        allocator.index('ios_guest_tail_adopt_view('))
        self.assertLess(allocator.index('ios_guest_tail_adopt_view('),
                        allocator.index('server_leave_uninterrupted_section('))
        for entry in ('NTSTATUS WINAPI NtAllocateVirtualMemory(', 'NTSTATUS WINAPI NtAllocateVirtualMemoryEx('):
            self.assertIn('allocate_virtual_memory(', production_function(source, entry))
        self.compile_run(code, range(17))

    def test_production_classifier_and_bootstrap_lookup(self):
        swift = shutil.which('swiftc')
        if not swift:
            self.skipTest('Swift is required; exercised by the macOS IPA build')
        source = (ROOT / 'app/Madeira/LibraryBCD.swift').read_text(encoding='utf-8')
        enum = source[source.index('enum GuestAddressSpace {'):source.index('/// What a launch exports')]
        code = 'import Foundation\n' + enum + r'''
func fixture() -> Data {
    var data=Data(repeating: 0, count: 1024)
    func put(_ offset: Int, _ value: Int, _ count: Int) {
        for index in 0..<count { data[offset+index]=UInt8((value >> (index*8)) & 255) }
    }
    put(0,0x5a4d,2); put(60,64,4); put(64,0x4550,4)
    put(68,0x8664,2); put(70,1,2); put(84,240,2); put(88,0x20b,2)
    put(344,256,4); put(348,512,4); put(364,0x20000000,4)
    data.replaceSubrange(512..<518, with: [0x41,0xbc,0xff,0xff,0xff,0x7f])
    data.replaceSubrange(530..<534, with: [0x49,0x0f,0xbd,0xcc])
    data.replaceSubrange(550..<558, with: [0x48,0x8d,0x14,0x40,0x48,0xc1,0xe2,0x04])
    let marker=Data("MallocBinned3.cpp\0".utf8)
    data.replaceSubrange(800..<(800+marker.count),with:marker)
    let wide=Data("Binned3\0".utf16.flatMap { [UInt8($0 & 255),UInt8($0 >> 8)] })
    data.replaceSubrange(900..<(900+wide.count),with:wide)
    return data
}
let valid=fixture()
precondition(GuestAddressSpace.reservationMiB(in:valid)==49152)
for offset in [0,64,68,88,367,512,530,550,800,900] {
    var bad=valid; bad[offset]=0
    precondition(GuestAddressSpace.reservationMiB(in:bad)==nil,"accepted corrupt input at \(offset)")
}
precondition(GuestAddressSpace.reservationMiB(in:Data())==nil)
let root=FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
defer { try? FileManager.default.removeItem(at:root) }
let child=root.appendingPathComponent("Project/Binaries/Win64/AnyName.exe")
try FileManager.default.createDirectory(at:child.deletingLastPathComponent(),withIntermediateDirectories:true)
try valid.write(to:child)
try Data().write(to:root.appendingPathComponent("Launcher.exe"))
precondition(GuestAddressSpace.reservationMiB(at:root)==49152)
precondition(GuestAddressSpace.reservationMiB(at:root.appendingPathComponent("Launcher.exe"))==49152)
let alias=root.deletingLastPathComponent().appendingPathComponent(UUID().uuidString)
defer { try? FileManager.default.removeItem(at:alias) }
try FileManager.default.createSymbolicLink(at:alias,withDestinationURL:root)
precondition(GuestAddressSpace.reservationMiB(at:alias)==49152)
precondition(GuestAddressSpace.reservationMiB(at:alias.appendingPathComponent("Launcher.exe"))==49152)
precondition(GuestAddressSpace.configure(root)==49152)
precondition(String(cString:getenv("WINE_IOS_GUEST_RESERVE_MB"))=="49152")
GuestAddressSpace.configure(nil)
precondition(getenv("WINE_IOS_GUEST_RESERVE_MB")==nil)
'''
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            (path / 'main.swift').write_text(code, encoding='utf-8')
            built = subprocess.run([swift, str(path / 'main.swift'), '-o', str(path / 'classifier')],
                                   capture_output=True, text=True, timeout=90)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            result = subprocess.run([str(path / 'classifier')], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
