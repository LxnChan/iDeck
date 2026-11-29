# SPDX-License-Identifier: GPL-3.0-or-later
# Madeira Converter Exception: see LICENSE-EXCEPTION.md
"""Run the production Mach CAS dispatch on guest and native RX alias fixtures.

The original CoreCLR opcode must complete through its RW alias without guest
exception delivery. A mixed native/emulated race checks that CAS stays atomic.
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
#define PROT_WRITE 2
#define STDERR_FILENO 2
static uint64_t memory[8];
static uintptr_t guest_base = 0x718bfc4000ULL;
static size_t alias_size = sizeof(memory);
static unsigned logical_writable = 1;
static uintptr_t ios_jit_low_rx_global = 0x130000000ULL;
static size_t ios_jit_low_size_global = sizeof(memory);
static uint32_t fault_insn;
static int ios_page_expected_prot(const void *addr)
{
    assert((uintptr_t)addr >= guest_base);
    return logical_writable ? PROT_WRITE : 0;
}
static uintptr_t ios_jit_anon_alias_lookup(uintptr_t addr)
{
    if (addr < guest_base || addr - guest_base >= alias_size) return 0;
    return (uintptr_t)memory + (addr - guest_base);
}
static void ios_fault_read_insn(uint64_t pc, uint32_t *insn)
{
    (void)pc;
    *insn = fault_insn;
}
static void test_dprintf(int fd, const char *fmt, ...) { (void)fd; (void)fmt; }
#define dprintf test_dprintf
'''

HARNESS = r'''
static uint32_t opcode(unsigned size, unsigned order, unsigned rs, unsigned rt)
{
    return 0x08a07c00u | (size << 30) | ((order & 1) << 22) |
           ((order >> 1) << 15) | (rs << 16) | (25 << 5) | rt;
}

static void unchanged(uint64_t *regs, uint32_t insn, uintptr_t addr,
                      uintptr_t rw_addr, int in_jit, int in_low, uintptr_t rx, size_t sz)
{
    uint64_t before[29], mem_before[8];
    memcpy(before, regs, sizeof(before));
    memcpy(mem_before, memory, sizeof(memory));
    fault_insn = insn;
    assert(!dispatch(addr, rw_addr, in_jit, in_low, rx, sz, regs));
    assert(!memcmp(before, regs, sizeof(before)));
    assert(!memcmp(mem_before, memory, sizeof(memory)));
}

static void *increment(void *arg)
{
    unsigned i;
    uint64_t regs[29] = {0};
    for (i = 0; i < 20000; ++i)
    {
        if ((uintptr_t)arg)
            __atomic_fetch_add(&memory[0], 1, __ATOMIC_SEQ_CST);
        else
        {
            regs[11] = __atomic_load_n(&memory[0], __ATOMIC_SEQ_CST);
            do
            {
                regs[0] = regs[11] + 1;
                assert(ios_mach_emulate_cas(0xc8ebff20u, (uintptr_t)memory, regs));
            } while (regs[11] != regs[0] - 1);
        }
    }
    return NULL;
}

int main(void)
{
    uint64_t regs[29] = {0};
    unsigned size, order;
    pthread_t threads[4];
    const uintptr_t rw = (uintptr_t)memory;
    const uintptr_t rx = 0x148000000ULL;

    /* Original log: CASAL X11,X0,[X25], guest RX 0x718bfc7490.
     * An address outside the native pool must use the registered alias. */
    assert(opcode(3, 3, 11, 0) == 0xc8ebff20u);
    for (size = 0; size < 4; ++size)
    for (order = 0; order < 4; ++order)
    {
        const unsigned width = 1u << size;
        const uint64_t mask = UINT64_MAX >> (64 - width * 8);
        const uint64_t initial = 0x02425e5fb9457be8ULL;
        const uint64_t desired = 0x02425f00000cfbe9ULL;
        const uint32_t insn = opcode(size, order, 11, 0);
        uint64_t expected;
        fault_insn = insn;
        memory[0] = initial;
        regs[11] = initial; regs[0] = desired;
        assert(dispatch(guest_base, rw, 0, 0, rx, sizeof(memory), regs));
        expected = (initial & ~mask) | (desired & mask);
        assert(memory[0] == expected);
        assert(regs[11] == (initial & mask)); /* Narrow results zero-extend. */
        assert(regs[0] == desired);

        /* Failed compare returns the current value and changes no bytes. */
        regs[11] = 0; regs[0] = initial;
        assert(dispatch(guest_base, rw, 0, 0, rx, sizeof(memory), regs));
        assert(memory[0] == expected && regs[11] == (desired & mask));

        /* Full access must fit the guest alias, including its last byte. */
        alias_size = width;
        regs[11] = desired;
        assert(dispatch(guest_base, rw, 0, 0, rx, sizeof(memory), regs));
        alias_size = width - 1;
        unchanged(regs, insn, guest_base, rw, 0, 0, rx, sizeof(memory));
        alias_size = sizeof(memory);

        /* Native pool and low pool locks still work at the exact end. */
        regs[11] = memory[0]; regs[0] = desired;
        assert(dispatch(rx, rw, 1, 0, rx, width, regs));
        unchanged(regs, insn, rx, rw, 1, 0, rx, width - 1);
        ios_jit_low_size_global = width;
        assert(dispatch(ios_jit_low_rx_global, rw, 1, 1, rx, sizeof(memory), regs));
        ios_jit_low_size_global = width - 1;
        unchanged(regs, insn, ios_jit_low_rx_global, rw, 1, 1, rx, sizeof(memory));

        /* Pending SMC traps retain priority over all CAS forms. */
        logical_writable = 0;
        unchanged(regs, insn, guest_base, rw, 0, 0, rx, sizeof(memory));
        logical_writable = 1;
        unchanged(regs, insn, guest_base, 0, 0, 0, rx, sizeof(memory));
        if (width > 1)
        {
            unchanged(regs, insn, guest_base + 1, rw + 1, 0, 0, rx, sizeof(memory));
            unchanged(regs, insn, guest_base, rw + 1, 0, 0, rx, sizeof(memory));
            unchanged(regs, insn, rx, rw + 1, 1, 0, rx, sizeof(memory));
        }
    }
    /* Architectural zero register is neither SP nor a writable register. */
    memory[0] = 0; regs[0] = 7;
    fault_insn = opcode(3, 3, 31, 0);
    assert(dispatch(guest_base, rw, 0, 0, rx, sizeof(memory), regs));
    assert(memory[0] == 7);
    regs[11] = 7;
    fault_insn = opcode(3, 3, 11, 31);
    assert(dispatch(guest_base, rw, 0, 0, rx, sizeof(memory), regs));
    assert(memory[0] == 0 && regs[11] == 7);
    unchanged(regs, opcode(3, 3, 29, 0), guest_base, rw, 0, 0, rx, sizeof(memory));
    unchanged(regs, opcode(3, 3, 11, 30), guest_base, rw, 0, 0, rx, sizeof(memory));
    unchanged(regs, 0x4820fc82u, guest_base, rw, 0, 0, rx, sizeof(memory)); /* CASP */
    unchanged(regs, 0xf8eb8320u, guest_base, rw, 0, 0, rx, sizeof(memory)); /* SWP */
    unchanged(regs, 0, guest_base, rw, 0, 0, rx, sizeof(memory));

    /* Share the real atomic target with ordinary native writers. */
    memory[0] = 0;
    for (size = 0; size < 4; ++size)
        assert(!pthread_create(&threads[size], NULL, increment, (void *)(uintptr_t)(size & 1)));
    for (size = 0; size < 4; ++size) assert(!pthread_join(threads[size], NULL));
    assert(memory[0] == 80000);
    return 0;
}
'''


class JitAliasCas(unittest.TestCase):
    def test_production_dispatch_and_atomicity(self):
        compiler = shutil.which("clang") or shutil.which("cc")
        if not compiler:
            self.skipTest("Requires a C compiler (present in IPA CI)")
        source = SIGNAL.read_text(encoding="utf-8")
        gate_start = source.index("if (rw_addr && !ios_mach_alias_store_allowed(")
        gate_end = source.index("/* STP (SIMD&FP", gate_start)
        gate = source[gate_start:gate_end]
        cas_start = source.index("/* Both native backpatch locks")
        cas_end = source.index("/* ml350 DISCRIMINATOR", cas_start)
        cas = source[cas_start:cas_end]
        production = (function(source, "static int ios_mach_alias_store_allowed(") +
                      function(source, "static int ios_mach_emulate_cas("))
        dispatch = r'''
static int dispatch(uintptr_t fault_addr, uintptr_t rw_addr, int in_jit, int in_low,
                    uintptr_t rx, size_t sz, uint64_t regs[29])
{
    const uint64_t fault_pc = 0x13093c798ULL;
    struct { uint64_t __x[29]; } state;
    memcpy(state.__x, regs, sizeof(state.__x));
''' + gate + cas + r'''
        if (emulated) memcpy(regs, state.__x, sizeof(state.__x));
        return emulated;
    }
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix="ideck-alias-cas-") as directory:
            work = Path(directory)
            cfile = work / "cas.c"
            binary = work / ("cas.exe" if os.name == "nt" else "cas")
            cfile.write_text(SHIM + production + dispatch + HARNESS, encoding="utf-8")
            flags = ["-std=c11", "-Wall", "-Wextra", "-Werror", "-pthread"]
            if os.name != "nt":
                flags += ["-fsanitize=address,undefined", "-fno-sanitize-recover=all"]
            built = subprocess.run([compiler, *flags, str(cfile), "-o", str(binary)],
                                   cwd=work, capture_output=True, text=True, timeout=45)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(binary)], cwd=work, capture_output=True,
                                 text=True, timeout=45)
            self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)


if __name__ == "__main__":
    unittest.main()
