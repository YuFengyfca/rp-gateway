#!/usr/bin/env python3
"""Exercise the probe's actual C decision logic with faulting host read stubs.

This compiles a temporary host executable. It never connects to a phone or
loads a module. Binary/CRC/DWARF checks are separate from these logic checks.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


PRELUDE = r'''
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
typedef uint8_t u8;
typedef uint32_t u32;
#define __packed __attribute__((packed))
#define __init
#define __exit
#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#define BUILD_BUG_ON(x) _Static_assert(!(x), "probe invariant")
#define MODULE_LICENSE(x)
#define MODULE_DESCRIPTION(x)
#define MODULE_VERSION(x)
#define module_init(x)
#define module_exit(x)
static int log_count;
#define pr_info(...) (++log_count)
unsigned long kallsyms_lookup_name(const char *name);
int probe_kernel_read(void *to, const void *from, size_t n);
'''

HARNESS = r'''
enum fault {
    NORMAL, NO_TEXT, UNALIGNED_TEXT, NO_FUNCTION, WRONG_FUNCTION,
    CODE_FAULT, CODE_CHANGED, NO_IPC, WRONG_IPC, HEADER_FAULT,
    HEADER_UNSTABLE, BAD_VIRTUAL, UNALIGNED_VIRTUAL, ZERO_PHYSICAL,
    HIGH_PHYSICAL, TOO_SMALL, TOO_BIG, MINIMUM_SIZE, MAXIMUM_SIZE
};
static enum fault fault_mode;
static unsigned int read_bytes, header_reads;
static const unsigned long fake_text = 0xffffff8008080000UL;

unsigned long kallsyms_lookup_name(const char *name)
{
    size_t i;
    if (!strcmp(name, "_text")) {
        if (fault_mode == NO_TEXT) return 0;
        if (fault_mode == UNALIGNED_TEXT) return fake_text + 4;
        return fake_text;
    }
    for (i = 0; i < ARRAY_SIZE(expected); ++i) {
        if (!strcmp(name, expected[i].name)) {
            if (fault_mode == NO_FUNCTION) return 0;
            return fake_text + expected[i].text_offset +
                (fault_mode == WRONG_FUNCTION ? 4 : 0);
        }
    }
    if (!strcmp(name, "g_aud_ipc")) {
        if (fault_mode == NO_IPC) return 0;
        return fake_text + TEST_IPC_OFFSET +
            (fault_mode == WRONG_IPC ? 4 : 0);
    }
    return 0;
}

int probe_kernel_read(void *to, const void *from, size_t n)
{
    size_t i;
    struct ipc_header h = {
        .virtual_address = 0xffffff8010000000UL,
        .physical_address = 0x12340000UL,
        .bytes = 4096,
    };
    read_bytes += n;
    for (i = 0; i < ARRAY_SIZE(expected); ++i) {
        if ((unsigned long)from != fake_text + expected[i].text_offset)
            continue;
        if (n != PREFIX_BYTES) abort();
        if (fault_mode == CODE_FAULT) return -EFAULT;
        memcpy(to, expected[i].prefix, n);
        if (fault_mode == CODE_CHANGED) ((u8 *)to)[0] ^= 1;
        return 0;
    }
    if ((unsigned long)from != fake_text + TEST_IPC_OFFSET || n != 20)
        abort();
    ++header_reads;
    if (fault_mode == HEADER_FAULT) return -EFAULT;
    if (fault_mode == HEADER_UNSTABLE && header_reads == 2) h.bytes += 4;
    if (fault_mode == BAD_VIRTUAL) h.virtual_address = 0;
    if (fault_mode == UNALIGNED_VIRTUAL) h.virtual_address += 1;
    if (fault_mode == ZERO_PHYSICAL) h.physical_address = 0;
    if (fault_mode == HIGH_PHYSICAL) h.physical_address = 0x100000000UL;
    if (fault_mode == TOO_SMALL) h.bytes = 3;
    if (fault_mode == TOO_BIG) h.bytes = 1024 * 1024 + 1;
    if (fault_mode == MINIMUM_SIZE) h.bytes = 4;
    if (fault_mode == MAXIMUM_SIZE) h.bytes = 1024 * 1024;
    memcpy(to, &h, n);
    return 0;
}

int main(void)
{
    int mode, result, wanted;
    for (mode = NORMAL; mode <= MAXIMUM_SIZE; ++mode) {
        fault_mode = mode;
        log_count = read_bytes = header_reads = 0;
        wanted = -ENODEV;
        if (mode == NORMAL || mode == MINIMUM_SIZE || mode == MAXIMUM_SIZE)
            wanted = 0;
        if (mode == HEADER_FAULT) wanted = -EFAULT;
        if (mode == HEADER_UNSTABLE) wanted = -EAGAIN;
        result = vbc_probe_init();
        if (result != wanted || read_bytes > 552 ||
            log_count != (wanted == 0 ? 1 : 0)) {
            fprintf(stderr, "case=%d result=%d wanted=%d bytes=%u logs=%d\n",
                    mode, result, wanted, read_bytes, log_count);
            return 1;
        }
        if (wanted == 0 && (read_bytes != 552 || header_reads != 2)) return 2;
    }
    vbc_probe_exit();
    puts("19 probe identity and read-failure cases passed");
    return 0;
}
'''


class ProbeLogicTest(unittest.TestCase):
    def test_fixed_identity_and_read_failures(self):
        source = Path(__file__).with_name('vbc_ipc_probe.c').read_text()
        offset = re.search(r'ipc - text != (0x[0-9a-f]+UL)', source).group(1)
        # Only replace kernel include plumbing; execute the unchanged C logic.
        source = re.sub(r'^#include <linux/[^>]+>\n', '', source, flags=re.M)
        harness = HARNESS.replace('TEST_IPC_OFFSET', offset)
        with tempfile.TemporaryDirectory(prefix='vbc-probe-test-') as tmp:
            path = Path(tmp) / 'probe.c'
            exe = Path(tmp) / 'probe-test'
            path.write_text(PRELUDE + source + harness)
            subprocess.run(['/usr/bin/clang', '-std=gnu11', '-O2', '-Wall',
                            '-Werror', str(path), '-o', str(exe)], check=True,
                           capture_output=True, text=True)
            result = subprocess.run([str(exe)], check=True, capture_output=True,
                                    text=True)
            self.assertIn('19 probe identity and read-failure cases passed',
                          result.stdout)


if __name__ == '__main__':
    unittest.main()
