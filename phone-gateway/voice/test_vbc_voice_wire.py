#!/usr/bin/env python3
"""Run the real fixed-protocol C function with faulting host callbacks.

No phone connection, kernel loading or DSP command is performed by this test.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


PRELUDE = r'''
#include <stdint.h>
#include <stddef.h>
#include <stdbool.h>
#include <string.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
typedef uint16_t u16;
typedef uint32_t u32;
typedef int32_t s32;
typedef uint16_t __le16;
#define __packed __attribute__((packed))
#define BUILD_BUG_ON(x) _Static_assert(!(x), "wire invariant")
#define cpu_to_le16(x) (x)
_Static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__, "little endian host");
struct mutex { int unused; };
static int test_atomic, test_irq, test_busy, held, tries, unlocks;
static int in_atomic(void) { return test_atomic; }
static int irqs_disabled(void) { return test_irq; }
static int mutex_trylock(struct mutex *lock) {
    if (!lock || held) abort();
    ++tries;
    if (test_busy) return 0;
    held = 1;
    return 1;
}
static void mutex_unlock(struct mutex *lock) {
    if (!lock || !held) abort();
    held = 0;
    ++unlocks;
}
'''

HARNESS = r'''
enum fault {
    OK_ENABLE, OK_DISABLE, NULL_WIRE, NULL_RESULT, NULL_LOCK, NULL_READ,
    NULL_ACTIVE, NULL_COPY, NULL_SUBMIT, ATOMIC_CONTEXT, IRQ_DISABLED,
    BAD_VIRTUAL, UNALIGNED_VIRTUAL, ZERO_PHYSICAL, HIGH_PHYSICAL,
    UNALIGNED_PHYSICAL, TOO_SMALL, TOO_BIG, IDLE_CALL, UNKNOWN_CALL,
    INVALID_CALL_RESULT, BUSY_IPC, READ_FIRST_FAIL, READ_SECOND_FAIL,
    READ_FIRST_POSITIVE, READ_SECOND_POSITIVE, HEADER_CHANGED,
    HEADER_WRONG, CALL_ENDED, COPY_FAIL, COPY_POSITIVE, SUBMIT_FAIL,
    SUBMIT_POSITIVE, DISABLE_READ_FAIL, DISABLE_SUBMIT_FAIL
};
static int mode, reads, active_reads, copies, sends;
static bool request_enable;
static struct vbc_voice_ipc_header reference;

static int read_header(struct vbc_voice_ipc_header *header) {
    if (!held) abort();
    ++reads;
    if ((mode == READ_FIRST_FAIL || mode == DISABLE_READ_FAIL) && reads == 1)
        return -EFAULT;
    if (mode == READ_SECOND_FAIL && reads == 2) return -EFAULT;
    if (mode == READ_FIRST_POSITIVE && reads == 1) return 1;
    if (mode == READ_SECOND_POSITIVE && reads == 2) return 1;
    *header = reference;
    if (mode == HEADER_WRONG || (mode == HEADER_CHANGED && reads == 2))
        header->physical_address += 4;
    return 0;
}
static int active(void) {
    ++active_reads;
    if (!request_enable || mode == IDLE_CALL) return 0;
    if (mode == UNKNOWN_CALL) return -EIO;
    if (mode == INVALID_CALL_RESULT) return 2;
    if (mode == CALL_ENDED && active_reads == 2) return 0;
    return 1;
}
static int copy_parameter(void *data, size_t bytes) {
    const uint8_t *p = data;
    if (!held || bytes != 4 || p[0] != (request_enable ? 1 : 0) ||
        p[1] != 0 || p[2] != 1 || p[3] != 0) abort();
    ++copies;
    if (mode == COPY_FAIL) return -EFAULT;
    if (mode == COPY_POSITIVE) return 4;
    return 0;
}
static int submit(u16 channel, u32 command, u32 p0, u32 p1, u32 p2, s32 p3) {
    if (!held || channel != 0 || command != 9 || p0 != 39 ||
        p1 != UINT32_MAX || p2 != reference.physical_address || p3 != 0)
        abort();
    ++sends;
    if (mode == SUBMIT_FAIL || mode == DISABLE_SUBMIT_FAIL) return -EIO;
    if (mode == SUBMIT_POSITIVE) return 1;
    return 0;
}

int main(void) {
    struct mutex lock;
    int wanted, ret;
    for (mode = OK_ENABLE; mode <= DISABLE_SUBMIT_FAIL; ++mode) {
        struct vbc_voice_wire_result result;
        struct vbc_voice_wire wire;
        bool copied, attempted, accepted;
        reference = (struct vbc_voice_ipc_header) {
            .virtual_address = 0xffffff8010000000UL,
            .physical_address = 0x12340000UL, .bytes = 1024,
        };
        wire = (struct vbc_voice_wire) {
            .ipc_lock = &lock, .expected = reference, .read_header = read_header,
            .voice_active = active, .copy_parameter = copy_parameter,
            .submit = submit,
        };
        memset(&result, 0xa5, sizeof(result));
        test_atomic = test_irq = test_busy = held = tries = unlocks = 0;
        reads = active_reads = copies = sends = 0;
        request_enable = mode != OK_DISABLE && mode != DISABLE_READ_FAIL &&
                         mode != DISABLE_SUBMIT_FAIL;
        wanted = -ENODEV;
        if (mode == OK_ENABLE || mode == OK_DISABLE) wanted = 0;
        if (mode >= NULL_WIRE && mode <= NULL_SUBMIT) wanted = -EINVAL;
        if (mode == ATOMIC_CONTEXT) test_atomic = 1;
        if (mode == IRQ_DISABLED) test_irq = 1;
        if (test_atomic || test_irq) wanted = -EWOULDBLOCK;
        if (mode == NULL_LOCK) wire.ipc_lock = NULL;
        if (mode == NULL_READ) wire.read_header = NULL;
        if (mode == NULL_ACTIVE) wire.voice_active = NULL;
        if (mode == NULL_COPY) wire.copy_parameter = NULL;
        if (mode == NULL_SUBMIT) wire.submit = NULL;
        if (mode == BAD_VIRTUAL) wire.expected.virtual_address = 0;
        if (mode == UNALIGNED_VIRTUAL) wire.expected.virtual_address += 1;
        if (mode == ZERO_PHYSICAL) wire.expected.physical_address = 0;
        if (mode == HIGH_PHYSICAL) wire.expected.physical_address = 0x100000000UL;
        if (mode == UNALIGNED_PHYSICAL) wire.expected.physical_address += 1;
        if (mode == TOO_SMALL) wire.expected.bytes = 1023;
        if (mode == TOO_BIG) wire.expected.bytes = 1025;
        if (mode == IDLE_CALL || mode == CALL_ENDED) wanted = -EPERM;
        if (mode == UNKNOWN_CALL || mode == INVALID_CALL_RESULT) wanted = -ENODATA;
        if (mode == BUSY_IPC) { test_busy = 1; wanted = -EBUSY; }
        if (mode == READ_FIRST_FAIL || mode == READ_SECOND_FAIL ||
            mode == DISABLE_READ_FAIL || mode == COPY_FAIL) wanted = -EFAULT;
        if (mode == HEADER_CHANGED || mode == HEADER_WRONG) wanted = -ESTALE;
        if (mode == READ_FIRST_POSITIVE || mode == READ_SECOND_POSITIVE ||
            mode == COPY_POSITIVE || mode == SUBMIT_FAIL ||
            mode == SUBMIT_POSITIVE || mode == DISABLE_SUBMIT_FAIL) wanted = -EIO;
        ret = vbc_voice_mix_try_set(mode == NULL_WIRE ? NULL : &wire,
                                   request_enable,
                                   mode == NULL_RESULT ? NULL : &result);
        copied = mode == OK_ENABLE || mode == OK_DISABLE || mode == SUBMIT_FAIL ||
                 mode == SUBMIT_POSITIVE || mode == DISABLE_SUBMIT_FAIL;
        attempted = copied;
        accepted = mode == OK_ENABLE || mode == OK_DISABLE;
        if (ret != wanted || held || unlocks > 1 || tries > 1 ||
            reads > 2 || active_reads > 2 || copies > 1 || sends > 1 ||
            (!request_enable && active_reads)) goto failed;
        if (mode >= NULL_WIRE && mode <= INVALID_CALL_RESULT && tries)
            goto failed;
        if (mode != NULL_RESULT &&
            (result.error != wanted || result.parameter_copied != copied ||
             result.send_attempted != attempted ||
             result.submission_accepted != accepted ||
             result.enable_may_have_reached_dsp != (attempted && request_enable)))
            goto failed;
        continue;
failed:
        fprintf(stderr, "wire case=%d result=%d wanted=%d reads=%d copies=%d sends=%d\n",
                mode, ret, wanted, reads, copies, sends);
        return 1;
    }
    puts("35 wire protocol, lock and failure cases passed");
    return 0;
}
'''


class VoiceWireTest(unittest.TestCase):
    def test_protocol_and_failure_paths(self):
        directory = Path(__file__).parent
        source = (directory / 'vbc_voice_wire.c').read_text()
        header = (directory / 'vbc_voice_wire.h').read_text()
        header = re.sub(r'^#include <linux/[^>]+>\n', '', header, flags=re.M)
        source = re.sub(r'^#include (?:<linux/[^>]+>|"vbc_voice_wire.h")\n',
                        '', source, flags=re.M)
        with tempfile.TemporaryDirectory(prefix='vbc-wire-test-') as tmp:
            path = Path(tmp) / 'wire.c'
            executable = Path(tmp) / 'wire-test'
            path.write_text(PRELUDE + header + source + HARNESS)
            subprocess.run(['/usr/bin/clang', '-std=gnu11', '-O2', '-Wall',
                            '-Werror', str(path), '-o', str(executable)],
                           check=True, capture_output=True, text=True)
            output = subprocess.run([str(executable)], check=True,
                                    capture_output=True, text=True)
            self.assertIn('35 wire protocol, lock and failure cases passed',
                          output.stdout)


if __name__ == '__main__':
    unittest.main()
