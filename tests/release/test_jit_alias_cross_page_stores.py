# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Verify cross-page JIT alias stores, LSE atomics, and SIGBUS write classification.

Reproduces the CoreCLR 6 code-heap boundary fault where adjacent 16 KB guest
RWX pages live at non-contiguous pool offsets separated by another loaded DLL,
and exercises LSE atomic RMWs (LDADDAL/LDCLR/LDEOR/LDSET/LD*MIN/MAX) and
ESR_EL1.WnR fault-direction classification in bus_handler.
"""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_fault_page_repair import function


ROOT = Path(__file__).resolve().parents[2]
SIGNAL = ROOT / "build/ntdll-unix/signal_arm64_ios.c"

SHIM = r'''
#include <assert.h>
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <pthread.h>

typedef uint64_t DWORD64;
#define PROT_WRITE 2
#define STDERR_FILENO 2

typedef struct {
    uint64_t __x[29];
    uint64_t __fp;
    uint64_t __lr;
    uint64_t __sp;
    uint64_t __pc;
    uint32_t __cpsr;
    uint32_t __pad;
} arm_thread_state64_t;

typedef struct {
    unsigned char __v[32][16];
} arm_neon_state64_t;

/* Three contiguous 16 KB pool slots:
 *   slot 0 -> guest page 0 (0x718c200000..0x718c204000)
 *   slot 1 -> unrelated DLL canary (System.Reflection.Primitives.dll)
 *   slot 2 -> guest page 1 (0x718c204000..0x718c208000) */
static unsigned char pool_backing[3 * 0x4000];
static unsigned char aligned_pair[2 * 0x4000] __attribute__((aligned(0x4000)));
static const uintptr_t guest_page0 = 0x718c200000ULL;
static const uintptr_t guest_page1 = 0x718c204000ULL;
static const uintptr_t guest_uncomm = 0x718c208000ULL;
static uintptr_t pair_alias_va = 0;
static uintptr_t direct_guest_va = 0;

/* Per-4KB-page logical write permissions for [guest_page0, guest_page0 + 0xc000). */
static unsigned page_writable[12];
static int direct_rw_enabled = 0;

static uintptr_t ios_jit_low_rx_global = 0x132000000ULL;
static size_t ios_jit_low_size_global = 0x4000;
static int ios_jit_low_contains(uintptr_t a)
{
    return a >= ios_jit_low_rx_global &&
           a - ios_jit_low_rx_global < ios_jit_low_size_global;
}

static int ios_page_expected_prot(const void *addr)
{
    uintptr_t a = (uintptr_t)addr;
    if (pair_alias_va && a >= pair_alias_va && a < pair_alias_va + 0x4000u)
        return PROT_WRITE;
    if (direct_guest_va && a >= direct_guest_va && a < direct_guest_va + 0x4000u)
        return direct_rw_enabled ? PROT_WRITE : 0;
    if (a < guest_page0 || a >= guest_page0 + 12u * 0x1000u) return -1;
    return page_writable[(a - guest_page0) >> 12] ? PROT_WRITE : 0;
}

static uintptr_t ios_jit_anon_alias_lookup(uintptr_t addr)
{
    if (pair_alias_va && addr >= pair_alias_va && addr < pair_alias_va + 0x4000u)
        return (uintptr_t)&pool_backing[0] + (addr - pair_alias_va);
    if (addr >= guest_page0 && addr < guest_page0 + 0x4000u)
        return (uintptr_t)&pool_backing[0] + (addr - guest_page0);
    if (addr >= guest_page1 && addr < guest_page1 + 0x4000u)
        return (uintptr_t)&pool_backing[2 * 0x4000] + (addr - guest_page1);
    return 0;
}

static int ios_mach_direct_rw_ok(uintptr_t addr, unsigned len)
{
    if (!direct_rw_enabled || !direct_guest_va) return 0;
    return addr >= direct_guest_va &&
           addr - direct_guest_va <= 0x4000u - len;
}
'''

HARNESS = r'''
static uint64_t lse_shared_word;

static uint32_t lse_opcode(unsigned size, unsigned order, unsigned rs,
                           unsigned opc, unsigned rn, unsigned rt)
{
    return 0x38200000u | (size << 30) | (order << 22) |
           (rs << 16) | (opc << 12) | (rn << 5) | rt;
}

static void reset_pages(void)
{
    unsigned i;
    memset(pool_backing, 0, sizeof(pool_backing));
    memset(pool_backing + 0x4000, 0xA5, 0x4000); /* DLL canary in slot 1 */
    pool_backing[0x4000] = 'M';
    pool_backing[0x4001] = 'Z';
    memset(aligned_pair, 0, sizeof(aligned_pair));
    for (i = 0; i < 8; ++i) page_writable[i] = 1;
    for (i = 8; i < 12; ++i) page_writable[i] = 0;
    direct_rw_enabled = 0;
    pair_alias_va = 0;
    direct_guest_va = 0;
}

static void assert_dll_canary_intact(void)
{
    unsigned i;
    assert(pool_backing[0x4000] == 'M' && pool_backing[0x4001] == 'Z');
    for (i = 2; i < 0x4000; ++i)
        assert(pool_backing[0x4000 + i] == 0xA5);
}

static void *lse_worker(void *arg)
{
    unsigned i;
    arm_thread_state64_t st;
    memset(&st, 0, sizeof(st));
    st.__x[21] = 1;
    for (i = 0; i < 20000; ++i)
    {
        if ((uintptr_t)arg)
            __atomic_fetch_add(&lse_shared_word, 1, __ATOMIC_SEQ_CST);
        else
            assert(ios_mach_emulate_lse_atomic(
                lse_opcode(3, 3, 21, 0, 8, 6), (uintptr_t)&lse_shared_word, &st));
    }
    return NULL;
}

int main(void)
{
    arm_thread_state64_t st;
    arm_neon_state64_t neon;
    uintptr_t denied = 0, note_end = 0;
    int decoded = 0;
    const uintptr_t rx = 0x148000000ULL;
    const uintptr_t rw = (uintptr_t)pool_backing;
    const size_t sz = 0x4000;

    /* 1. Exact CoreCLR cross-page rel32 store: STUR W27, [X6] (0xb80000db)
     * spanning 0x718c203ffe..0x718c204001 across non-contiguous pool slots. */
    reset_pages();
    memset(&st, 0, sizeof(st));
    memset(&neon, 0, sizeof(neon));
    st.__x[6] = guest_page0 + 0x3ffe;
    st.__x[27] = 0xFFDC86DEu;
    assert(ios_mach_emulate_plain_store(0xb80000dbu, guest_page0 + 0x3ffe, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    assert(decoded == 1 && note_end == guest_page1 + 1);
    assert(pool_backing[0x3ffe] == 0xDE && pool_backing[0x3fff] == 0x86);
    assert(pool_backing[2 * 0x4000 + 0] == 0xDC && pool_backing[2 * 0x4000 + 1] == 0xFF);
    assert_dll_canary_intact();

    /* 2. SIMD STR Q0, [X8] (0x3d800100) and STR D0, [X8] (0xfd000100) crossing
     * 16 KB boundary, including when hardware FAR lands on page 1 (ea < fault). */
    reset_pages();
    memset(&st, 0, sizeof(st));
    for (unsigned i = 0; i < 16; ++i) neon.__v[0][i] = (unsigned char)(0x10 + i);
    st.__x[8] = guest_page0 + 0x3ff8;
    assert(ios_mach_emulate_plain_store(0x3d800100u, guest_page1, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    assert(decoded == 1 && note_end == guest_page1 + 7);
    for (unsigned i = 0; i < 8; ++i)
    {
        assert(pool_backing[0x3ff8 + i] == (unsigned char)(0x10 + i));
        assert(pool_backing[2 * 0x4000 + i] == (unsigned char)(0x18 + i));
    }
    assert_dll_canary_intact();

    reset_pages();
    st.__x[8] = guest_page0 + 0x3ffc;
    assert(ios_mach_emulate_plain_store(0xfd000100u, guest_page0 + 0x3ffc, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    for (unsigned i = 0; i < 4; ++i)
    {
        assert(pool_backing[0x3ffc + i] == (unsigned char)(0x10 + i));
        assert(pool_backing[2 * 0x4000 + i] == (unsigned char)(0x14 + i));
    }
    assert_dll_canary_intact();

    /* 3. STLUR X2, [X6, #-4] (0xd91fc0c2) and STUR X2, [X6] (0xf80000c2) and
     * pre-index STR X2, [SP, #8]! (0xf8008fe2) across 16 KB boundary. */
    reset_pages();
    st.__x[6] = guest_page1;
    st.__x[2] = 0x1122334455667788ULL;
    assert(ios_mach_emulate_plain_store(0xd91fc0c2u, guest_page0 + 0x3ffc, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    assert(pool_backing[0x3ffc] == 0x88 && pool_backing[0x3fff] == 0x55);
    assert(pool_backing[2 * 0x4000 + 0] == 0x44 && pool_backing[2 * 0x4000 + 3] == 0x11);
    assert_dll_canary_intact();

    reset_pages();
    st.__sp = guest_page0 + 0x3ff4;
    st.__x[2] = 0xAABBCCDDEEFF0011ULL;
    /* STR X2, [SP, #8]! -> pre-index mode=3, imm9=8, Rn=31, Rt=2:
     * 1111 1000 0000 0000 1000 1111 1110 0010 = 0xf8008fe2 */
    assert(ios_mach_emulate_plain_store(0xf8008fe2u, guest_page0 + 0x3ffc, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    assert(st.__sp == guest_page0 + 0x3ffc);
    assert(pool_backing[0x3ffc] == 0x11 && pool_backing[2 * 0x4000 + 3] == 0xAA);
    assert_dll_canary_intact();

    /* 4. STP Q0, Q1, [X11], #32 (0xac810560) crossing 16 KB boundary with writeback. */
    reset_pages();
    for (unsigned i = 0; i < 16; ++i)
    {
        neon.__v[0][i] = (unsigned char)(0x20 + i);
        neon.__v[1][i] = (unsigned char)(0x40 + i);
    }
    st.__x[11] = guest_page0 + 0x3ff0;
    assert(ios_mach_emulate_plain_store(0xac810560u, guest_page0 + 0x3ff0, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    assert(st.__x[11] == guest_page1 + 0x10);
    for (unsigned i = 0; i < 16; ++i)
    {
        assert(pool_backing[0x3ff0 + i] == (unsigned char)(0x20 + i));
        assert(pool_backing[2 * 0x4000 + i] == (unsigned char)(0x40 + i));
    }
    assert_dll_canary_intact();

    /* 5. Secondary 4 KB page SMC-trapped (page 0 hot/writable, page 1 denied):
     * must refuse atomically, write zero bytes, preserve Rn, and report page 1. */
    reset_pages();
    page_writable[4] = 0; /* 0x718c204000 SMC-trapped */
    st.__x[11] = guest_page0 + 0x3ff0;
    denied = 0;
    assert(!ios_mach_emulate_plain_store(0xac810560u, guest_page0 + 0x3ff0, &st,
                                         &neon, 1, rx, rw, sz,
                                         &denied, &note_end, &decoded));
    assert(decoded == 1 && denied == guest_page1);
    assert(st.__x[11] == guest_page0 + 0x3ff0); /* no writeback on refusal */
    for (unsigned i = 0; i < 16; ++i)
        assert(pool_backing[0x3ff0 + i] == 0 && pool_backing[2 * 0x4000 + i] == 0);
    assert_dll_canary_intact();

    /* 6. Intra-16KB 4 KB boundary: 0x718c200ffc crossing into trapped 0x718c201000. */
    reset_pages();
    page_writable[1] = 0;
    st.__x[6] = guest_page0 + 0x0ffc;
    st.__x[2] = 0xCAFEBABEDEADBEEFULL;
    denied = 0;
    assert(!ios_mach_emulate_plain_store(0xf80000c2u, guest_page0 + 0x0ffc, &st,
                                         &neon, 1, rx, rw, sz,
                                         &denied, &note_end, &decoded));
    assert(decoded == 1 && denied == guest_page0 + 0x1000);
    for (unsigned i = 0; i < 8; ++i) assert(pool_backing[0x0ffc + i] == 0);

    /* 7. Uncommitted tail (0x718c208000): cross-page store refused without overflow. */
    reset_pages();
    st.__x[6] = guest_page1 + 0x3ffc;
    st.__x[2] = 0x0102030405060708ULL;
    denied = 0;
    assert(!ios_mach_emulate_plain_store(0xf80000c2u, guest_page1 + 0x3ffc, &st,
                                         &neon, 1, rx, rw, sz,
                                         &denied, &note_end, &decoded));
    assert(decoded == 1 && denied == guest_uncomm);
    for (unsigned i = 0; i < 4; ++i) assert(pool_backing[2 * 0x4000 + 0x3ffc + i] == 0);

    /* 8. Cross-page store straddling an RX alias page and an adjacent plain RW
     * data page (direct_rw_ok = 1), plus containment rejection when fault_addr
     * lies outside [ea, ea + bytes). */
    reset_pages();
    pair_alias_va = (uintptr_t)&aligned_pair[0];
    direct_guest_va = (uintptr_t)&aligned_pair[0x4000];
    direct_rw_enabled = 1;
    st.__x[6] = pair_alias_va + 0x3ffc;
    st.__x[2] = 0x0102030405060708ULL;
    assert(ios_mach_emulate_plain_store(0xf80000c2u, pair_alias_va + 0x3ffc, &st,
                                        &neon, 1, rx, rw, sz,
                                        &denied, &note_end, &decoded));
    assert(pool_backing[0x3ffc] == 0x08 && pool_backing[0x3fff] == 0x05);
    assert(aligned_pair[0x4000] == 0x04 && aligned_pair[0x4003] == 0x01);
    assert_dll_canary_intact();

    reset_pages();
    st.__x[6] = guest_page0 + 0x100;
    assert(!ios_mach_emulate_plain_store(0xf80000c2u, guest_page0 + 0x200, &st,
                                         &neon, 1, rx, rw, sz,
                                         &denied, &note_end, &decoded));
    assert(pool_backing[0x100] == 0);

    /* 9. LSE atomics: exact log opcode 0xb8f50106 (LDADDAL W21, W6, [X8]) plus all
     * 8 ops across 1/2/4/8-byte widths, XZR discard (ST*), and concurrency. */
    assert(lse_opcode(2, 3, 21, 0, 8, 6) == 0xb8f50106u);
    {
        uint64_t slot = 0x1122334400000005ULL;
        memset(&st, 0, sizeof(st));
        st.__x[21] = 3;
        st.__x[6] = 0xdeadbeefdeadbeefULL;
        assert(ios_mach_emulate_lse_atomic(0xb8f50106u, (uintptr_t)&slot, &st));
        assert(st.__x[6] == 5ULL); /* 32-bit result zero-extends to 64-bit */
        assert(slot == 0x1122334400000008ULL); /* upper 32 bits preserved */

        /* LDCLR / LDEOR / LDSET / LDSMAX / LDSMIN / LDUMAX / LDUMIN on 64-bit. */
        slot = 0x0f0fULL;
        st.__x[21] = 0x00ffULL;
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 1, 8, 6), (uintptr_t)&slot, &st));
        assert(st.__x[6] == 0x0f0fULL && slot == 0x0f00ULL);
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 2, 8, 6), (uintptr_t)&slot, &st));
        assert(st.__x[6] == 0x0f00ULL && slot == 0x0fffULL);
        st.__x[21] = 0x1000ULL;
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 3, 8, 31), (uintptr_t)&slot, &st));
        assert(slot == 0x1fffULL); /* STSETAL (Rt=31) discards old value */

        slot = (uint64_t)(int64_t)-5;
        st.__x[21] = 2;
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 4, 8, 6), (uintptr_t)&slot, &st));
        assert(st.__x[6] == (uint64_t)(int64_t)-5 && slot == 2ULL); /* LDSMAX */
        st.__x[21] = (uint64_t)(int64_t)-10;
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 5, 8, 6), (uintptr_t)&slot, &st));
        assert(st.__x[6] == 2ULL && slot == (uint64_t)(int64_t)-10); /* LDSMIN */
        st.__x[21] = 7;
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 6, 8, 6), (uintptr_t)&slot, &st));
        assert(st.__x[6] == (uint64_t)(int64_t)-10 && slot == (uint64_t)(int64_t)-10); /* LDUMAX */
        assert(ios_mach_emulate_lse_atomic(lse_opcode(3, 3, 21, 7, 8, 6), (uintptr_t)&slot, &st));
        assert(st.__x[6] == (uint64_t)(int64_t)-10 && slot == 7ULL); /* LDUMIN */

        /* Misaligned atomic must be declined. */
        assert(!ios_mach_emulate_lse_atomic(0xb8f50106u, (uintptr_t)&slot + 1, &st));
        /* SWP and STR-reg must not match LSE RMW. */
        assert(!ios_mach_emulate_lse_atomic(0xf8fa80dau, (uintptr_t)&slot, &st));
        assert(!ios_mach_emulate_lse_atomic(0xf8216840u, (uintptr_t)&slot, &st));
    }
    {
        pthread_t threads[4];
        unsigned t;
        lse_shared_word = 0;
        for (t = 0; t < 4; ++t)
            assert(!pthread_create(&threads[t], NULL, lse_worker, (void *)(uintptr_t)(t & 1)));
        for (t = 0; t < 4; ++t) assert(!pthread_join(threads[t], NULL));
        assert(lse_shared_word == 80000);
    }

    /* 10. bus_handler read/write classification: ESR_EL1.WnR + LSE fallback. */
    assert(ios_bus_fault_is_write(0x9200004fULL, 0xc8ebff20u) == 1); /* CASAL + WnR=1 */
    assert(ios_bus_fault_is_write(0x9200004fULL, 0xb8f50106u) == 1); /* LDADDAL + WnR=1 */
    assert(ios_bus_fault_is_write(0x9200004fULL, 0xf8fa80dau) == 1); /* SWPAL + WnR=1 */
    assert(ios_bus_fault_is_write(0x9200004fULL, 0x3d800100u) == 1); /* STR Q0 + WnR=1 */
    assert(ios_bus_fault_is_write(0x9200000fULL, 0xf9400021u) == 0); /* LDR + WnR=0 */
    assert(ios_bus_fault_is_write(0x9200000fULL, 0x59400026u) == 0); /* LDAPUR + WnR=0 */
    assert(ios_bus_fault_is_write(0ULL, 0xc8ebff20u) == 1);          /* fallback CASAL */
    assert(ios_bus_fault_is_write(0ULL, 0xb8f50106u) == 1);          /* fallback LDADDAL */
    assert(ios_bus_fault_is_write(0ULL, 0xf8fa80dau) == 1);          /* fallback SWPAL */
    assert(ios_bus_fault_is_write(0ULL, 0x4866fd64u) == 1);          /* fallback CASPAL */
    assert(ios_bus_fault_is_write(0ULL, 0xf9400021u) == 0);          /* fallback LDR */
    return 0;
}
'''


class JitAliasCrossPageStores(unittest.TestCase):
    def test_cross_page_stores_lse_and_bus_write_direction(self):
        compiler = shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a C compiler (present in IPA CI)")
        source = SIGNAL.read_text(encoding="utf-8")
        production = (
            function(source, "static int ios_mach_alias_store_allowed(") +
            function(source, "static inline uint64_t ios_mach_read_base(") +
            function(source, "static inline void ios_mach_write_base(") +
            function(source, "static inline uint64_t ios_mach_read_src(") +
            function(source, "static inline void ios_mach_write_dst(") +
            function(source, "static int ios_mach_alias_resolve_chunk(") +
            function(source, "static int ios_mach_alias_write_span(") +
            function(source, "static int ios_mach_emulate_plain_store(") +
            function(source, "static int ios_mach_emulate_lse_atomic(") +
            function(source, "static int ios_bus_fault_is_write(")
        )
        with tempfile.TemporaryDirectory(prefix="ideck-cross-page-") as directory:
            work = Path(directory)
            cfile = work / "cross_page.c"
            binary = work / ("cross_page.exe" if os.name == "nt" else "cross_page")
            cfile.write_text(SHIM + production + HARNESS, encoding="utf-8")
            flags = ["-std=c11", "-Wall", "-Wextra", "-Werror", "-pthread"]
            if os.name != "nt":
                flags += ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
            built = subprocess.run([compiler, *flags, str(cfile), "-o", str(binary)],
                                   cwd=work, capture_output=True, text=True, timeout=45)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(binary)], cwd=work, capture_output=True,
                                 text=True, timeout=45)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)

    def test_bus_handler_and_secondary_dispatch_wiring(self):
        source = SIGNAL.read_text(encoding="utf-8")
        self.assertIn("if (ios_bus_fault_is_write( get_fault_esr( bus_ctx ), f_insn ))", source)
        self.assertIn("ios_mach_emulate_plain_store(insn, fault_addr, &state,", source)
        self.assertIn("ios_mach_emulate_lse_atomic(insn, rw_addr, &state)", source)
        self.assertIn("ios_mach_secondary_fault_bypass_debounce = (secondary_denied_addr != 0);", source)
        self.assertIn("if (!is_align && !ios_mach_secondary_fault_bypass_debounce)", source)


if __name__ == "__main__":
    unittest.main()
