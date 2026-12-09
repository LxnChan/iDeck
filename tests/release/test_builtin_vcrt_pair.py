# SPDX-License-Identifier: LGPL-2.1-or-later
"""Exercise the production DLL resolver across same-session VC installations.

The fake image opener accepts an installed ARM64X runtime, reproducing the
case that never reaches the loader's architecture-mismatch fallback. Actual
DLL execution and the device reproduction require an iPad.
"""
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
    "vcrt_loader_overlay", ROOT / "build/wine-pe/apply-loader-patches.py")
overlay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(overlay)

SHIM = r"""
#include <assert.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
#include <wctype.h>
#ifdef TEST_ARM64EC
#define __arm64ec__ 1
#endif
typedef wchar_t WCHAR;
typedef int32_t NTSTATUS;
typedef int BOOL;
typedef unsigned long ULONG;
typedef void *HANDLE;
typedef struct { WCHAR *Buffer; unsigned short Length, MaximumLength; } UNICODE_STRING;
typedef struct { int value; } WINE_MODREF, SECTION_IMAGE_INFORMATION;
struct file_id { int value; };
enum { FALSE, TRUE, MAX_PATH=260, STATUS_SUCCESS=0,
       STATUS_DLL_NOT_FOUND=-1, STATUS_NOT_SUPPORTED=-2,
       STATUS_INVALID_IMAGE_FORMAT=-3, STATUS_NO_MEMORY=-4,
       STATUS_SXS_KEY_NOT_FOUND=-5, RtlPathTypeRelative=1 };
#define ARRAY_SIZE(a) (sizeof(a)/sizeof((a)[0]))
#define TRACE(...) ((void)0)
#define ERR(...) ((void)0)
static const WCHAR system_dir[]=L"C:\\windows\\system32\\";
static WINE_MODREF wine_crt={1}, ms_crt={2}, ordinary={3};
static int installed, missing_farm, loaded, app_local, fail_alloc;
static int opens, restores;
static WCHAR opened[MAX_PATH];
static int ci_cmp(const WCHAR *a,const WCHAR *b,size_t count) {
    for (size_t i=0;i<count;i++) {
        int x=towlower(a[i]), y=towlower(b[i]);
        if (x!=y || !x || !y) return x-y;
    }
    return 0;
}
#define wcsicmp(a,b) ci_cmp((a),(b),(size_t)-1)
#define wcsnicmp(a,b,n) ci_cmp((a),(b),(n))
static BOOL contains_path(const WCHAR *name) { return wcschr(name,'\\') || wcschr(name,'/'); }
static BOOL RtlCreateUnicodeString(UNICODE_STRING *s,const WCHAR *name) {
    if (fail_alloc) return FALSE;
    s->Length=wcslen(name)*sizeof(WCHAR); s->MaximumLength=s->Length+sizeof(WCHAR);
    s->Buffer=malloc(s->MaximumLength); assert(s->Buffer);
    wcscpy(s->Buffer,name); return TRUE;
}
static void RtlInitUnicodeString(UNICODE_STRING *s,const WCHAR *name) { s->Buffer=(WCHAR *)name; }
static void RtlFreeUnicodeString(UNICODE_STRING *s) { free(s->Buffer); s->Buffer=NULL; }
static void *GetProcessHeap(void) { return NULL; }
static void RtlFreeHeap(void *heap,int flags,void *p) { (void)heap; (void)flags; free(p); }
static NTSTATUS find_apiset_dll(const WCHAR *name,WCHAR **full) { (void)name; (void)full; return -6; }
static NTSTATUS find_actctx_dll(const WCHAR *name,WCHAR **full) { (void)name; (void)full; return STATUS_SXS_KEY_NOT_FOUND; }
static WINE_MODREF *find_basename_module(const WCHAR *name) { (void)name; return NULL; }
static NTSTATUS open_known_dll(const WCHAR *n,UNICODE_STRING *s,WINE_MODREF **w,HANDLE *m,SECTION_IMAGE_INFORMATION *i,struct file_id *id) {
    (void)n; (void)s; (void)w; (void)m; (void)i; (void)id; return STATUS_DLL_NOT_FOUND;
}
static void RtlWow64EnableFsRedirectionEx(int enable,ULONG *old) { if (!enable) *old=1; else restores++; }
static int RtlDetermineDosPathNameType_U(const WCHAR *name) { return wcschr(name,':') || name[0]=='\\' ? 2 : RtlPathTypeRelative; }
static NTSTATUS RtlDosPathNameToNtPathName_U_WithStatus(const WCHAR *name,UNICODE_STRING *s,void *a,void *b) {
    (void)a; (void)b; return RtlCreateUnicodeString(s,name) ? 0 : STATUS_NO_MEMORY;
}
static BOOL madeira_force_builtin_dll(const WCHAR *name) { (void)name; return FALSE; }
static NTSTATUS open_dll_file(UNICODE_STRING *name,WINE_MODREF **wm,HANDLE *mapping,SECTION_IMAGE_INFORMATION *info,struct file_id *id) {
    (void)info; (void)id; opens++; wcscpy(opened,name->Buffer);
    WCHAR lower[MAX_PATH]; wcscpy(lower,name->Buffer);
    for (WCHAR *p=lower;*p;p++) *p=towlower(*p);
    if (wcsstr(name->Buffer,L"sysx64")) {
        if (missing_farm) return STATUS_DLL_NOT_FOUND;
        *wm=loaded ? &wine_crt : NULL; *mapping=loaded ? NULL : &wine_crt; return 0;
    }
    if (wcsstr(lower,L"msvcp140") || wcsstr(lower,L"vcruntime140")) {
        if (installed || app_local) { *mapping=&ms_crt; return 0; }
        return STATUS_NOT_SUPPORTED;
    }
    *mapping=&ordinary; return 0;
}
static NTSTATUS search_dll_file(const WCHAR *path,const WCHAR *name,UNICODE_STRING *s,WINE_MODREF **w,HANDLE *m,SECTION_IMAGE_INFORMATION *i,struct file_id *id) {
    WCHAR buffer[MAX_PATH]; wcscpy(buffer,path ? path : (app_local ? L"C:\\Game\\" : system_dir));
    wcscat(buffer,name); if (!wcschr(name,'.')) wcscat(buffer,L".dll");
    if (!RtlCreateUnicodeString(s,buffer)) return STATUS_NO_MEMORY;
    return open_dll_file(s,w,m,i,id);
}
static NTSTATUS find_builtin_without_file(const WCHAR *n,UNICODE_STRING *s,WINE_MODREF **w,HANDLE *m,SECTION_IMAGE_INFORMATION *i,struct file_id *id) {
    (void)n; (void)s; (void)w; (void)m; (void)i; (void)id; return STATUS_DLL_NOT_FOUND;
}
"""

HARNESS = r"""
static void resolve(const WCHAR *name, void *expected, NTSTATUS expected_status) {
    UNICODE_STRING path={0}; WINE_MODREF *wm=NULL; HANDLE mapping=NULL;
    SECTION_IMAGE_INFORMATION info={0}; struct file_id id={0}; BOOL redirected=TRUE;
    int before=restores;
    NTSTATUS status=find_dll_file(NULL,name,&path,&wm,&mapping,&info,&id,&redirected,FALSE);
    assert(status==expected_status && restores==before+1 && !redirected);
    if (!status) assert((wm ? (void *)wm : mapping)==expected);
    RtlFreeUnicodeString(&path);
}
int main(void) {
    const WCHAR *pair[]={L"msvcp140.dll",L"vcruntime140.dll",L"MSVCP140.DLL",L"VCRUNTIME140",
        L"C:\\windows\\system32\\vcruntime140.dll", L"C:/Game/MSVCP140.DLL"};
    /* A compatible installed ARM64X DLL succeeds: the old fallback never runs. */
    installed=1;
    for (size_t i=0;i<ARRAY_SIZE(pair);i++) {
#if defined(__arm64ec__) && !defined(EXPECT_OLD)
        resolve(pair[i],&wine_crt,0);
        assert(wcsstr(opened,L"sysx64"));
#else
        resolve(pair[i],&ms_crt,0);
        assert(!wcsstr(opened,L"sysx64"));
#endif
    }
#ifdef __arm64ec__
    installed=0; resolve(L"vcruntime140.dll",&wine_crt,0);
    installed=1; loaded=1;
#ifndef EXPECT_OLD
    resolve(L"msvcp140.dll",&wine_crt,0);
    loaded=0; app_local=1; resolve(L"msvcp140.dll",&wine_crt,0); app_local=0;
    /* Never fall back to the known-unsafe installed pair if the farm is missing. */
    missing_farm=1; resolve(L"vcruntime140.dll",NULL,STATUS_DLL_NOT_FOUND); missing_farm=0;
    fail_alloc=1; resolve(L"msvcp140.dll",NULL,STATUS_NO_MEMORY); fail_alloc=0;
#endif
    loaded=0;
#endif
    /* Other VC families, plugins and application-local libraries retain policy. */
    app_local=1;
    const WCHAR *other[]={L"vcruntime140_1.dll",L"msvcp140_2.dll",L"concrt140.dll",L"mfc140.dll",
        L"msvcp120.dll",L"plugin.dll",L"msvcp140.dll.backup",L"mymsvcp140.dll"};
    /* The opener only labels core CRT prefixes specially; it does not change routing. */
    for (size_t i=0;i<ARRAY_SIZE(other);i++) {
        resolve(other[i], (wcsstr(other[i],L"msvcp140") || wcsstr(other[i],L"vcruntime140")) ?
            (void *)&ms_crt : (void *)&ordinary,0);
        assert(wcsstr(opened,L"Game") && !wcsstr(opened,L"sysx64"));
    }
    return 0;
}
"""


class BuiltinVcrtPair(unittest.TestCase):
    def test_same_session_installer_and_architecture_boundaries(self):
        wine = Path(os.environ.get("IDECK_TEST_WINE_SOURCE", ROOT / "wine"))
        compiler = os.environ.get("IDECK_TEST_CC") or shutil.which("clang") or shutil.which("cc")
        if not compiler or not (wine / "dlls/ntdll/loader.c").is_file():
            self.skipTest("Requires the pinned Wine source and a C compiler (present in IPA CI)")
        with tempfile.TemporaryDirectory(prefix="ideck-vcrt-") as directory:
            work = Path(directory)
            loader = work / "dlls/ntdll/loader.c"
            loader.parent.mkdir(parents=True)
            for name in ("loader.c", "signal_arm64ec.c", "unixlib.h"):
                shutil.copyfile(wine / "dlls/ntdll" / name, loader.with_name(name))
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            patch = ROOT / "build/wine-pe/builtin-vcrt-pair.patch"
            if subprocess.run(["git", "-C", str(work), "apply", "--reverse", "--check", str(patch)],
                              capture_output=True).returncode == 0:
                subprocess.run(["git", "-C", str(work), "apply", "--reverse", str(patch)], check=True)
            before = loader.read_text(encoding="utf-8")
            overlay.apply(work)
            after = loader.read_text(encoding="utf-8")
            overlay.apply(work)
            self.assertEqual(after, loader.read_text(encoding="utf-8"))
            helper = extract_function(after, "madeira_builtin_vcrt_name")
            for label, source, defines in (
                ("old_arm64ec", before, ["TEST_ARM64EC", "EXPECT_OLD"]),
                ("arm64ec", after, ["TEST_ARM64EC"]),
                ("other_architectures", after, []),
            ):
                with self.subTest(variant=label):
                    code = SHIM
                    if label == "arm64ec":
                        code += helper
                    elif source == after:
                        code += "#ifdef __arm64ec__\n" + helper + "\n#endif\n"
                    code += extract_function(source[source.index("static NTSTATUS find_dll_file("):], "find_dll_file") + HARNESS
                    cfile = work / (label + ".c")
                    binary = work / (label + (".exe" if os.name == "nt" else ""))
                    cfile.write_text(code, encoding="utf-8")
                    built = subprocess.run([compiler, "-std=c11", "-Werror", str(cfile), "-o", str(binary)] +
                                           ["-D" + value for value in defines],
                                           capture_output=True, text=True, timeout=30)
                    self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
                    ran = subprocess.run([str(binary)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)


if __name__ == "__main__":
    unittest.main()
