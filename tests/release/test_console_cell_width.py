# SPDX-License-Identifier: LGPL-2.1-or-later
"""Reproduce DBCS console spacing in the real font-selection functions."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("console_overlay", ROOT / "build/wine-pe/apply-console-patches.py")
OVERLAY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(OVERLAY)


def function(source, name):
    start = source.index(name)
    return source[start:source.index("\n}", start) + 2] + "\n"


SHIM = r'''
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>
typedef int BOOL, HDC, HWND;
typedef void *HFONT;
typedef wchar_t WCHAR;
typedef struct { int tmAveCharWidth, tmMaxCharWidth, tmHeight, tmExternalLeading,
                     tmWeight, tmPitchAndFamily; } TEXTMETRICW;
typedef struct { int lfHeight, lfWeight, lfItalic, lfUnderline, lfStrikeOut;
                 WCHAR lfFaceName[32]; } LOGFONTW;
typedef struct { int MaxCharSize; } CPINFO;
struct console_config { int cell_width, cell_height, font_weight; WCHAR face_name[32]; };
struct font_info { int width, height, pitch_family, weight; size_t face_len; WCHAR *face_name; };
struct screen_buffer { struct font_info font; };
struct window { HFONT font; void *bitmap; int ext_leading; };
struct console { struct screen_buffer *active; struct window *window; HWND win; unsigned output_cp; };
static TEXTMETRICW sample;
#define TRUE 1
#define FALSE 0
#define LF_FACESIZE 32
#define ARRAY_SIZE(a) (sizeof(a)/sizeof((a)[0]))
#define TRACE(...) ((void)0)
static HDC GetDC(HWND w) { return 1; }
static int ReleaseDC(HWND w, HDC dc) { return 1; }
static HFONT CreateFontIndirectW(const LOGFONTW *lf) { return (void *)1; }
static HFONT SelectObject(HDC dc, HFONT f) { return (void *)1; }
static BOOL GetTextMetricsW(HDC dc, TEXTMETRICW *tm) { *tm=sample; return TRUE; }
static int GetTextFaceW(HDC dc, int n, WCHAR *face) { wcscpy(face,L"Fixed"); return 6; }
static WCHAR *lstrcpyW(WCHAR *dst, const WCHAR *src) { return wcscpy(dst,src); }
static BOOL DeleteObject(void *o) { return TRUE; }
static BOOL GetCPInfo(unsigned cp, CPINFO *info)
{
    info->MaxCharSize = cp==932 || cp==936 || cp==949 || cp==950 ? 2 : cp==65001 ? 4 : 1;
    return TRUE;
}
'''

HARNESS = r'''
int main(void)
{
    static const unsigned codepages[]={437,936,932,949,950,65001};
    LOGFONTW lf={16,400,0,0,0,L"Fixed"};
    size_t i;
    int width;
    for (width=8; width<=12; width+=2) for (i=0; i<ARRAY_SIZE(codepages); ++i)
    {
        struct console_config config={0};
        struct screen_buffer buffer={0};
        struct window window={0};
        struct console console={&buffer,&window,1,codepages[i]};
        int expected=width;
        sample=(TEXTMETRICW){width,width*2,16,2,400,0};
#ifdef EXPECT_STOCK_FAULT
        CPINFO cpinfo;
        GetCPInfo(console.output_cp,&cpinfo);
        if (cpinfo.MaxCharSize==2) expected=width*2;
#endif
        assert(PREVIEW_CALL);
        assert(set_console_font(&console,&lf));
        assert(config.cell_width==expected && buffer.font.width==expected);
        assert(config.cell_height==18 && buffer.font.height==18);
        assert(console.output_cp==codepages[i]);
        assert(!wcscmp(config.face_name,L"Fixed") && !wcscmp(buffer.font.face_name,L"Fixed"));
        free(buffer.font.face_name);
    }
    return 0;
}
'''


class ConsoleCellWidth(unittest.TestCase):
    def test_overlay_and_font_selection(self):
        wine = Path(os.environ.get("IDECK_TEST_WINE_SOURCE", ROOT / "wine"))
        original = wine / "programs/conhost/window.c"
        if not original.is_file():
            self.skipTest("Requires the pinned Wine checkout (present in IPA CI)")
        with tempfile.TemporaryDirectory(prefix="ideck-console-font-") as directory:
            work = Path(directory)
            target = work / "programs/conhost/window.c"
            target.parent.mkdir(parents=True)
            shutil.copyfile(original, target)
            for name in ["conhost.c", "conhost.h"]:
                shutil.copyfile(wine / "programs/conhost" / name, target.parent / name)
            subprocess.run(["git", "init", "-q", str(work)], check=True)
            reverse = ["git", "-C", str(work), "apply", "--reverse"]
            if subprocess.run(reverse + ["--check", str(OVERLAY.PATCH)], capture_output=True).returncode == 0:
                subprocess.run(reverse + [str(OVERLAY.PATCH)], check=True)
            before = target.read_text(encoding="utf-8")
            OVERLAY.apply(work)
            after = target.read_text(encoding="utf-8")
            self.assertIn("ENABLE_VIRTUAL_TERMINAL_PROCESSING", (target.parent / "conhost.c").read_text(encoding="utf-8"))
            self.assertTrue((target.parent / "console_vt.h").is_file())
            OVERLAY.apply(work)
            self.assertEqual(after, target.read_text(encoding="utf-8"), "overlay must be idempotent")
            compiler = os.environ.get("IDECK_TEST_CC") or shutil.which("clang") or shutil.which("cc")
            if not compiler:
                self.skipTest("Requires a C compiler (present in IPA CI)")
            for label, source in [("before", before), ("after", after)]:
                with self.subTest(variant=label):
                    preview = "select_font_config(&config,console.output_cp,console.win,&lf)" if label == "before" else "select_font_config(&config,console.win,&lf)"
                    code = (SHIM + function(source, "static HFONT select_font_config(")
                            + function(source, "static BOOL set_console_font(")
                            + HARNESS.replace("PREVIEW_CALL", preview))
                    path = work / (label + ".c")
                    binary = work / (label + (".exe" if os.name == "nt" else ""))
                    path.write_text(code, encoding="utf-8")
                    command = [compiler, "-std=c11", "-Werror", str(path), "-o", str(binary)]
                    if label == "before":
                        command.append("-DEXPECT_STOCK_FAULT")
                    subprocess.run(command, check=True, timeout=60)
                    subprocess.run([str(binary)], check=True, timeout=15)

    def test_all_pe_build_routes_apply_overlay(self):
        for name in ["build/windows-runtime/build.sh", "build/wine-i386/build.sh", "build/wine-pe/build-modules.sh"]:
            self.assertIn('python3 "$R/build/wine-pe/apply-console-patches.py"', (ROOT / name).read_text())


if __name__ == "__main__":
    unittest.main()
