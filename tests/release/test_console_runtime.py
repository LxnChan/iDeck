# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise volume-query, fixed-address, and server window-exit regressions."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_console_vt import extract_function

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "file_overlay", ROOT / "build/ntdll-unix/apply-file-patches.py")
overlay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overlay)


def production_function(source, signature):
    text = source[source.index(signature):]
    if not text.startswith("static "):
        text = "static " + text
    name = signature.split("(")[0].split()[-1]
    return extract_function(text, name)


VOLUME_SHIM = r'''
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
typedef uint16_t WCHAR;
typedef uint32_t DWORD, ULONG, NTSTATUS;
typedef uint64_t ULONGLONG;
typedef void *HANDLE;
typedef int OBJECT_ATTRIBUTES, UNICODE_STRING;
typedef struct { uint64_t Information; } IO_STATUS_BLOCK;
typedef struct {
    struct { uint64_t QuadPart; } VolumeCreationTime;
    DWORD VolumeSerialNumber, VolumeLabelLength;
    int SupportsObjects;
    WCHAR VolumeLabel[32];
} FILE_FS_VOLUME_INFORMATION;
struct mountmgr_unix_drive {
    uint64_t unix_dev;
    WCHAR letter;
    DWORD serial;
    int fs_type;
    unsigned int label_offset;
    WCHAR label[16];
};
#define TRUE 1
#define STATUS_SUCCESS 0
#define STATUS_NOT_SUPPORTED 0xc00000bbu
#define STATUS_NOT_IMPLEMENTED 0xc0000002u
#define STATUS_INFO_LENGTH_MISMATCH 0xc0000004u
#define STATUS_BUFFER_OVERFLOW 0x80000005u
#define MOUNTMGR_FS_TYPE_NTFS 1
#define MOUNTMGR_DEVICE_NAME 0
#define GENERIC_READ 0
#define SYNCHRONIZE 0
#define FILE_SHARE_READ 0
#define FILE_SHARE_WRITE 0
#define FILE_SYNCHRONOUS_IO_NONALERT 0
#define IOCTL_MOUNTMGR_QUERY_UNIX_DRIVE 0
#define WARN(...) ((void)0)
#define InitializeObjectAttributes(a,b,c,d,e) ((void)(a), (void)(b))
#define min(a,b) ((a) < (b) ? (a) : (b))
static unsigned int mount_opens, mount_ioctls, serial_queries;
static int known_drive = 1;
static int test_fstat(int fd, struct stat *st)
{ (void)fd; memset(st, 0, sizeof(*st)); st->st_dev = 42; return 0; }
#define fstat test_fstat
static DWORD ios_volume_serial(WCHAR letter)
{ serial_queries++; return 0x12345678u ^ letter; }
static NTSTATUS server_get_unix_name(HANDLE h, char **path)
{ (void)h; *path = malloc(2); assert(*path); strcpy(*path, "/"); return 0; }
static int find_dos_device(const char *p) { (void)p; return known_drive ? 2 : -1; }
static void init_unicode_string(UNICODE_STRING *s, int name) { *s = name; }
static NTSTATUS server_open_file_object(HANDLE *h, int a, OBJECT_ATTRIBUTES *o, int s, int f)
{ (void)a; (void)o; (void)s; (void)f; mount_opens++; *h = (HANDLE)1; return 0; }
static NTSTATUS sync_ioctl(HANDLE h, int c, void *in, ULONG n, void *out, ULONG size)
{
    struct mountmgr_unix_drive *d = out;
    (void)h; (void)c; (void)in; (void)n; (void)size;
    mount_ioctls++; d->serial = 0xaabbccdd; d->fs_type = MOUNTMGR_FS_TYPE_NTFS;
    d->label_offset = offsetof(struct mountmgr_unix_drive, label);
    d->label[0] = 'D'; d->label[1] = 0;
    return 0;
}
static void NtClose(HANDLE h) { (void)h; }
static size_t utf16_length(const WCHAR *s) { const WCHAR *p = s; while (*p) p++; return p-s; }
#define wcslen utf16_length
enum { FileFsVolumeInformation = 1 };
'''

VOLUME_MAIN = r'''
int main(void)
{
    FILE_FS_VOLUME_INFORMATION info;
    IO_STATUS_BLOCK io = {0};
    struct mountmgr_unix_drive drive;
    memset(&info, 0xcc, sizeof(info));
#ifdef WINE_IOS
    assert(query_volume(&info, sizeof(info), &io) == STATUS_SUCCESS);
    assert(info.VolumeSerialNumber == (0x12345678u ^ 'c'));
    assert(info.VolumeLabelLength == 0 && info.VolumeCreationTime.QuadPart == 0);
    assert(io.Information == offsetof(FILE_FS_VOLUME_INFORMATION, VolumeLabel));
    assert(mount_opens == 0 && mount_ioctls == 0 && serial_queries == 1);
    assert(get_mountmgr_fs_info(0, -1, &drive, sizeof(drive)) == STATUS_NOT_SUPPORTED);
    assert(drive.letter == 'c');
    known_drive = 0;
    assert(query_volume(&info, sizeof(info), &io) == STATUS_SUCCESS);
    assert(info.VolumeSerialNumber == 0x12345678u);
#else
    assert(query_volume(&info, sizeof(info), &io) == STATUS_SUCCESS);
    assert(info.VolumeSerialNumber == 0xaabbccdd && info.VolumeLabelLength == sizeof(WCHAR));
    assert(info.VolumeLabel[0] == 'D' && mount_opens == 1 && mount_ioctls == 1);
    assert(serial_queries == 0);
    (void)drive; (void)ios_volume_serial;
#endif
    assert(query_volume(&info, sizeof(info)-1, &io) == STATUS_INFO_LENGTH_MISMATCH);
    return 0;
}
'''


class ConsoleRuntime(unittest.TestCase):
    def compile_run(self, code, *flags):
        compiler = os.environ.get("IDECK_TEST_CC") or shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a C compiler")
        with tempfile.TemporaryDirectory(prefix="ideck-console-runtime-") as directory:
            source = Path(directory) / "probe.c"
            binary = Path(directory) / ("probe.exe" if os.name == "nt" else "probe")
            source.write_text(code, encoding="utf-8")
            subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror",
                            *flags, str(source), "-o", str(binary)], check=True, timeout=60)
            subprocess.run([str(binary)], check=True, timeout=15, cwd=directory)

    def patched_file(self, directory):
        directory = Path(directory)
        target = directory / "dlls/ntdll/unix/file.c"
        target.parent.mkdir(parents=True)
        shutil.copyfile(ROOT / "wine/dlls/ntdll/unix/file.c", target)
        subprocess.run(["git", "init", "-q", str(directory)], check=True)
        overlay.apply(directory)
        first = target.read_bytes()
        overlay.apply(directory)
        self.assertEqual(first, target.read_bytes())
        return target.read_text(encoding="utf-8")

    def test_volume_queries_do_not_wait_for_absent_mountmgr(self):
        with tempfile.TemporaryDirectory(prefix="ideck-volume-overlay-") as directory:
            source = self.patched_file(directory)
        start = source.index("    case FileFsVolumeInformation:")
        end = source.index("    case FileFsControlInformation:", start)
        body = source[start:end]
        query = """
static NTSTATUS query_volume(void *buffer, ULONG length, IO_STATUS_BLOCK *io)
{
    HANDLE handle = 0;
    int fd = -1;
    NTSTATUS status = 0;
    switch (FileFsVolumeInformation) {
""" + body + "\n    }\n    return status;\n}\n"
        code = VOLUME_SHIM + extract_function(source, "get_mountmgr_fs_info") + query + VOLUME_MAIN
        self.compile_run(code, "-DWINE_IOS=1")
        self.compile_run(code)
        id_case = source[source.index("    case FileIdInformation:"):source.index("    case FileAttributeTagInformation:")]
        self.assertIn("ios_volume_serial( drive.letter )", id_case)
        self.assertNotIn("WowTebOffset", id_case)
        self.assertNotIn("WowTebOffset", body)
        for recipe in ("build.sh", "compile_patched.sh"):
            self.assertIn("apply-file-patches.py", (ROOT / "build/ntdll-unix" / recipe).read_text(encoding="utf-8"))

    def test_fixed_reservation_never_moves_committed_or_in_range_memory(self):
        source = (ROOT / "build/ntdll-unix/virtual_ios.c").read_text(encoding="utf-8")
        function = production_function(source, "static int ios_hinted_reserve_can_retry(")
        code = r'''
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
typedef uintptr_t ULONG_PTR;
typedef size_t SIZE_T;
typedef unsigned int ULONG;
#define MEM_COMMIT 0x1000
#define MEM_RESERVE 0x2000
''' + function + r'''
int main(void)
{
    ULONG_PTR limit = 0x8000000000ULL;
    assert(!ios_hinted_reserve_can_retry(0x800000000ULL, 0x200000000ULL, MEM_RESERVE, limit, 0));
    assert(!ios_hinted_reserve_can_retry(0x7800000000ULL, 0x100000000ULL, MEM_RESERVE, limit, 0));
    assert(!ios_hinted_reserve_can_retry(0, 0x200000000ULL, MEM_RESERVE, limit, 1));
    assert(!ios_hinted_reserve_can_retry(limit, 0x200000000ULL, MEM_COMMIT|MEM_RESERVE, limit, 1));
    assert(!ios_hinted_reserve_can_retry(limit, 0x200000000ULL, MEM_COMMIT, limit, 1));
    assert(!ios_hinted_reserve_can_retry(limit, 0x10000, MEM_RESERVE, limit, 1));
    assert(ios_hinted_reserve_can_retry(limit, 0x200000000ULL, MEM_RESERVE, limit, 0));
    assert(ios_hinted_reserve_can_retry(0x800000000ULL, 0x200000000ULL, MEM_RESERVE, limit, 1));
    return 0;
}
'''
        self.compile_run(code)
        allocate = production_function(source, "NTSTATUS WINAPI NtAllocateVirtualMemory(")
        self.assertIn("if (st && ios_hinted_reserve_can_retry(", allocate)

    def test_server_window_teardown_queues_native_cleanup_before_handle_reuse(self):
        server = (ROOT / "build/wineserver/window_ios.c").read_text(encoding="utf-8")
        app = (ROOT / "app/Madeira/Winios/Winios.m").read_text(encoding="utf-8")
        free_window = production_function(server, "void free_window_handle( struct window *win )")
        self.assertLess(free_window.index("winios_server_destroy_window( win->handle )"),
                        free_window.index("free_user_handle( win->handle )"))
        # The hook must reach exactly the native driver cleanup, without a Wine
        # request or a synchronous dispatch back to the main thread.
        hook = production_function(app, "void winios_server_destroy_window(unsigned int handle)")
        destroy = production_function(app, "void winios_pDestroyWindow(HWND hwnd)")
        remove = production_function(app, "static void winios_remove_layer(HWND hwnd) {")
        self.assertIn("winios_pDestroyWindow((HWND)(uintptr_t)handle)", hook)
        self.assertIn("winios_remove_layer(hwnd)", destroy)
        self.assertIn("dispatch_async(dispatch_get_main_queue()", remove)
        self.assertIn("[g_layers removeObjectForKey:key]", remove)
        self.assertIn("[g_metal_layers removeObjectForKey:key]", remove)
        code = r'''
#include <assert.h>
#include <stdint.h>
typedef void *HWND;
static uintptr_t retired;
static void winios_pDestroyWindow(HWND h) { retired = (uintptr_t)h; }
''' + hook + r'''
int main(void)
{
    winios_server_destroy_window(0x4008e);
    assert(retired == 0x4008e);
    winios_server_destroy_window(0x4008e);
    assert(retired == 0x4008e);
    winios_server_destroy_window(0x40058);
    assert(retired == 0x40058);
    return 0;
}
'''
        self.compile_run(code)


if __name__ == "__main__":
    unittest.main()
