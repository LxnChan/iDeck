#!/usr/bin/env python3
"""Exercise VT escape parsing used by the shared Windows console."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PARSER = ROOT / "wine/programs/conhost/console_vt.h"
CONHOST = ROOT / "wine/programs/conhost/conhost.c"
VT_PATCH = ROOT / "build/wine-pe/console-vt-processing.patch"


HARNESS = r'''#include <assert.h>
#include "console_vt.h"

static void feed(struct console_vt_parser *parser, struct console_vt_sequence *sequence,
                 const char *text, unsigned int *events, unsigned int *count)
{
    unsigned int i;
    for (i = 0; text[i]; i++)
    {
        int result = console_vt_feed(parser, (unsigned char)text[i], sequence);
        if (result == 2) events[(*count)++] = sequence->final;
    }
}

int main(void)
{
    struct console_vt_parser parser = {0};
    struct console_vt_sequence sequence = {0};
    unsigned int events[8] = {0}, count = 0;

    feed(&parser, &sequence, "\x1b[?", events, &count);
    feed(&parser, &sequence, "25l", events, &count);
    assert(count == 1 && events[0] == 'l');
    assert(sequence.kind == 2 && sequence.private_mode && sequence.final == 'l');
    assert(sequence.param_count == 1 && sequence.params[0] == 25);

    feed(&parser, &sequence, "\x1b[1;35m", events, &count);
    assert(sequence.final == 'm' && sequence.param_count == 2);
    assert(sequence.params[0] == 1 && sequence.params[1] == 35);
    feed(&parser, &sequence, "\x1b[4D", events, &count);
    assert(sequence.final == 'D' && sequence.params[0] == 4);
    feed(&parser, &sequence, "\x1b[2K", events, &count);
    assert(count == 4 && events[1] == 'm' && events[2] == 'D' && events[3] == 'K');
    assert(sequence.final == 'K' && sequence.params[0] == 2);

    feed(&parser, &sequence, "\x1b]0;Python title\aordinary text", events, &count);
    assert(parser.state == CONSOLE_VT_NORMAL);
    assert(console_vt_feed(&parser, 'x', &sequence) == 0);
    return 0;
}
'''


VT_SHIM = r'''#include <assert.h>
#include <limits.h>
#include <string.h>
#include "console_vt.h"
typedef unsigned short WCHAR;
typedef unsigned int COLORREF;
typedef struct { int left, top, right, bottom; } RECT;
typedef struct { WCHAR ch; unsigned short attr; } char_info_t;
typedef int BOOL;
#define TRUE 1
#define FALSE 0
#define FOREGROUND_BLUE 0x0001
#define FOREGROUND_GREEN 0x0002
#define FOREGROUND_RED 0x0004
#define FOREGROUND_INTENSITY 0x0008
#define BACKGROUND_BLUE 0x0010
#define BACKGROUND_GREEN 0x0020
#define BACKGROUND_RED 0x0040
#define BACKGROUND_INTENSITY 0x0080
#define ENABLE_WRAP_AT_EOL_OUTPUT 0x0002
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define min(a,b) ((a) < (b) ? (a) : (b))
#define max(a,b) ((a) > (b) ? (a) : (b))
#define GetRValue(c) ((c) & 0xff)
#define GetGValue(c) (((c) >> 8) & 0xff)
#define GetBValue(c) (((c) >> 16) & 0xff)
#define RGB(r,g,b) ((r) | ((g) << 8) | ((b) << 16))
#define SetRect(r,l,t,rr,b) do { (r)->left=(l); (r)->top=(t); (r)->right=(rr); (r)->bottom=(b); } while (0)
struct screen_buffer
{
    unsigned int cursor_size, cursor_visible, cursor_x, cursor_y, width, height;
    unsigned int vt_saved_cursor_x, vt_saved_cursor_y, vt_cursor_saved;
    unsigned short vt_default_attr, attr;
    unsigned int vt_reverse, mode, color_map[16];
    struct console_vt_parser vt_parser;
    char_info_t *data;
};
static unsigned int get_bounded_cursor_x(struct screen_buffer *s) { return min(s->cursor_x, s->width - 1); }
static void scroll_to_cursor(struct screen_buffer *s)
{
    s->cursor_x = min(s->cursor_x, s->width - 1);
    s->cursor_y = min(s->cursor_y, s->height - 1);
}
'''


VT_BEHAVIOR = r'''static void write_text(struct screen_buffer *s, const char *text)
{
    RECT rect = { s->width, s->height, 0, 0 };
    unsigned int i;
    for (i = 0; text[i]; i++)
    {
        if (vt_process_char(s, &rect, (unsigned char)text[i])) continue;
        assert(s->cursor_x < s->width && s->cursor_y < s->height);
        s->data[s->cursor_y * s->width + s->cursor_x] = (char_info_t){ (unsigned char)text[i], s->attr };
        s->cursor_x++;
    }
}

int main(void)
{
    static const unsigned int palette[16] = {
        RGB(0,0,0), RGB(0,0,128), RGB(0,128,0), RGB(0,128,128),
        RGB(128,0,0), RGB(128,0,128), RGB(128,128,0), RGB(192,192,192),
        RGB(128,128,128), RGB(0,0,255), RGB(0,255,0), RGB(0,255,255),
        RGB(255,0,0), RGB(255,0,255), RGB(255,255,0), RGB(255,255,255)
    };
    char_info_t cells[80] = {{0}};
    struct screen_buffer s = {0};
    unsigned int i;

    s.width = 20;
    s.height = 4;
    s.attr = s.vt_default_attr = 7;
    s.cursor_visible = 1;
    s.data = cells;
    memcpy(s.color_map, palette, sizeof(palette));

    write_text(&s, "A\x1b[1;35mB\x1b[0mC");
    assert(cells[0].ch == 'A' && cells[0].attr == 7);
    assert(cells[1].ch == 'B' && cells[1].attr == 13);
    assert(cells[2].ch == 'C' && cells[2].attr == 7);

    write_text(&s, "\x1b[1D\x1b[4C\x1b[4D\x1b[?25l");
    assert(s.cursor_x == 2 && !s.cursor_visible);
    write_text(&s, "\x1b[?25h\x1b[1;1Habcdef\x1b[2K");
    assert(s.cursor_visible && s.cursor_y == 0);
    for (i = 0; i < 6; i++) assert(cells[i].ch == ' ');

    write_text(&s, "\x1b[3;4H\x1b[38;2;255;0;255mZ");
    assert(s.cursor_y == 2 && cells[43].ch == 'Z' && (cells[43].attr & 0x0f) == 13);
    return 0;
}
'''


def extract_function(source, name):
    name_at = source.index(name)
    start = source.rfind("static ", 0, name_at)
    brace = source.index("{", name_at)
    depth = 0
    state = "code"
    index = brace
    while index < len(source):
        char = source[index]
        next_char = source[index + 1] if index + 1 < len(source) else ""
        if state == "code":
            if char == "/" and next_char == "*":
                state = "comment"
                index += 1
            elif char == "/" and next_char == "/":
                state = "line_comment"
                index += 1
            elif char == '"':
                state = "string"
            elif char == "'":
                state = "character"
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if not depth:
                    return source[start:index + 1] + "\n"
        elif state == "comment" and char == "*" and next_char == "/":
            state = "code"
            index += 1
        elif state == "line_comment" and char == "\n":
            state = "code"
        elif state in {"string", "character"}:
            if char == "\\":
                index += 1
            elif (state == "string" and char == '"') or (state == "character" and char == "'"):
                state = "code"
        index += 1
    raise AssertionError(f"Could not find the end of {name}")


def patched_conhost(directory):
    directory = Path(directory)
    target = directory / "programs/conhost"
    target.mkdir(parents=True)
    shutil.copyfile(CONHOST, target / "conhost.c")
    shutil.copyfile(CONHOST.with_name("conhost.h"), target / "conhost.h")
    subprocess.run(["git", "init", "-q", str(directory)], check=True)
    subprocess.run(["git", "-C", str(directory), "apply", str(VT_PATCH)], check=True)
    return target / "conhost.c"


class ConsoleVT(unittest.TestCase):
    def test_escape_parser(self):
        compiler = os.environ.get("IDECK_TEST_CC") or shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a C compiler")
        with tempfile.TemporaryDirectory(prefix="ideck-console-vt-") as directory:
            conhost = patched_conhost(directory)
            source = Path(directory) / "vt.c"
            binary = Path(directory) / ("vt.exe" if os.name == "nt" else "vt")
            source.write_text(HARNESS, encoding="utf-8")
            subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(conhost.parent),
                            str(source), "-o", str(binary)], check=True, timeout=60)
            subprocess.run([str(binary)], check=True, timeout=15)

    def test_parser_is_gated_by_virtual_terminal_mode(self):
        with tempfile.TemporaryDirectory(prefix="ideck-console-vt-source-") as directory:
            source = patched_conhost(directory).read_text(encoding="utf-8")
            self.assertIn("screen_buffer->mode & ENABLE_VIRTUAL_TERMINAL_PROCESSING", source)
            self.assertIn("vt_process_char( screen_buffer, &update_rect, buffer[i] )", source)

    def test_shared_console_operations(self):
        compiler = os.environ.get("IDECK_TEST_CC") or shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a C compiler")
        names = ["vt_mark_all", "vt_mark_range", "vt_erase_range", "vt_param", "vt_palette_index",
                 "vt_xterm_color", "vt_set_color", "vt_set_basic_color", "vt_set_rgb_color", "vt_sgr",
                 "vt_shift_chars", "vt_shift_lines", "vt_process_csi", "vt_process_char"]
        with tempfile.TemporaryDirectory(prefix="ideck-console-vt-ops-") as directory:
            conhost = patched_conhost(directory)
            source_text = conhost.read_text(encoding="utf-8")
            code = VT_SHIM + "\n".join(extract_function(source_text, name) for name in names) + VT_BEHAVIOR
            source = Path(directory) / "vt-ops.c"
            binary = Path(directory) / ("vt-ops.exe" if os.name == "nt" else "vt-ops")
            source.write_text(code, encoding="utf-8")
            subprocess.run([compiler, "-std=c11", "-Wall", "-Wextra", "-Werror", "-I", str(conhost.parent),
                            str(source), "-o", str(binary)], check=True, timeout=60)
            subprocess.run([str(binary)], check=True, timeout=15)


if __name__ == "__main__":
    unittest.main()
